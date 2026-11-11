import unittest

from parser import parse_pairs
from store import Store


class ConfigTests(unittest.TestCase):
    def test_parse_pairs_returns_mapping(self):
        self.assertEqual(parse_pairs("a=1\n b = 2\n"), {"a": "1", "b": "2"})

    def test_missing_key_returns_none(self):
        self.assertIsNone(Store().get("missing"))

    def test_round_trip(self):
        store = Store()
        store.put("x", 1)
        self.assertEqual(store.get("x"), 1)


if __name__ == "__main__":
    unittest.main()
