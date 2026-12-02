"""Continuous-refactoring engine: safe, deterministic micro-refactors + a manual backlog.

Built-in strategies (registered in STRATEGIES):
  unused-imports  - removes unused top-level imports from Python files (conservative).
Everything that cannot be fixed safely (complexity, boundary violations, ...) is reported
as a manual follow-up and included in the PR description.
"""
import ast
import re
from dataclasses import dataclass

from .util import glob_match


@dataclass
class Change:
    file: str
    strategy: str
    description: str
    new_source: str


@dataclass
class Suggestion:
    file: str
    line: int
    rule: str
    message: str


# ---------------------------------------------------------------- unused imports

def _annotation_words(tree):
    words = set()

    def harvest(node):
        if node is None:
            return
        for n in ast.walk(node):
            if isinstance(n, ast.Constant) and isinstance(n.value, str):
                words.update(re.findall(r"[A-Za-z_]\w*", n.value))

    for n in ast.walk(tree):
        if isinstance(n, ast.arg):
            harvest(n.annotation)
        elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
            harvest(n.returns)
        elif isinstance(n, ast.AnnAssign):
            harvest(n.annotation)
        elif isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "__all__" for t in n.targets):
            harvest(n.value)
    return words


def find_unused_imports(source: str):
    """[(import_node, [unused alias objects])] for top-level imports only."""
    tree = ast.parse(source)
    used = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    used |= _annotation_words(tree)
    for comment in re.findall(r"#\s*type:.*", source):  # legacy type comments
        used.update(re.findall(r"[A-Za-z_]\w*", comment))
    found = []
    for node in tree.body:
        if not isinstance(node, (ast.Import, ast.ImportFrom)):
            continue
        if isinstance(node, ast.ImportFrom) and node.module == "__future__":
            continue
        if any(a.name == "*" for a in node.names):
            continue
        unused = [a for a in node.names if (a.asname or a.name.split(".")[0]) not in used]
        if unused:
            found.append((node, unused))
    return found


def fix_unused_imports(source: str, filename: str = "<string>"):
    """Returns (new_source, [removed names]). Returns the input untouched if unsure."""
    try:
        found = find_unused_imports(source)
    except SyntaxError:
        return source, []
    lines = source.splitlines(keepends=True)
    edits, removed = [], []
    for node, unused in found:
        first, last = node.lineno - 1, node.end_lineno - 1
        segment = "".join(lines[first:last + 1])
        before = lines[first].encode()[:node.col_offset].decode()
        after = lines[last].encode()[node.end_col_offset:].decode()
        if "#" in segment or before.strip() or after.strip():
            continue  # keep annotated (noqa, type:) or multi-statement lines
        keep = [a for a in node.names if a not in unused]
        indent = " " * node.col_offset
        if not keep:
            text = ""
        else:
            parts = [a.name + (f" as {a.asname}" if a.asname else "") for a in keep]
            head = ("import " if isinstance(node, ast.Import)
                    else f"from {'.' * node.level}{node.module or ''} import ")
            one = f"{indent}{head}{', '.join(parts)}\n"
            if len(one) <= 89 or isinstance(node, ast.Import):
                text = one
            else:
                body = "".join(f"{indent}    {p},\n" for p in parts)
                text = f"{indent}{head}(\n{body}{indent})\n"
        edits.append((first, last, text))
        removed.extend(a.asname or a.name for a in unused)
    if not edits:
        return source, []
    for first, last, text in sorted(edits, reverse=True):
        lines[first:last + 1] = [text] if text else []
    new = "".join(lines)
    try:
        compile(new, filename, "exec")
    except SyntaxError:
        return source, []
    return new, removed


def _strategy_unused_imports(mod):
    if mod.lang != "python" or mod.path.endswith("__init__.py"):
        return None  # __init__ imports are usually deliberate re-exports
    new, removed = fix_unused_imports(mod.source, mod.path)
    if not removed:
        return None
    return Change(mod.path, "unused-imports", f"remove unused import(s): {', '.join(removed)}", new)


STRATEGIES = {"unused-imports": _strategy_unused_imports}


# ---------------------------------------------------------------- planning

def in_target(path: str, target: str) -> bool:
    t = target.strip("/")
    return t in ("", ".") or path == t or path.startswith(t + "/") or glob_match(path, target)


def plan(mods, findings, target, strategies):
    changes = []
    for path in sorted(mods):
        if not in_target(path, target):
            continue
        for name in strategies:
            fn = STRATEGIES.get(name)
            if fn and (c := fn(mods[path])):
                changes.append(c)
    manual = [Suggestion(f.file, f.line, f.rule, f.message)
              for f in findings if in_target(f.file, target) and not f.rule.startswith("review/")]
    return changes, manual


def pr_body(changes, manual) -> str:
    out = ["## ArchGuard automated micro-refactor", "",
           "Behaviour-preserving changes generated by `archguard refactor`:", ""]
    out += [f"- `{c.file}`: {c.description}" for c in changes]
    if manual:
        out += ["", "### Needs a human (not auto-fixable)", ""]
        out += [f"- `{s.file}:{s.line}` **{s.rule}**: {s.message}" for s in manual[:25]]
        if len(manual) > 25:
            out.append(f"- ... and {len(manual) - 25} more")
    out += ["", "_Verified with the configured `verify-command` before this PR was opened._"]
    return "\n".join(out)
