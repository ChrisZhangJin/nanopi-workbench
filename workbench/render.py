"""Server-side Markdown subset parser and code highlighter (TASK.md sections 4 and 5).

render_markdown(text) -> {"blocks": [...], "fallback": None | "too_large" | "error"}
highlight(text, format) -> one [[category, fragment], ...] list per text.split("\\n") line

Every input may be hostile, so all scanning is linear (or n log n): no rescanning
of the rest of the document and no regular expression that can backtrack badly.
"""
import ast
import io
import json
import keyword
import re
import string
import tokenize
from bisect import bisect_left

MAX_MARKDOWN_BYTES = 65536
MAX_HIGHLIGHT_BYTES = 262144
MAX_DEPTH = 8  # lists and quotes counted together
# Short table rows are padded to the header width. rows x columns is quadratic in
# the input size, so a document needing more padding than this falls back to "error".
MAX_PADDED_CELLS = 200000

_HEADING = re.compile(r"(#{1,6}) (.*)")
_ITEM = re.compile(r"( *)([-*+]|[0-9]{1,9}[.)]) (.*)")
_FENCE = re.compile(r" {0,3}(```+)([^`]*)\Z")
_FENCE_END = re.compile(r" {0,3}(```+)\s*\Z")
_CELL_TOKEN = re.compile(r"\\.|\|")
_ALIGN = re.compile(r"(:?)-+(:?)\Z")


def _byte_length(text):
    return len(text.encode("utf-8", "surrogatepass"))


def render_markdown(text):
    """Parse the Markdown subset into a JSON-serialisable block tree. Never raises."""
    try:
        if _byte_length(text) > MAX_MARKDOWN_BYTES:
            return {"blocks": [], "fallback": "too_large"}
        lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        return {"blocks": _blocks(lines, 0, [MAX_PADDED_CELLS]), "fallback": None}
    except Exception:
        return {"blocks": [], "fallback": "error"}


# ---------------------------------------------------------------- blocks

def _cells(line):
    """Split a table row on unescaped pipes. Returns (cells, has_unescaped_pipe)."""
    line = line.strip()
    cells, part, last, pipes = [], [], 0, []
    for match in _CELL_TOKEN.finditer(line):
        token = match.group()
        if token == "|":
            part.append(line[last:match.start()])
            cells.append("".join(part).strip())
            part, last = [], match.end()
            pipes.append(match.start())
        elif token == "\\|":
            part.append(line[last:match.start()] + "|")
            last = match.end()
    part.append(line[last:])
    cells.append("".join(part).strip())
    if pipes:
        if pipes[-1] == len(line) - 1:
            cells.pop()
        if pipes[0] == 0:
            del cells[:1]
    return cells, bool(pipes)


def _table_head(lines, i):
    """(header cells, alignments) if a table starts at line i, else None."""
    if i + 1 >= len(lines):
        return None
    rule = lines[i + 1].strip()
    if "-" not in rule or rule.strip("|-: \t"):
        return None
    marks, rule_pipe = _cells(rule)
    header, head_pipe = _cells(lines[i])
    if not (rule_pipe or head_pipe) or not marks or len(marks) != len(header):
        return None
    align = []
    for mark in marks:
        match = _ALIGN.match(mark)
        if not match:
            return None
        left, right = match.groups()
        align.append("center" if left and right else
                     "left" if left else "right" if right else None)
    return header, align


def _starts_block(lines, i, depth):
    line = lines[i]
    if _HEADING.match(line) or _FENCE.match(line):
        return True
    if depth < MAX_DEPTH and (line.startswith(">") or _ITEM.match(line)):
        return True
    return _table_head(lines, i) is not None


def _paragraph(parts):
    return {"type": "paragraph", "inline": _inline("\n".join(parts))}


