from quantity import parse_quantity

DEFAULT_RETRIES = 0


def load_settings(lines):
    result = {}
    for line in lines:
        if not line.strip():
            continue
        key, raw = line.split("=", 1)
        value = parse_quantity(raw.strip())
        if value == 0:
            value = DEFAULT_RETRIES
        result[key.strip()] = value
    return result
