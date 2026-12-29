class CycleError(ValueError):
    def __init__(self, cycle):
        super().__init__("cycle: " + " -> ".join(cycle))
        self.cycle = cycle


def order(deps):
    out = []

    def visit(node):
        if node not in out:
            for dep in deps.get(node, ()):
                visit(dep)
            out.append(node)

    for node in deps:
        visit(node)
    return out


def layers(deps):
    raise NotImplementedError
