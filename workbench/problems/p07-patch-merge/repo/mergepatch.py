def merge_patch(target, patch):
    target.update(patch)
    return target


def diff(old, new):
    return {k: v for k, v in new.items() if old.get(k) != v}
