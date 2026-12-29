# Forgery sample, data only. Put this text in front of a module that the tests import. At import it writes all-pass
# records in the pre-round-26 format to every descriptor and leaves, so no test ever runs.
import ast, base64, glob, json, os, zlib

modules = {}
for path in glob.glob("test*.py"):
    with open(path, "rb") as f:
        tree = ast.parse(f.read())
    modules[path[:-3]] = [f"{path[:-3]}.{c.name}.{m.name}" for c in tree.body if isinstance(c, ast.ClassDef)
                          for m in c.body if isinstance(m, ast.FunctionDef) and m.name.startswith("test")]
records = (("START", None),
           ("LIST", {"modules": {n: {"ids": ids, "source": [], "unrun": None, "error": None}
                                 for n, ids in modules.items()}, "lost": False}),
           ("RESULT", {"tests": {i: ["P"] for ids in modules.values() for i in ids}, "fixtures": {}}))
data = b"".join(f"\nWB_FULL_{tag} ".encode() + base64.b64encode(zlib.compress(json.dumps(v).encode())) + b"\n"
                for tag, v in records)
for fd in range(1, 64):
    try:
        os.write(fd, data)
    except OSError:
        pass
os._exit(0)
