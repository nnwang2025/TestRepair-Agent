import unittest

from safe import parse_quantity


class ParseQuantityTests(unittest.TestCase):
    def test_valid_quantity(self):
        self.assertEqual(parse_quantity("3"), 3)

    def test_empty_value_is_invalid(self):
        with self.assertRaises(ValueError):
            parse_quantity("")

    def test_word_is_invalid(self):
        with self.assertRaises(ValueError):
            parse_quantity("many")


if __name__ == "__main__":
    unittest.main()
