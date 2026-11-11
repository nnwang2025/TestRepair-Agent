from quantity import parse_quantity


def restock(stock, rows):
    for sku, raw in rows:
        quantity = parse_quantity(raw)
        if quantity == 0:
            continue
        stock[sku] = stock.get(sku, 0) + quantity
    return stock
