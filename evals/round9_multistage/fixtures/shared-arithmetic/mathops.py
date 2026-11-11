def _apply(a, b):
    """Shared arithmetic primitive used by both public operations."""
    return a - b


def add(a, b):
    return _apply(a, b)


def subtract(a, b):
    return _apply(a, b)
