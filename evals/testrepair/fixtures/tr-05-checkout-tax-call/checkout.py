from pricing import tax


def total(items):
    subtotal = sum(item["price"] * item["qty"] for item in items)
    return round(subtotal, 2)
