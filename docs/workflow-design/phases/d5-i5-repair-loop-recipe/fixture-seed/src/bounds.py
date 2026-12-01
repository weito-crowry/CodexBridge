def is_within_range(value: int, lower: int, upper: int) -> bool:
    """Return whether value is strictly between the configured bounds."""
    return value > lower and value < upper