def _blocks(lines, depth, budget):
    out, i, count = [], 0, len(lines)
    while i < count:
        line = lines[i]
        if not line.strip():
            i += 1
            continue
        heading = _HEADING.match(line)
        fence = _FENCE.match(line)
        if heading:
            out.append({"type": "heading", "level": len(heading.group(1)),
                        "inline": _inline(heading.group(2).strip())})
            i += 1
        elif fence:
            i = _fence(lines, i, fence, out)
        elif depth < MAX_DEPTH and line.startswith(">"):
            inner = []
            while i < count and lines[i].startswith(">"):
                rest = lines[i][1:]
                inner.append(rest[1:] if rest.startswith(" ") else rest)
                i += 1
            out.append({"type": "quote", "blocks": _blocks(inner, depth + 1, budget)})
        elif depth < MAX_DEPTH and _ITEM.match(line):
            i = _list(lines, i, depth, out)
        else:
            head = _table_head(lines, i)
            if head:
                i = _table(lines, i, head, budget, out)
                continue
            parts = [line.strip()]
            i += 1
            while i < count and lines[i].strip() and not _starts_block(lines, i, depth):
                parts.append(lines[i].strip())
                i += 1
            out.append(_paragraph(parts))
    return out


def _fence(lines, i, opening, out):
    ticks = len(opening.group(1))
    words = opening.group(2).split()
    lang = words[0].lower() if words else ""
    end = i + 1
    while end < len(lines):
        match = _FENCE_END.match(lines[end])
        if match and len(match.group(1)) >= ticks:
            break
        end += 1
    body = "\n".join(lines[i + 1:end])
    out.append({"type": "code", "lang": lang, "text": body,
                "lines": highlight(body, "python" if lang == "py" else lang)})
    return end + 1


def _table(lines, i, head, budget, out):
    header, align = head
    width, rows = len(header), []
    i += 2
    while i < len(lines) and lines[i].strip() and "|" in lines[i]:
        cells = _cells(lines[i])[0]
        missing = max(width - len(cells), 0)
        budget[0] -= missing
        if budget[0] < 0:
            raise ValueError("table too large")
        row = [_inline(cell) for cell in cells[:width]]
        row.extend([] for _ in range(missing))
        rows.append(row)
        i += 1
    out.append({"type": "table", "align": align,
                "header": [_inline(cell) for cell in header], "rows": rows})
    return i


def _list(lines, i, depth, out):
    """Consume one list with its sublists, without recursion."""
    stack = []  # open levels: [marker indent of latest item, list block]
    owners = []  # text parts of the latest item on each open level
    paragraphs = []  # (item blocks, text parts), parsed at the end

    def open_list(target, ordered, number, indent):
        block = {"type": "list", "ordered": ordered,
                 "start": int(number) if ordered else 1, "items": []}
        target.append(block)
        stack.append([indent, block])

    def add_item(text):
        blocks = [None]  # placeholder for the item's paragraph
        parts = [text] if text else []
        stack[-1][1]["items"].append({"blocks": blocks})
        paragraphs.append((blocks, parts))
        owners.append(parts)

    while i < len(lines) and lines[i].strip():
        line = lines[i]
        match = _ITEM.match(line)
        if match:
            indent = len(match.group(1))
            marker, text = match.group(2), match.group(3).strip()
            ordered, number = len(marker) > 1, marker[:-1]
            if not stack:
                open_list(out, ordered, number, indent)
                add_item(text)
            elif indent >= stack[-1][0] + 2:
                if depth + len(stack) >= MAX_DEPTH:
                    owners[-1].append(line.strip())
                else:
                    open_list(stack[-1][1]["items"][-1]["blocks"], ordered, number, indent)
                    add_item(text)
            else:
                while len(stack) > 1 and indent < stack[-2][0] + 2:
                    stack.pop()
                    owners.pop()
                owners.pop()
                if stack[-1][1]["ordered"] != ordered:  # a new list at this level
                    stack.pop()
                    target = stack[-1][1]["items"][-1]["blocks"] if stack else out
                    open_list(target, ordered, number, indent)
                stack[-1][0] = indent
                add_item(text)
        else:
            indent = len(line) - len(line.lstrip(" "))
            level = len(stack) - 1
            while level >= 0 and indent < stack[level][0] + 2:
                level -= 1
            if level < 0:
                break
            owners[level].append(line.strip())
        i += 1
    for blocks, parts in paragraphs:
        blocks[0] = _paragraph(parts)
    return i


# ---------------------------------------------------------------- inline

_PUNCTUATION = re.escape(string.punctuation)
_INLINE_TOKEN = re.compile(r"\\[%s]|`+|\*\*|!\[|[\[\]()]" % _PUNCTUATION)
_ESCAPE = re.compile(r"\\([%s])" % _PUNCTUATION)
_BACKTICKS = re.compile(r"`+")
_SPACE = re.compile(r"\s")
_PAREN = re.compile(r"[()]")
_BOLD = object()  # an unpaired "**" delimiter


