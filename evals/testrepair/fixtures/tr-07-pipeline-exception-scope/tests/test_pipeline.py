import unittest

from pipeline import run


class PipelineTests(unittest.TestCase):
    def test_value_error_becomes_none(self):
        self.assertIsNone(run(lambda value: int("not-a-number"), 1))

    def test_unrelated_errors_propagate(self):
        def fail(value):
            raise TypeError("wrong input type")

        with self.assertRaises(TypeError):
            run(fail, 1)

    def test_normal_result_is_returned(self):
        self.assertEqual(run(lambda value: value + 1, 2), 3)


if __name__ == "__main__":
    unittest.main()
