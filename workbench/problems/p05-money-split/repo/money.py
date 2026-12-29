def parse_amount(text):
    return int(float(text) * 100)


def split(total, weights):
    whole = sum(weights)
    return [round(total * w / whole) for w in weights]
