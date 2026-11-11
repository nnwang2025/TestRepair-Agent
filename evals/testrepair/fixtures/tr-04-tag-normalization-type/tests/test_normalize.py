import unittest

from normalize import normalize_tags


class NormalizeTagsTests(unittest.TestCase):
    def test_deduplicates_and_trims(self):
        self.assertEqual(normalize_tags([" A ", "b", "A"]), ["a", "b"])

    def test_empty_input(self):
        self.assertEqual(normalize_tags([]), [])

    def test_blank_tags_are_ignored(self):
        self.assertEqual(normalize_tags([" ", "x"]), ["x"])


if __name__ == "__main__":
    unittest.main()
