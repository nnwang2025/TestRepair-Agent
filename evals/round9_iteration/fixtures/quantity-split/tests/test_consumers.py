import unittest

from inventory import restock
from planning import planned_units
from settings import load_settings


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
