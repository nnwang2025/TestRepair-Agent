import unittest

from dedupe import unique


class DedupeTests(unittest.TestCase):
    def test_first_occurrence_order(self):
        self.assertEqual(unique([3, 1, 3, 2]), [3, 1, 2])

    def test_empty_input(self):
        self.assertEqual(unique([]), [])

    def test_strings(self):
        self.assertEqual(unique(["b", "a", "b"]), ["b", "a"])


if __name__ == "__main__":
    unittest.main()
