from quantity import parse_quantity


def restock(stock, rows):
    for sku, raw in rows:
        stock[sku] = stock.get(sku, 0) + parse_quantity(raw)
    return stock
