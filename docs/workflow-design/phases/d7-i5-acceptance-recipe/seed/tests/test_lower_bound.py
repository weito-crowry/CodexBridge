import unittest

from lower_bound import clamp_min


class LowerBoundTests(unittest.TestCase):
    def test_values_below_minimum_are_clamped(self) -> None:
        self.assertEqual(clamp_min(-2, 0), 0)

    def test_values_at_or_above_minimum_are_preserved(self) -> None:
        self.assertEqual(clamp_min(3, 0), 3)


if __name__ == "__main__":
    unittest.main()
