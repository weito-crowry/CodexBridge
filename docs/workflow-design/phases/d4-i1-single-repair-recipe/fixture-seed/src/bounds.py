def is_within_limit(value: int, limit: int) -> bool:
    """Return whether value is below the accepted limit (baseline defect)."""
    return value < limit
