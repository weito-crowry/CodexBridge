import unittest

from src.bounds import is_within_range


class BoundsTests(unittest.TestCase):
    def test_value_at_lower_bound_is_accepted(self) -> None:
        self.assertTrue(is_within_range(0, 0, 10))

    def test_value_between_bounds_is_accepted(self) -> None:
        self.assertTrue(is_within_range(5, 0, 10))

    def test_value_at_upper_bound_is_accepted(self) -> None:
        self.assertTrue(is_within_range(10, 0, 10))

    def test_value_below_lower_bound_is_rejected(self) -> None:
        self.assertFalse(is_within_range(-1, 0, 10))

    def test_value_above_upper_bound_is_rejected(self) -> None:
        self.assertFalse(is_within_range(11, 0, 10))


if __name__ == "__main__":
    unittest.main()
