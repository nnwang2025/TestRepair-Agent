def parse_flags(text):
    return [part.strip() for part in text.split(",") if part.strip()]
