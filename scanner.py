"""Source discovery and static analysis (imports, functions, cyclomatic complexity)."""
import ast
import os
import posixpath
import re
from dataclasses import dataclass, field

from .util import any_match

SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", "dist", "build", ".tox",
             ".mypy_cache", ".pytest_cache", ".idea", ".vscode", "site-packages", ".eggs"}
EXT_LANG = {".py": "python", ".js": "js", ".jsx": "js", ".mjs": "js", ".cjs": "js",
            ".ts": "js", ".tsx": "js"}
JS_EXTS = [".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"]


@dataclass
class ImportRef:
    raw: str
    line: int
    target: str | None  # repo-relative path if internal


@dataclass
class FuncInfo:
    name: str
    line: int
    end_line: int
    complexity: int
    length: int


@dataclass
class Module:
    path: str
    lang: str
    source: str
    loc: int
    imports: list = field(default_factory=list)
    funcs: list = field(default_factory=list)
    error: str = ""


def discover(root, exclude):
    found = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.endswith(".egg-info")]
        for fn in filenames:
            if os.path.splitext(fn)[1] not in EXT_LANG:
                continue
            rel = os.path.relpath(os.path.join(dirpath, fn), root).replace(os.sep, "/")
            if not any_match(rel, exclude):
                found.append(rel)
    return sorted(found)


# ---------------------------------------------------------------- Python

def _prefixes(roots):
    return ["" if r.strip("/") in ("", ".") else r.strip("/") + "/" for r in roots]


def _cands(base):
    return [base + ".py", base + "/__init__.py"]


def _resolve_py(index, path, module, level, names, roots):
    if level:
        pkg = posixpath.dirname(path)
        for _ in range(level - 1):
            pkg = posixpath.dirname(pkg)
        prefixes = [pkg + "/" if pkg else ""]
    else:
        prefixes = _prefixes(roots)
    mod_path = module.replace(".", "/") if module else ""
    for pre in prefixes:
        base = (pre + mod_path) if mod_path else pre.rstrip("/")
        subs = []
        for n in names:
            for c in _cands(f"{base}/{n}" if base else n):
                if c in index:
                    subs.append(c)
                    break
        if subs:
            return list(dict.fromkeys(subs))
        if base:
            for c in _cands(base):
                if c in index:
                    return [c]
    return []


def complexity(node) -> int:
    n = 1
    stack = list(ast.iter_child_nodes(node))
    match_case = getattr(ast, "match_case", ())
    while stack:
        c = stack.pop()
        if isinstance(c, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue  # nested functions are measured separately
        if isinstance(c, (ast.If, ast.For, ast.AsyncFor, ast.While, ast.ExceptHandler, ast.IfExp)):
            n += 1
        elif isinstance(c, ast.BoolOp):
            n += len(c.values) - 1
        elif isinstance(c, ast.comprehension):
            n += 1 + len(c.ifs)
        elif match_case and isinstance(c, match_case):
            n += 1
        stack.extend(ast.iter_child_nodes(c))
    return n


def _collect_funcs(node, prefix, out):
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
            q = prefix + child.name
            out.append(FuncInfo(q, child.lineno, child.end_lineno, complexity(child),
                                child.end_lineno - child.lineno + 1))
            _collect_funcs(child, q + ".", out)
        elif isinstance(child, ast.ClassDef):
            _collect_funcs(child, prefix + child.name + ".", out)
        else:
            _collect_funcs(child, prefix, out)


def _scan_py(m, index, roots):
    try:
        tree = ast.parse(m.source)
    except SyntaxError as exc:
        m.error = f"syntax error: {exc.msg} (line {exc.lineno})"
        return
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                targets = _resolve_py(index, m.path, a.name, 0, [], roots)
                _add(m, a.name, node.lineno, targets)
        elif isinstance(node, ast.ImportFrom):
            raw = "." * node.level + (node.module or "")
            names = [a.name for a in node.names if a.name != "*"]
            targets = _resolve_py(index, m.path, node.module or "", node.level, names, roots)
            _add(m, raw, node.lineno, targets)
    _collect_funcs(tree, "", m.funcs)


def _add(m, raw, line, targets):
    if targets:
        m.imports.extend(ImportRef(raw, line, t) for t in targets)
    else:
        m.imports.append(ImportRef(raw, line, None))


# ---------------------------------------------------------------- JS / TS

_JS_IMPORT = re.compile(
    r"""(?:import\s+(?:[^'"]*?\s+from\s+)?|export\s+[^'"]*?\s+from\s+|require\(\s*|import\(\s*)['"]([^'"]+)['"]""")


def _resolve_js(index, path, spec):
    if spec.startswith(("@/", "~/")):
        base = "src/" + spec[2:]
    elif spec.startswith("."):
        base = posixpath.normpath(posixpath.join(posixpath.dirname(path), spec))
    else:
        return None
    if base in index:
        return base
    for ext in JS_EXTS:
        if base + ext in index:
            return base + ext
    for ext in JS_EXTS:
        if f"{base}/index{ext}" in index:
            return f"{base}/index{ext}"
    return None


def _scan_js(m, index):
    for match in _JS_IMPORT.finditer(m.source):
        spec = match.group(1)
        line = m.source.count("\n", 0, match.start()) + 1
        m.imports.append(ImportRef(spec, line, _resolve_js(index, m.path, spec)))


def scan_file(root, rel, index, roots) -> Module:
    with open(os.path.join(root, rel), encoding="utf-8", errors="replace") as fh:
        src = fh.read()
    loc = sum(1 for line in src.splitlines() if line.strip())
    m = Module(rel, EXT_LANG[os.path.splitext(rel)[1]], src, loc)
    if m.lang == "python":
        _scan_py(m, index, roots)
    else:
        _scan_js(m, index)
    return m


def build_graph(mods):
    return {p: {i.target for i in m.imports if i.target and i.target != p} for p, m in mods.items()}


def strongly_connected(graph):
    """Iterative Tarjan. Returns list of components (lists of nodes)."""
    index, low, on, stack, out, counter = {}, {}, set(), [], [], 0
    for root in graph:
        if root in index:
            continue
        index[root] = low[root] = counter
        counter += 1
        stack.append(root)
        on.add(root)
        work = [(root, iter(sorted(graph[root])))]
        while work:
            v, it = work[-1]
            advanced = False
            for w in it:
                if w not in graph:
                    continue
                if w not in index:
                    index[w] = low[w] = counter
                    counter += 1
                    stack.append(w)
                    on.add(w)
                    work.append((w, iter(sorted(graph[w]))))
                    advanced = True
                    break
                if w in on:
                    low[v] = min(low[v], index[w])
            if advanced:
                continue
            work.pop()
            if work:
                parent = work[-1][0]
                low[parent] = min(low[parent], low[v])
            if low[v] == index[v]:
                comp = []
                while True:
                    w = stack.pop()
                    on.discard(w)
                    comp.append(w)
                    if w == v:
                        break
                out.append(comp)
    return out
