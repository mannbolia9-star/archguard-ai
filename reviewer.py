"""AI-code reviewer sub-agent.

Layer 1 (always, offline): deterministic checks for patterns AI assistants commonly leave behind.
Layer 2 (opt-in, `--llm`): sends the diff + rule set to an LLM for architectural-drift review.
"""
import ast
import hashlib
import json
import os
import re
import sys
import urllib.request

from .gitutil import git
from .refactor import find_unused_imports
from .rules import Finding
from .util import any_match

TEST_GLOBS = ["**/tests/**", "tests/**", "**/test_*.py", "test_*.py", "**/*_test.py", "**/*.spec.*", "**/*.test.*"]
SECRET_NAME = re.compile(r"(api[_-]?key|secret|passwd|password|token|private[_-]?key)", re.I)
PLACEHOLDER = re.compile(r"#\s*(TODO|FIXME)[: ].*(implement|fill in|your code|add logic)", re.I)
DIST_ALIASES = {"yaml": "pyyaml", "PIL": "pillow", "cv2": "opencv_python", "sklearn": "scikit_learn",
                "bs4": "beautifulsoup4", "dateutil": "python_dateutil", "dotenv": "python_dotenv",
                "jwt": "pyjwt", "attr": "attrs", "google": "protobuf"}


def _norm(name):
    return re.split(r"[<>=!~\[;\s]", name.strip(), maxsplit=1)[0].lower().replace("-", "_").replace(".", "_")


def declared_dependencies(root):
    """Set of normalised distribution names, or None when no manifest exists."""
    found, any_manifest = set(), False
    for fn in os.listdir(root):
        if re.fullmatch(r"requirements.*\.txt", fn):
            any_manifest = True
            with open(os.path.join(root, fn), encoding="utf-8", errors="replace") as fh:
                lines = fh.read().splitlines()
            for line in lines:
                line = line.split("#")[0].strip()
                if line and not line.startswith(("-", "git+", "http")):
                    found.add(_norm(line))
    pp = os.path.join(root, "pyproject.toml")
    if os.path.isfile(pp):
        try:
            import tomllib
            with open(pp, "rb") as fh:
                data = tomllib.load(fh)
            any_manifest = True
            proj = data.get("project", {})
            deps = list(proj.get("dependencies", []))
            for extra in proj.get("optional-dependencies", {}).values():
                deps += extra
            deps += list(data.get("tool", {}).get("poetry", {}).get("dependencies", {}))
            found |= {_norm(d) for d in deps}
        except Exception:  # noqa: BLE001
            pass
    return found if any_manifest else None


class Context:
    def __init__(self, root, mods, cfg):
        self.mods, self.cfg = mods, cfg
        self.declared = declared_dependencies(root)
        self.stdlib = set(getattr(sys, "stdlib_module_names", ())) | {"__future__"}
        self.internal_tops = set()
        for p in mods:
            if p.endswith(".py"):
                for r in cfg.source_roots:
                    pre = "" if r.strip("/") in ("", ".") else r.strip("/") + "/"
                    if p.startswith(pre):
                        self.internal_tops.add(p[len(pre):].split("/")[0].removesuffix(".py"))
        self._trees = {}
        self.duplicates = self._find_duplicates()

    def tree(self, path):
        if path not in self._trees:
            try:
                self._trees[path] = ast.parse(self.mods[path].source)
            except SyntaxError:
                self._trees[path] = None
        return self._trees[path]

    def _find_duplicates(self):
        groups = {}
        for p, m in self.mods.items():
            tree = self.tree(p) if m.lang == "python" else None
            if not tree:
                continue
            for fn in ast.walk(tree):
                if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                body = fn.body[1:] if (fn.body and isinstance(fn.body[0], ast.Expr)
                                       and isinstance(getattr(fn.body[0], "value", None), ast.Constant)
                                       and isinstance(fn.body[0].value.value, str)) else fn.body
                if not body or fn.end_lineno - fn.lineno + 1 < 5:
                    continue
                key = hashlib.sha1((ast.dump(ast.Module(body, [])) + ast.dump(fn.args)).encode()).hexdigest()
                groups.setdefault(key, []).append((p, fn.lineno, fn.name))
        out = {}
        for members in groups.values():
            if len(members) > 1:
                for p, line, name in members:
                    others = [f"{op}:{ol}" for op, ol, _ in members if (op, ol) != (p, line)]
                    out.setdefault(p, []).append((line, f"{name}() is a structural duplicate of {', '.join(others[:3])}"))
        return out


