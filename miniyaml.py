"""Tiny YAML-subset parser used when PyYAML is not installed.

Supports: nested mappings, block lists, lists of mappings, inline [a, b] lists,
quoted/unquoted scalars, comments. That is everything .archguard.yml needs.
"""
import re

_KEY_RE = re.compile(r'^([^\s"\'\[\]{}#:][^"\'#:]*?):(?:\s+(.*))?$')


def _strip_comment(s: str) -> str:
    out, quote = [], None
    for i, ch in enumerate(s):
        if quote:
            if ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
        elif ch == "#" and (i == 0 or s[i - 1].isspace()):
            break
        out.append(ch)
    return "".join(out)


def _split_csv(s: str):
    parts, cur, quote = [], [], None
    for ch in s:
        if quote:
            cur.append(ch)
            if ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
            cur.append(ch)
        elif ch == ",":
            parts.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    parts.append("".join(cur))
    return parts


def _scalar(s: str):
    s = s.strip()
    if s in ("", "~") or s.lower() == "null":
        return None
    if len(s) >= 2 and s[0] in "\"'" and s[-1] == s[0]:
        return s[1:-1]
    if s[0] == "[" and s[-1] == "]":
        inner = s[1:-1].strip()
        return [] if not inner else [_scalar(p) for p in _split_csv(inner)]
    if s.lower() in ("true", "yes"):
        return True
    if s.lower() in ("false", "no"):
        return False
    for cast in (int, float):
        try:
            return cast(s)
        except ValueError:
            pass
    return s


def _is_item(text: str) -> bool:
    return text == "-" or text.startswith("- ")


def _block(lines, i, indent):
    return _list(lines, i, indent) if _is_item(lines[i][1]) else _map(lines, i, indent)


def _list(lines, i, indent):
    out = []
    while i < len(lines) and lines[i][0] == indent and _is_item(lines[i][1]):
        body = lines[i][1][1:]
        item = body.strip()
        if not item:
            if i + 1 < len(lines) and lines[i + 1][0] > indent:
                val, i = _block(lines, i + 1, lines[i + 1][0])
            else:
                val, i = None, i + 1
            out.append(val)
        elif _KEY_RE.match(item):
            offset = 1 + (len(body) - len(body.lstrip()))
            lines[i] = [indent + offset, item]
            val, i = _map(lines, i, indent + offset)
            out.append(val)
        else:
            out.append(_scalar(item))
            i += 1
    return out, i


def _map(lines, i, indent):
    out = {}
    while i < len(lines) and lines[i][0] == indent and not _is_item(lines[i][1]):
        m = _KEY_RE.match(lines[i][1])
        if not m:
            raise ValueError(f"cannot parse line: {lines[i][1]!r}")
        key, rest = m.group(1).strip(), m.group(2)
        i += 1
        if rest is None or not rest.strip():
            if i < len(lines) and lines[i][0] > indent:
                out[key], i = _block(lines, i, lines[i][0])
            elif i < len(lines) and lines[i][0] == indent and _is_item(lines[i][1]):
                out[key], i = _list(lines, i, indent)
            else:
                out[key] = None
        else:
            out[key] = _scalar(rest)
    return out, i


def loads(text: str):
    lines = []
    for raw in text.splitlines():
        s = _strip_comment(raw.expandtabs(2)).rstrip()
        if s.strip():
            lines.append([len(s) - len(s.lstrip()), s.strip()])
    if not lines:
        return {}
    value, _ = _block(lines, 0, lines[0][0])
    return value
