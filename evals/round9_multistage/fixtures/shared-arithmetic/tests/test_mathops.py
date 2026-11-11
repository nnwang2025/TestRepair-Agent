import unittest

from mathops import add, subtract


class MathOpsTests(unittest.TestCase):
    def test_add_positive_numbers(self):
        self.assertEqual(add(2, 3), 5)

    def test_add_negative_numbers(self):
        self.assertEqual(add(-2, -3), -5)

    def test_subtract_positive_numbers(self):
        self.assertEqual(subtract(5, 2), 3)

    def test_subtract_negative_result(self):
        self.assertEqual(subtract(2, 8), -6)


if __name__ == "__main__":
    unittest.main()
