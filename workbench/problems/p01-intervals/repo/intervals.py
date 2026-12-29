def merge(intervals):
    out = []
    for start, end in sorted(intervals):
        if out and start < out[-1][1]:
            out[-1] = (out[-1][0], end)
        else:
            out.append((start, end))
    return out


def subtract(base, holes):
    raise NotImplementedError


def gaps(intervals, lo, hi):
    raise NotImplementedError
