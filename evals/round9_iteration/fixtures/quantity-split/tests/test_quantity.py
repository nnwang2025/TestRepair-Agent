import unittest

from quantity import parse_quantity


class ParseQuantityTests(unittest.TestCase):
    def test_word_is_rejected(self):
        with self.assertRaises(ValueError):
            parse_quantity("many")

    def test_blank_is_rejected(self):
        with self.assertRaises(ValueError):
            parse_quantity("   ")

    def test_fraction_is_rejected(self):
        with self.assertRaises(ValueError):
            parse_quantity("1.5")

    def test_explicit_plus_sign_is_rejected(self):
        with self.assertRaises(ValueError):
            parse_quantity("+4")

    def test_digit_separators_are_rejected(self):
        with self.assertRaises(ValueError):
            parse_quantity("1_000")

    def test_unicode_digits_are_rejected(self):
        with self.assertRaises(ValueError):
            parse_quantity("١٢")

    def test_negative_quantity_is_accepted(self):
        self.assertEqual(parse_quantity("-4"), -4)

    def test_whitespace_wrapped_quantity_is_accepted(self):
        self.assertEqual(parse_quantity(" 12 "), 12)

    def test_zero_is_accepted(self):
        self.assertEqual(parse_quantity("0"), 0)


if __name__ == "__main__":
    unittest.main()
