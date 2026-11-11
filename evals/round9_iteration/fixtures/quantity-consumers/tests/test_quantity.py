import unittest

from inventory import restock
from quantity import parse_quantity
from settings import load_settings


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

    def test_negative_quantity_is_accepted(self):
        self.assertEqual(parse_quantity("-4"), -4)


class SettingsTests(unittest.TestCase):
    def test_invalid_quantity_uses_default(self):
        self.assertEqual(load_settings(["retries=oops"]), {"retries": 0})

    def test_valid_settings_are_loaded(self):
        self.assertEqual(
            load_settings(["retries=3", "workers = 2"]),
            {"retries": 3, "workers": 2},
        )


class InventoryTests(unittest.TestCase):
    def test_invalid_row_does_not_change_existing_stock(self):
        self.assertEqual(restock({"A": 2}, [("A", "oops")]), {"A": 2})

    def test_valid_rows_accumulate(self):
        self.assertEqual(
            restock({"A": 2}, [("A", "3"), ("B", "1")]),
            {"A": 5, "B": 1},
        )


if __name__ == "__main__":
    unittest.main()
