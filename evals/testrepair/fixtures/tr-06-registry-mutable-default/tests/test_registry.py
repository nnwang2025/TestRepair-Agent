import unittest

from registry import register


class RegistryTests(unittest.TestCase):
    def test_first_registration(self):
        self.assertEqual(register("a"), ["a"])

    def test_calls_do_not_share_default_state(self):
        self.assertEqual(register("b"), ["b"])

    def test_explicit_registry_is_used(self):
        self.assertEqual(register("c", ["existing"]), ["existing", "c"])


if __name__ == "__main__":
    unittest.main()