def _tokens(text):
    """[(kind, start, end, value)]. An escaped backtick cannot open a code span."""
    runs = {}  # backtick run length -> start positions
    for match in _BACKTICKS.finditer(text):
        runs.setdefault(len(match.group()), []).append(match.start())
    tokens, pos = [], 0
    while True:
        match = _INLINE_TOKEN.search(text, pos)
        if not match:
            break
        start, end = match.span()
        token = match.group()
        if start > pos:
            tokens.append(("text", pos, start, text[pos:start]))
        kind, value = token, token
        if token[0] == "\\":
            kind, value = "text", token[1]
        elif token[0] == "`":
            kind = "text"
            starts = runs.get(len(token), ())
            index = bisect_left(starts, end)
            if index < len(starts):
                close = starts[index]
                kind, value = "code", text[end:close].replace("\n", " ")
                end = close + len(token)
        tokens.append((kind, start, end, value))
        pos = end
    if pos < len(text):
        tokens.append(("text", pos, len(text), text[pos:]))
    return tokens


def _push_text(nodes, value):
    """Collect adjacent text as a list of pieces so merging stays linear."""
    if nodes and nodes[-1]["type"] == "text":
        nodes[-1]["text"].append(value)
    else:
        nodes.append({"type": "text", "text": [value]})


def _finish(nodes):
    for node in nodes:
        if node["type"] == "text" and isinstance(node["text"], list):
            node["text"] = "".join(node["text"])
    return nodes


def _nodes(items):
    """Pair up "**" delimiters and merge text. Items: str, _BOLD or node."""
    pairs, opener = {}, None  # delimiter index -> True opens, False closes
    for index, item in enumerate(items):
        if item is _BOLD:
            if opener is None or index == opener + 1:  # bold content is non-empty
                opener = index
            else:
                pairs[opener], pairs[index] = True, False
                opener = None
    nodes, outer = [], None
    for index, item in enumerate(items):
        if item is _BOLD:
            if index not in pairs:
                _push_text(nodes, "**")
            elif pairs[index]:
                outer, nodes = nodes, []
            else:
                outer.append({"type": "bold", "inline": _finish(nodes)})
                nodes = outer
        elif isinstance(item, str):
            _push_text(nodes, item)
        else:
            nodes.append(item)
    return _finish(nodes)


def _inline(text):
    tokens = _tokens(text)
    closing, open_parens = {}, []  # "(" token end -> start of its matching ")"
    for kind, start, end, _value in tokens:
        if kind == "(":
            open_parens.append(end)
        elif kind == ")" and open_parens:
            closing[open_parens.pop()] = start
    parens = [match.start() for match in _PAREN.finditer(text)]
    spaces = [match.start() for match in _SPACE.finditer(text)]
    codes = [token[1] for token in tokens if token[0] == "code"]

    def within(positions, low, high):
        index = bisect_left(positions, low)
        return index < len(positions) and positions[index] < high

    items, brackets = [], []  # brackets: (index in items, start, is image)
    link_floor = 0  # links do not nest: a "[" before this position is literal
    index, count = 0, len(tokens)
    while index < count:
        kind, _start, end, value = tokens[index]
        index += 1
        if kind == "**":
            items.append(_BOLD)
        elif kind == "code":
            items.append({"type": "code", "text": value})
        elif kind in ("[", "!["):
            brackets.append((len(items), _start, kind == "!["))
            items.append(value)
        elif kind == "]" and brackets:
            at, opened, image = brackets.pop()
            close = closing.get(end + 1) if text.startswith("(", end) else None
            low = end + 1
            # A link destination holds no whitespace; an image title may.
            if (close is None or within(codes, low, close)
                    or (not image and (opened < link_floor or within(spaces, low, close)))):
                items.append(value)
                continue
            if (not image and not within(parens, low, close)
                    and text[low:low + 8].lower().startswith(("http://", "https://"))):
                inner = _nodes(items[at + 1:])
                del items[at:]
                items.append({"type": "link", "inline": inner,
                              "href": _ESCAPE.sub(r"\1", text[low:close])})
                link_floor = opened
            else:  # images and unsafe or relative targets stay exactly as written
                del items[at:]
                items.append(text[opened:close + 1])
            while index < count and tokens[index][1] <= close:
                index += 1
        else:
            items.append(value)
    return _nodes(items)


