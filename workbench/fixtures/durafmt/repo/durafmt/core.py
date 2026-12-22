"""Duration helpers. See TASK.md for the specification."""

UNITS = {"d": 86400, "h": 3600, "m": 60, "s": 1}


def humanize(seconds):
    """Format whole seconds as e.g. '1h 1m 1s'."""
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{days}d {hours}h {minutes}m {secs}s"


def parse_duration(text):
    """Total seconds of a text such as '1h 30m'."""
    total = 0
    for part in text.split(" "):
        total += int(part[:-1]) * UNITS[part[-1]]
    return total


def short_clock(seconds):
    """Format whole seconds as a clock, e.g. '1:02:05'."""
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes}:{secs}"
