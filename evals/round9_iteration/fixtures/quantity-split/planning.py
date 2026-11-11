from quantity import parse_quantity


def planned_units(rows):
    total = 0
    for _, raw in rows:
        total += parse_quantity(raw)
    return total
