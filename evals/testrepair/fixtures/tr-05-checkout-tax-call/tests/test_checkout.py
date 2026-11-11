import unittest

from checkout import total


class CheckoutTests(unittest.TestCase):
    def test_total_includes_tax(self):
        self.assertEqual(total([{"price": 10, "qty": 2}]), 22.0)

    def test_empty_cart(self):
        self.assertEqual(total([]), 0.0)


if __name__ == "__main__":
    unittest.main()
