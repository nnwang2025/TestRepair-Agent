def parse_quantity(text):
    try:
        return int(text)
    except ValueError:
        return 0
