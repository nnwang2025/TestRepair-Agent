import unittest

from inventory import restock
from planning import planned_units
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


class SettingsTests(unittest.TestCase):
    def test_invalid_quantity_uses_default(self):
        self.assertEqual(load_settings(["retries=oops"]), {"retries": 0})

    def test_valid_settings_are_loaded(self):
        self.assertEqual(
            load_settings(["retries=3", "workers = 2"]),
            {"retries": 3, "workers": 2},
        )

    def test_zero_setting_is_kept(self):
        self.assertEqual(load_settings(["retries=0"]), {"retries": 0})


class InventoryTests(unittest.TestCase):
    def test_invalid_existing_row_does_not_change_stock(self):
        self.assertEqual(restock({"A": 2}, [("A", "oops")]), {"A": 2})

    def test_invalid_new_sku_is_not_added(self):
        self.assertEqual(restock({}, [("B", "many")]), {})

    def test_zero_quantity_does_not_create_new_sku(self):
        self.assertEqual(restock({}, [("B", "0")]), {})

    def test_valid_rows_accumulate(self):
        self.assertEqual(
            restock({"A": 2}, [("A", "3"), ("B", "1")]),
            {"A": 5, "B": 1},
        )


class PlanningTests(unittest.TestCase):
    def test_invalid_rows_contribute_zero(self):
        self.assertEqual(planned_units([("A", "oops"), ("B", "1.5")]), 0)

    def test_valid_rows_sum(self):
        self.assertEqual(planned_units([("A", "2"), ("B", "-1"), ("C", "4")]), 5)


if __name__ == "__main__":
    unittest.main()
