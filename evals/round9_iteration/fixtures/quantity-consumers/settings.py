from quantity import parse_quantity

DEFAULT_RETRIES = 0


def load_settings(lines):
    result = {}
    for line in lines:
        if not line.strip():
            continue
        key, raw = line.split("=", 1)
        result[key.strip()] = parse_quantity(raw.strip())
    return result
