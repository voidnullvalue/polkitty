"""Test the approval queue without GTK, credentials, or remote hosts."""
import importlib.util
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

spec = importlib.util.spec_from_file_location("askpass", Path(__file__).with_name("gtk-askpass.py"))
askpass = importlib.util.module_from_spec(spec)
spec.loader.exec_module(askpass)


class DeferredAuthTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.directory = Path(self.tmp.name)
        self.notifications = patch.object(askpass, "notify", return_value=None)
        self.notifications.start()
        self.addCleanup(self.notifications.stop)

    def request(self, prompt, timeout=2, parent=None):
        result = []
        thread = threading.Thread(target=lambda: result.append(askpass.wait_for_approval(
            self.directory, prompt, time.monotonic() + timeout,
            os.getppid() if parent is None else parent)))
        thread.start()
        self.addCleanup(thread.join, 3)
        return thread, result

    def wait_pending(self, count):
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline:
            items = askpass.pending(self.directory)
            if len(items) == count:
                return items
            time.sleep(0.01)
        self.fail(f"Expected {count} pending requests")

    def test_waits_for_explicit_approval_and_cleans_up(self):
        thread, result = self.request("host A")
        items = self.wait_pending(1)
        self.assertTrue(thread.is_alive())
        self.assertEqual(items[0]["prompt"], "host A")
        askpass.approve(self.directory, items[0]["id"])
        thread.join(1)
        self.assertFalse(thread.is_alive())
        self.assertIsInstance(result[0], int)
        os.close(result[0])
        self.assertEqual(askpass.pending(self.directory), [])

    def test_concurrent_approval_does_not_queue_focus_change(self):
        a, first = self.request("host A")
        self.wait_pending(1)
        b, second = self.request("host B")
        items = self.wait_pending(2)
        askpass.approve(self.directory)
        a.join(1)
        self.assertIsInstance(first[0], int)
        try:
            with self.assertRaisesRegex(ValueError, "Another authentication"):
                askpass.approve(self.directory, items[1]["id"])
            self.assertTrue(b.is_alive())
        finally:
            os.close(first[0])
        self.assertTrue(b.is_alive())
        askpass.approve(self.directory, items[1]["id"])
        b.join(1)
        os.close(second[0])

    def test_dismissed_notice_reappears_until_approval(self):
        first, second = Mock(), Mock()
        first.poll.return_value = "closed"
        second.poll.return_value = None
        self.notifications.stop()
        with patch.object(askpass, "NOTICE_RETRY", 0.01), \
                patch.object(askpass, "notify", side_effect=[first, second]) as notify:
            thread, result = self.request("host A", timeout=3)
            self.wait_pending(1)
            deadline = time.monotonic() + 1
            while notify.call_count < 2 and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(notify.call_count, 2)
            first.close.assert_called_once()
            self.assertTrue(thread.is_alive())
            askpass.approve(self.directory)
            thread.join(1)
            self.assertFalse(thread.is_alive())
            os.close(result[0])
            second.close.assert_called_once()

    def test_unlimited_request_has_no_expiration(self):
        thread, result = self.request("host A", timeout=float("inf"))
        items = self.wait_pending(1)
        self.assertIsNone(items[0]["expires"])
        self.assertTrue(thread.is_alive())
        askpass.approve(self.directory, items[0]["id"])
        thread.join(1)
        self.assertFalse(thread.is_alive())
        os.close(result[0])

    def test_expiration_cancels_and_removes_request(self):
        thread, result = self.request("expire", timeout=0.3)
        self.wait_pending(1)
        thread.join(2)
        self.assertEqual(result, [None])
        self.assertEqual(askpass.pending(self.directory), [])

    def test_parent_disappearance_cancels(self):
        thread, result = self.request("orphan", parent=-1)
        thread.join(1)
        self.assertEqual(result, [None])
        self.assertEqual(askpass.pending(self.directory), [])

    def test_unknown_id_does_not_approve_other_request(self):
        thread, result = self.request("host A")
        self.wait_pending(1)
        with self.assertRaisesRegex(ValueError, "No matching"):
            askpass.approve(self.directory, "wrong")
        self.assertTrue(thread.is_alive())
        askpass.approve(self.directory)
        thread.join(1)
        os.close(result[0])


if __name__ == "__main__":
    unittest.main()
