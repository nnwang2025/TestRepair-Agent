import unittest

from clamp import clamp


class ClampTests(unittest.TestCase):
    def test_below_range(self):
        self.assertEqual(clamp(-1, 0, 10), 0)

    def test_above_range(self):
        self.assertEqual(clamp(12, 0, 10), 10)

    def test_inside_range(self):
        self.assertEqual(clamp(5, 0, 10), 5)


if __name__ == "__main__":
    unittest.main()
