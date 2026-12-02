"""Small shared helpers: glob matching that understands `**`."""
import re
from functools import lru_cache


@lru_cache(maxsize=None)
def _compile(pattern: str):
    i, out = 0, ""
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out += "(?:.*/)?"
            i += 3
        elif pattern.startswith("**", i):
            out += ".*"
            i += 2
        elif pattern[i] == "*":
            out += "[^/]*"
            i += 1
        elif pattern[i] == "?":
            out += "[^/]"
            i += 1
        else:
            out += re.escape(pattern[i])
            i += 1
    return re.compile("^" + out + "$")


def glob_match(path: str, pattern: str) -> bool:
    if pattern.endswith("/"):
        pattern += "**"
    return bool(_compile(pattern).match(path))


def any_match(path: str, patterns) -> bool:
    return any(glob_match(path, p) for p in patterns)


def as_list(value):
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [str(v) for v in value]
    return [str(value)]
