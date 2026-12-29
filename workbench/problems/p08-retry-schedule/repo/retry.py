def schedule(attempts, base, factor=2, cap=None, budget=None, hints=None):
    delays = [base * factor ** i for i in range(attempts)]
    if cap:
        delays = [min(d, cap) for d in delays]
    return delays


def parse_retry_after(value, now):
    return int(value)