# ---------------------------------------------------------------- highlight

def _plain(text):
    return [[["plain", line]] if line else [] for line in text.split("\n")]


def _split_lines(text, spans):
    """Turn ordered (kind, start, end) spans into per-line fragments; gaps are plain."""
    lines = [[]]

    def emit(kind, piece):
        for number, part in enumerate(piece.split("\n")):
            if number:
                lines.append([])
            if not part:
                continue
            line = lines[-1]
            if line and line[-1][0] == kind:
                line[-1][1].append(part)
            else:
                line.append([kind, [part]])

    done = 0
    for kind, start, end in spans:
        start = max(start, done)
        if end <= start:
            continue
        emit("plain", text[done:start])
        emit(kind, text[start:end])
        done = end
    emit("plain", text[done:])
    return [[[kind, "".join(parts)] for kind, parts in line] for line in lines]


_JSON_TOKEN = re.compile(
    r'(?P<string>"[^"\\]*(?:\\.[^"\\]*)*")'
    r"|(?P<number>-?[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?)"
    r"|(?P<literal>true|false|null)")
_COLON = re.compile(r"[ \t\r\n]*:")


def _reject(constant):
    raise ValueError(constant)  # NaN and Infinity are not JSON


def _json_spans(text):
    # Validate only; keeping numbers as str avoids the big-integer digit limit.
    json.loads(text, parse_int=str, parse_float=str, parse_constant=_reject)
    for match in _JSON_TOKEN.finditer(text):
        kind = match.lastgroup
        if kind == "string" and _COLON.match(text, match.end()):
            kind = "key"
        yield kind, match.start(), match.end()


# Python 3.12+ splits f-strings (3.14: t-strings) into parts; colour each as one string.
_STRING_OPEN = {getattr(tokenize, name) for name in ("FSTRING_START", "TSTRING_START")
                if hasattr(tokenize, name)}
_STRING_CLOSE = {getattr(tokenize, name) for name in ("FSTRING_END", "TSTRING_END")
                 if hasattr(tokenize, name)}


_LONE_CR = re.compile(r"\r(?!\n)")


def _python_spans(text):
    # A lone CR ends a line for Python but not for 3.11's tokenize; offsets are unchanged.
    text = _LONE_CR.sub("\n", text)
    ast.parse(text)  # tokenize alone accepts many syntax errors
    starts = [0]
    for line in text.split("\n"):
        starts.append(starts[-1] + len(line) + 1)
    spans, nesting, opened = [], 0, 0
    for token in tokenize.generate_tokens(io.StringIO(text).readline):
        kind = token.type
        start = starts[token.start[0] - 1] + token.start[1]
        end = starts[token.end[0] - 1] + token.end[1]
        if kind in _STRING_OPEN:
            if not nesting:
                opened = start
            nesting += 1
        elif kind in _STRING_CLOSE:
            nesting -= 1
            if not nesting:
                spans.append(("string", opened, end))
        elif nesting:
            continue
        elif kind == tokenize.STRING:
            spans.append(("string", start, end))
        elif kind == tokenize.COMMENT:
            spans.append(("comment", start, end))
        elif kind == tokenize.NUMBER:
            spans.append(("number", start, end))
        elif kind == tokenize.NAME and token.string in keyword.kwlist:
            spans.append(("keyword", start, end))
    return spans


def _diff_kind(line):
    if line.startswith("@@"):
        return "hunk"
    if line.startswith(("diff ", "index ", "--- ", "+++ ")):
        return "meta"
    if line.startswith("+"):
        return "add"
    if line.startswith("-"):
        return "del"
    return "plain"


def highlight(text, format):
    """Per-line [category, fragment] pairs; any error or oversize input is all plain."""
    try:
        if _byte_length(text) <= MAX_HIGHLIGHT_BYTES:
            if format == "diff":
                return [[[_diff_kind(line), line]] if line else []
                        for line in text.split("\n")]
            if format == "json":
                return _split_lines(text, _json_spans(text))
            if format == "python":
                return _split_lines(text, _python_spans(text))
    except Exception:
        pass
    return _plain(text)
