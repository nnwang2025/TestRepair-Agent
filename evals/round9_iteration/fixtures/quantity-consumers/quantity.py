def parse_quantity(text):
    """Parse an integer quantity from operator input."""
    try:
        return int(text)
    except ValueError:
        return 0
