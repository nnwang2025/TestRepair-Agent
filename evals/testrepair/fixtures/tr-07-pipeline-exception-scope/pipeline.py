def run(step, value):
    try:
        return step(value)
    except Exception:
        return None
