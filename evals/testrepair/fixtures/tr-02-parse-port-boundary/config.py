def parse_port(text):
    value = int(text)
    if value > 65535:
        raise ValueError("port out of range")
    return value
