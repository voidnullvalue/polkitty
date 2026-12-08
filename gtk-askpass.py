#!/usr/bin/python3
"""Deferred GTK askpass: notifications and approval contain no credentials."""

import fcntl
import html
import json
import os
from pathlib import Path
import secrets
import signal
import socket
import stat
import sys
import tempfile
import time

AUTH_TIMEOUT = 0  # Wait until the request is resolved or its parent exits.
NOTICE_RETRY = 1.0


def queue_dir():
    directory = Path(os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir()) / (
        "polkitty-" + str(os.getuid()))
    directory.mkdir(mode=0o700, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("Unsafe polkitty authentication directory")
    return directory


def pending(directory):
    requests = []
    for metadata in directory.glob("a-*.json"):
        try:
            item = json.loads(metadata.read_text())
            if item["id"] != metadata.stem[2:] or not metadata.with_suffix(".sock").is_socket():
                continue
            if item["expires"] is None or item["expires"] > time.time():
                requests.append(item)
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return sorted(requests, key=lambda item: (item["created"], item["id"]))


def approve(directory, request_id=None):
    requests = pending(directory)
    if request_id is not None:
        requests = [item for item in requests if item["id"] == request_id]
    if not requests:
        raise ValueError("No matching pending authentication request")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(3)
        client.connect(str(directory / ("a-" + requests[0]["id"] + ".sock")))
        client.sendall(b"approve")
        result = client.recv(32)
    if result != b"ok":
        raise ValueError("Another authentication dialog is open; try again when it closes")


class Notification:
    """Own the notification ID and receive actions/close events via D-Bus."""

    def __init__(self, prompt):
        import gi
        from gi.repository import Gio, GLib
        self.GLib = GLib
        self.proxy = Gio.DBusProxy.new_for_bus_sync(
            Gio.BusType.SESSION, Gio.DBusProxyFlags.DO_NOT_LOAD_PROPERTIES,
            None, "org.freedesktop.Notifications", "/org/freedesktop/Notifications",
            "org.freedesktop.Notifications", None)
        self.id = None
        self.event = None
        self.handler = self.proxy.connect("g-signal", self.on_signal)
        try:
            caps = self.proxy.call_sync("GetCapabilities", None, Gio.DBusCallFlags.NONE,
                                        2000, None).unpack()[0]
            actions = ["authenticate", "Authenticate"] if "actions" in caps else []
            hints = {"urgency": GLib.Variant("y", 2),
                     "resident": GLib.Variant("b", True),
                     "transient": GLib.Variant("b", False)}
            body = html.escape(prompt) + "\nUse Authenticate, or run gtk-askpass.py --authenticate."
            self.id = self.proxy.call_sync(
                "Notify", GLib.Variant("(susssasa{sv}i)",
                    ("Polkitty", 0, "dialog-password", "Authentication pending",
                     body, actions, hints, 0)),
                Gio.DBusCallFlags.NONE, 2000, None).unpack()[0]
        except BaseException:
            self.proxy.disconnect(self.handler)
            raise

    def on_signal(self, proxy, sender, name, parameters):
        values = parameters.unpack()
        if self.id is None or not values or values[0] != self.id:
            return
        if name == "ActionInvoked" and values[1] == "authenticate":
            self.event = "authenticate"
        elif name == "NotificationClosed" and self.event is None:
            self.event = "closed"

    def poll(self):
        context = self.GLib.MainContext.default()
        for _ in range(32):
            if not context.iteration(False):
                break
        return self.event

    def close(self):
        from gi.repository import Gio, GLib
        self.proxy.disconnect(self.handler)
        try:
            self.proxy.call_sync("CloseNotification", GLib.Variant("(u)", (self.id,)),
                                 Gio.DBusCallFlags.NONE, 1000, None)
        except GLib.Error:
            pass


def notify(prompt):
    try:
        return Notification(prompt)
    except (ImportError, OSError, RuntimeError):
        return None
    except Exception as error:
        # A notification daemon is optional; the keyboard shortcut still works.
        from gi.repository import GLib
        if isinstance(error, GLib.Error):
            return None
        raise


def stop_notification(notice):
    if notice is not None:
        notice.close()


def try_dialog_lock(directory):
    fd = os.open(directory / "auth-dialog.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd
    except BlockingIOError:
        os.close(fd)
        return None
    except BaseException:
        os.close(fd)
        raise


def wait_for_approval(directory, prompt, deadline, parent):
    request_id = secrets.token_hex(12)
    base = directory / ("a-" + request_id)
    socket_path, metadata = base.with_suffix(".sock"), base.with_suffix(".json")
    notice = None
    next_notice = 0.0
    lock = None
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
        try:
            server.bind(str(socket_path))
            os.chmod(socket_path, 0o600)
            server.listen(4)
            server.settimeout(0.2)
            now = time.time()
            with metadata.open("x") as file:
                json.dump({"id": request_id, "prompt": prompt, "created": now,
                           "expires": None if deadline == float("inf") else
                           now + max(0, deadline - time.monotonic())}, file)
            while time.monotonic() < deadline and os.getppid() == parent:
                if notice is None and time.monotonic() >= next_notice:
                    notice = notify(prompt)
                    next_notice = time.monotonic() + NOTICE_RETRY
                if notice is not None:
                    event = notice.poll()
                    if event is not None:
                        stop_notification(notice)
                        notice = None
                        next_notice = time.monotonic() + NOTICE_RETRY
                        if event == "authenticate":
                            if time.monotonic() >= deadline or os.getppid() != parent:
                                return None
                            lock = try_dialog_lock(directory)
                            if lock is not None:
                                return lock
                        # Dismissal or a busy dialog must not lose the pending notice.
                        # A later dialog still requires another explicit approval.
                try:
                    connection, _ = server.accept()
                except socket.timeout:
                    continue
                with connection:
                    connection.settimeout(0.2)
                    try:
                        if connection.recv(32) != b"approve":
                            continue
                        if time.monotonic() >= deadline or os.getppid() != parent:
                            return None
                        lock = try_dialog_lock(directory)
                        connection.sendall(b"ok" if lock is not None else b"busy")
                    except OSError:
                        if lock is not None:
                            os.close(lock)
                            lock = None
                        continue
                    if lock is not None:
                        return lock
            return None
        finally:
            stop_notification(notice)
            socket_path.unlink(missing_ok=True)
            metadata.unlink(missing_ok=True)


def password_dialog(prompt, deadline, parent):
    # GTK is not initialized and no window exists until explicit approval.
    import gi
    gi.require_version("Gtk", "3.0")
    from gi.repository import GLib, Gtk

    if time.monotonic() >= deadline or os.getppid() != parent:
        return 1
    dialog = Gtk.Dialog(title="Polkitty Authentication")
    dialog.add_buttons("Cancel", Gtk.ResponseType.CANCEL, "OK", Gtk.ResponseType.OK)
    dialog.set_default_response(Gtk.ResponseType.OK)
    box = dialog.get_content_area()
    label = Gtk.Label(label=prompt)
    label.set_line_wrap(True)
    box.add(label)
    entry = Gtk.Entry()
    entry.set_visibility(False)
    entry.set_activates_default(True)
    box.add(entry)

    def expire():
        if time.monotonic() >= deadline or os.getppid() != parent:
            dialog.response(Gtk.ResponseType.CANCEL)
        return True

    timer = GLib.timeout_add(250, expire)
    try:
        dialog.show_all()
        entry.grab_focus()
        response = dialog.run()
        if (response == Gtk.ResponseType.OK and time.monotonic() < deadline
                and os.getppid() == parent):
            print(entry.get_text(), flush=True)
            return 0
        return 1
    finally:
        GLib.source_remove(timer)
        entry.set_text("")
        dialog.destroy()


def main():
    def terminate(signum, frame):
        raise SystemExit(1)
    signal.signal(signal.SIGTERM, terminate)
    os.umask(0o077)
    directory = queue_dir()
    control = os.environ.get("POLKITTY_ASKPASS_REQUEST") != "1"
    if control and sys.argv[1:] == ["--pending"]:
        for item in pending(directory):
            print(item["id"], item["prompt"].replace("\n", " | "))
        return 0
    if control and len(sys.argv) in (2, 3) and sys.argv[1] == "--authenticate":
        approve(directory, sys.argv[2] if len(sys.argv) == 3 else None)
        return 0
    prompt = sys.argv[1] if len(sys.argv) > 1 else "Password:"
    context = [os.environ.get("POLKITTY_AUTH_HOST"), os.environ.get("POLKITTY_AUTH_JOB")]
    prompt = "\n".join([text for text in context if text] + [prompt])[:2048]
    prompt = "".join(char if char.isprintable() or char == "\n" else " " for char in prompt)
    timeout = float(os.environ.get("POLKITTY_AUTH_TIMEOUT", AUTH_TIMEOUT))
    if not 0 <= timeout < float("inf"):
        raise ValueError("POLKITTY_AUTH_TIMEOUT must be finite and non-negative")
    deadline = time.monotonic() + timeout if timeout else float("inf")
    parent = os.getppid()
    if parent == 1:
        return 1
    lock = wait_for_approval(directory, prompt, deadline, parent)
    if lock is None:
        return 1
    try:
        return password_dialog(prompt, deadline, parent)
    finally:
        os.close(lock)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, ImportError) as error:
        print(f"polkitty askpass: {error}", file=sys.stderr)
        sys.exit(1)
