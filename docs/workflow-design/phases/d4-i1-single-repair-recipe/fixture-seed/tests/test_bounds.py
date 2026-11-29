import unittest

from src.bounds import is_within_limit


class BoundsTests(unittest.TestCase):
    def test_value_below_limit_is_accepted(self) -> None:
        self.assertTrue(is_within_limit(9, 10))

    def test_value_equal_to_limit_is_accepted(self) -> None:
        self.assertTrue(is_within_limit(10, 10))

    def test_value_above_limit_is_rejected(self) -> None:
        self.assertFalse(is_within_limit(11, 10))


if __name__ == "__main__":
    unittest.main()
