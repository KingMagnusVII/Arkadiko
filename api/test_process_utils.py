"""Regression tests for subprocess tree cleanup."""
import signal
import unittest
from unittest.mock import patch

from process_utils import terminate_process_tree


class ProcessTreeTerminationTests(unittest.TestCase):
    def test_windows_uses_taskkill_with_tree_flag(self):
        with patch("process_utils.os.name", "nt"), patch("process_utils.subprocess.run") as run:
            terminate_process_tree(1234)

        args, kwargs = run.call_args
        self.assertEqual(args[0], ["taskkill", "/PID", "1234", "/T", "/F"])
        self.assertFalse(kwargs["check"])
        self.assertEqual(kwargs["timeout"], 10)

    def test_posix_kills_the_process_group(self):
        with patch("process_utils.os.name", "posix"), patch("process_utils.os.killpg") as killpg:
            terminate_process_tree(4321)

        killpg.assert_called_once_with(4321, signal.SIGKILL)

    def test_invalid_process_ids_are_ignored(self):
        with patch("process_utils.subprocess.run") as run, patch("process_utils.os.killpg") as killpg:
            for pid in (0, -1, None):
                terminate_process_tree(pid)

        run.assert_not_called()
        killpg.assert_not_called()


if __name__ == "__main__":
    unittest.main()
