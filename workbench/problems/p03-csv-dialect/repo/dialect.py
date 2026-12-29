def parse(text, delimiter=","):
    return [line.split(delimiter) for line in text.splitlines()]


def dump(rows, delimiter=","):
    return "".join(delimiter.join(row) + "\n" for row in rows)
