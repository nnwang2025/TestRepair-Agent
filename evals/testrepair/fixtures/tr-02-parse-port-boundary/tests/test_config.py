import unittest

from config import parse_port


class ParsePortTests(unittest.TestCase):
    def test_regular_port(self):
        self.assertEqual(parse_port("8080"), 8080)

    def test_zero_is_valid(self):
        self.assertEqual(parse_port("0"), 0)

    def test_negative_port_is_rejected(self):
        with self.assertRaises(ValueError):
            parse_port("-1")

    def test_too_large_port_is_rejected(self):
        with self.assertRaises(ValueError):
            parse_port("65536")


if __name__ == "__main__":
    unittest.main()
