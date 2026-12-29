from fnmatch import fnmatch


def match(pattern, path):
    return fnmatch(path, pattern)
