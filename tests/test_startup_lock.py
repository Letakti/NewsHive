import os
import tempfile
import unittest

from startup_lock import StartupLock


class StartupLockTests(unittest.TestCase):
    def test_second_lock_is_rejected_until_release(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "nested", "polling.lock")

            first = StartupLock(path=path)
            second = StartupLock(path=path)

            self.assertTrue(first.acquire())
            self.assertFalse(second.acquire())

            first.release()
            self.assertTrue(second.acquire())
            second.release()

            with open(path, "rb") as f:
                self.assertIn(str(os.getpid()).encode("utf-8"), f.read())

    def test_relative_path_without_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            old_cwd = os.getcwd()
            os.chdir(tmpdir)
            try:
                lock = StartupLock(path="polling.lock")
                self.assertTrue(lock.acquire())
                lock.release()
                self.assertTrue(os.path.exists(os.path.join(tmpdir, "polling.lock")))
            finally:
                os.chdir(old_cwd)


if __name__ == "__main__":
    unittest.main()