def _py_checks(m, ctx):
    tree = ctx.tree(m.path)
    if tree is None:
        return
    is_test = any_match(m.path, TEST_GLOBS)
    for node in ast.walk(tree):
        if isinstance(node, ast.ExceptHandler):
            if node.type is None:
                yield node.lineno, "bare-except", "bare `except:` hides every error, including KeyboardInterrupt", \
                    "Catch the specific exception(s) you expect."
            if len(node.body) == 1 and isinstance(node.body[0], ast.Pass) and not is_test:
                yield node.lineno, "swallowed-exception", "exception is caught and silently ignored", \
                    "Log it, re-raise, or handle it explicitly."
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for d in node.args.defaults + [d for d in node.args.kw_defaults if d]:
                if isinstance(d, (ast.List, ast.Dict, ast.Set)) or (
                        isinstance(d, ast.Call) and isinstance(d.func, ast.Name) and d.func.id in ("list", "dict", "set")):
                    yield d.lineno, "mutable-default", f"{node.name}() uses a mutable default argument", \
                        "Default to None and create the object inside the function."
            body = node.body[1:] if (node.body and isinstance(node.body[0], ast.Expr)
                                     and isinstance(getattr(node.body[0], "value", None), ast.Constant)) else node.body
            top_level = node in tree.body
            if top_level and len(body) == 1 and (
                    isinstance(body[0], ast.Pass)
                    or (isinstance(body[0], ast.Raise) and "NotImplementedError" in ast.dump(body[0]))):
                yield node.lineno, "stub-function", f"{node.name}() is an unimplemented stub", \
                    "Implement it or remove it before merging."
        elif isinstance(node, ast.Call):
            f = node.func
            if (isinstance(f, ast.Name) and f.id == "breakpoint") or (
                    isinstance(f, ast.Attribute) and f.attr == "set_trace"):
                yield node.lineno, "debug-leftover", "debugger call left in code", "Remove before merging."
        elif isinstance(node, ast.Assign) and not is_test:
            names = [t.id if isinstance(t, ast.Name) else getattr(t, "attr", "") for t in node.targets]
            v = node.value
            if (any(SECRET_NAME.search(n) for n in names) and isinstance(v, ast.Constant) and isinstance(v.value, str)
                    and len(v.value) >= 8 and " " not in v.value
                    and not v.value.lower().startswith(("<", "$", "{", "your", "xxx", "changeme"))):
                yield node.lineno, "hardcoded-secret", "possible hard-coded credential", \
                    "Load secrets from the environment or a secret manager."
    for i, line in enumerate(m.source.splitlines(), 1):
        if PLACEHOLDER.search(line):
            yield i, "todo-placeholder", "placeholder TODO left by an assistant", "Finish the implementation."
    if not m.path.endswith("__init__.py"):
        for node, unused in find_unused_imports(m.source):
            names = ", ".join(a.asname or a.name for a in unused)
            yield node.lineno, "unused-import", f"unused import: {names}", "Run `archguard refactor --apply` to remove."
    if ctx.declared is not None:
        yield from _undeclared(tree, ctx)
    for line, msg in ctx.duplicates.get(m.path, []):
        yield line, "duplicate-function", msg, "Extract the shared logic into one function."


def _undeclared(tree, ctx):
    for node in tree.body:
        if isinstance(node, ast.Import):
            tops = [(a.name.split(".")[0], node.lineno) for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            tops = [(node.module.split(".")[0], node.lineno)]
        else:
            continue
        for top, line in tops:
            if top in ctx.stdlib or top in ctx.internal_tops:
                continue
            if _norm(top) in ctx.declared or DIST_ALIASES.get(top) in ctx.declared:
                continue
            yield line, "undeclared-dependency", \
                f"imports '{top}' which is not declared in requirements/pyproject", \
                "Verify the package really exists (AI tools sometimes invent names) and add it to the manifest."


def _js_checks(m, ctx):
    if m.path.endswith((".ts", ".tsx")):
        n = len(re.findall(r":\s*any\b|\bas any\b|@ts-ignore", m.source))
        if n >= 5:
            yield 1, "excessive-any", f"{n} uses of `any` / @ts-ignore bypass the type system", \
                "Introduce proper types at module boundaries."


def review(mods, cfg, focus):
    """Offline heuristic review. Returns Findings with rule ids `review/<check>`."""
    ctx = Context(cfg.root, mods, cfg)
    disabled = set(cfg.review.get("disable") or [])
    severity = cfg.review.get("severity", "warn")
    out = []
    for path, m in sorted(mods.items()):
        if focus is not None and path not in focus:
            continue
        checks = _py_checks(m, ctx) if m.lang == "python" else _js_checks(m, ctx)
        for line, cid, msg, hint in checks:
            if cid not in disabled:
                out.append(Finding(f"review/{cid}", severity, path, line, msg, False, hint))
    return out


# ---------------------------------------------------------------- optional LLM layer

SYSTEM = ("You are a strict software-architecture reviewer for AI-assisted codebases. Given a git diff and the "
          "project's architecture rules, report ONLY issues a linter cannot see: architectural drift, leaky "
          "abstractions, duplicated responsibilities, inconsistent patterns, unnecessary complexity, missing "
          "error handling. Reply with a JSON array only, each item: "
          '{"file": str, "line": int, "severity": "warn"|"error", "message": str, "suggestion": str}. '
          "Return [] if the diff is fine. Be concise; at most 10 items.")


def llm_review(root, cfg, base, rules_text, timeout=90):
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        return [Finding("review/llm", "warn", "-", 0, "LLM review skipped: ANTHROPIC_API_KEY is not set")]
    rc, diff = git(root, "diff", "--unified=3", f"{base}...HEAD" if base else "HEAD")
    if rc != 0 or not diff.strip():
        return []
    body = {"model": os.environ.get("ARCHGUARD_MODEL", "claude-sonnet-5-5"), "max_tokens": 2000,
            "system": SYSTEM,
            "messages": [{"role": "user", "content": f"Architecture rules:\n{rules_text}\n\nDiff:\n{diff[:60000]}"}]}
    req = urllib.request.Request("https://api.anthropic.com/v1/messages", data=json.dumps(body).encode(),
                                 headers={"content-type": "application/json", "x-api-key": key,
                                          "anthropic-version": "2023-06-01"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            text = json.load(resp)["content"][0]["text"]
        items = json.loads(text[text.index("["): text.rindex("]") + 1])
        return [Finding("review/llm", i.get("severity", "warn") if i.get("severity") in ("warn", "error") else "warn",
                        str(i.get("file", "-")), int(i.get("line") or 1), str(i.get("message", "")),
                        False, str(i.get("suggestion", ""))) for i in items]
    except Exception as exc:  # noqa: BLE001 - never fail CI because the reviewer is unreachable
        return [Finding("review/llm", "warn", "-", 0, f"LLM review unavailable: {exc}")]
