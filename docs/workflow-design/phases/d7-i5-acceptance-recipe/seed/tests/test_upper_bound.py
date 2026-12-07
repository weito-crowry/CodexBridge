import unittest

from upper_bound import clamp_max


class UpperBoundTests(unittest.TestCase):
    def test_values_above_maximum_are_clamped(self) -> None:
        self.assertEqual(clamp_max(12, 10), 10)

    def test_values_at_or_below_maximum_are_preserved(self) -> None:
        self.assertEqual(clamp_max(7, 10), 7)


if __name__ == "__main__":
    unittest.main()
