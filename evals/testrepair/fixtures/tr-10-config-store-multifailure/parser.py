def parse_pairs(text):
    result = []
    for line in text.splitlines():
        if line:
            key, value = line.split("=", 1)
            result.append((key, value))
    return result
