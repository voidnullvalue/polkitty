#!/usr/bin/python3
"""Deferred GTK askpass: notifications and approval contain no credentials."""

import fcntl
import html
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time

AUTH_TIMEOUT = 120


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
            if item["expires"] > time.time():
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


def notify(prompt, with_action=True):
    executable = shutil.which("notify-send")
    if not executable:
        return None
    arguments = [executable, "--app-name=Polkitty", "--expire-time=10000"]
    if with_action:
        arguments += ["--wait", "--action=authenticate=Authenticate"]
    body = html.escape(prompt) + "\nUse Authenticate, or run gtk-askpass.py --authenticate."
    try:
        return subprocess.Popen(arguments + ["--", "Authentication pending", body],
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL)
    except OSError:
        return None


def stop_notification(process):
    if process is None:
        return
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
    process.stdout.close()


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
    process = None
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
                           "expires": now + max(0, deadline - time.monotonic())}, file)
            process = notify(prompt)
            while time.monotonic() < deadline and os.getppid() == parent:
                if process is not None and process.poll() is not None:
                    action = process.stdout.read().strip()
                    code = process.returncode
                    stop_notification(process)
                    process = None
                    if code == 0 and action == b"authenticate":
                        lock = try_dialog_lock(directory)
                        if lock is not None:
                            return lock
                        # Do not open a second dialog later without another approval.
                        process = notify(prompt, with_action=False)
                    elif code != 0:
                        # Older notify-send versions may not support actions.
                        process = notify(prompt, with_action=False)
                        if process is not None:
                            try:
                                process.wait(timeout=1)
                            except subprocess.TimeoutExpired:
                                pass
                            stop_notification(process)
                            process = None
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
            stop_notification(process)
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
    deadline = time.monotonic() + AUTH_TIMEOUT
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
