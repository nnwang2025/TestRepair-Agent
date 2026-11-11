import unittest

from service import enabled


class FlagServiceTests(unittest.TestCase):
    def test_case_insensitive_flag(self):
        self.assertTrue(enabled("DEBUG, trace", "debug"))

    def test_whitespace_is_ignored(self):
        self.assertTrue(enabled(" info ", "info"))

    def test_absent_flag(self):
        self.assertFalse(enabled("debug", "trace"))


if __name__ == "__main__":
    unittest.main()
