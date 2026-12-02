"""Architectural rules. Each checker yields (path, line, message, suggestion)."""
import hashlib
from collections import deque
from dataclasses import dataclass

from .scanner import build_graph, strongly_connected
from .util import any_match, glob_match


@dataclass
class Finding:
    rule: str
    severity: str
    file: str
    line: int
    message: str
    ai_generated: bool = False
    suggestion: str = ""

    def fingerprint(self) -> str:
        return hashlib.sha1(f"{self.rule}|{self.file}|{self.message}".encode()).hexdigest()[:12]


def _in_scope(path, rule):
    return any_match(path, rule.scope) and not any_match(path, rule.exclude)


def check_boundary(rule, scoped, mods):
    pats = rule.params["disallow-imports"]
    for m in scoped:
        for imp in m.imports:
            hit = next((p for p in pats
                        if (imp.target and glob_match(imp.target, p)) or glob_match(imp.raw, p)), None)
            if hit:
                where = f" ({imp.target})" if imp.target else ""
                yield (m.path, imp.line,
                       f"imports '{imp.raw}'{where}, disallowed by boundary pattern '{hit}'",
                       rule.message or "Depend on the module's public interface or add an adapter instead.")


def check_allowlist(rule, scoped, mods):
    allowed = rule.params["allow-only-imports"]
    for m in scoped:
        for imp in m.imports:
            t = imp.target
            if not t or t == m.path or any_match(t, rule.scope) or any_match(t, allowed):
                continue
            yield (m.path, imp.line, f"imports '{imp.raw}' ({t}) which is outside the allowed set",
                   rule.message or f"Allowed: {', '.join(allowed)} (plus this scope itself).")


def check_complexity(rule, scoped, mods):
    limit = rule.params["threshold"]
    for m in scoped:
        for fn in m.funcs:
            if fn.complexity > limit:
                yield (m.path, fn.line, f"{fn.name}() has cyclomatic complexity {fn.complexity} (max {limit})",
                       rule.message or "Use guard clauses and extract helpers for each branch of logic.")


def check_function_length(rule, scoped, mods):
    limit = rule.params["threshold"]
    for m in scoped:
        for fn in m.funcs:
            if fn.length > limit:
                yield (m.path, fn.line, f"{fn.name}() is {fn.length} lines long (max {limit})",
                       rule.message or "Split into smaller single-purpose functions.")


def check_file_length(rule, scoped, mods):
    limit = rule.params["threshold"]
    for m in scoped:
        if m.loc > limit:
            yield (m.path, 1, f"file has {m.loc} lines of code (max {limit})",
                   rule.message or "Split the module along responsibility lines.")


def check_fan_out(rule, scoped, mods):
    limit = rule.params["threshold"]
    for m in scoped:
        deps = {i.target for i in m.imports if i.target and i.target != m.path}
        if len(deps) > limit:
            yield (m.path, 1, f"depends on {len(deps)} internal modules (max {limit})",
                   rule.message or "Introduce a facade or split responsibilities.")


def check_cycles(rule, scoped, mods):
    graph = build_graph(mods)
    scc_of = {}
    for comp in strongly_connected(graph):
        if len(comp) > 1:
            for n in comp:
                scc_of[n] = set(comp)
    for m in scoped:
        comp = scc_of.get(m.path)
        if not comp:
            continue
        path = _cycle_path(graph, m.path, comp)
        line = next((i.line for i in m.imports if i.target == path[1]), 1)
        yield (m.path, line, "circular dependency: " + " -> ".join(path),
               rule.message or "Invert one dependency (interface/event) or extract the shared part.")


def _cycle_path(graph, start, comp):
    """Shortest import chain that leads from `start` back to itself inside its component."""
    queue, prev = deque([start]), {start: None}
    while queue:
        v = queue.popleft()
        for w in sorted(graph[v] & comp):
            if w == start:
                chain, cur = [], v
                while cur is not None:
                    chain.append(cur)
                    cur = prev[cur]
                return list(reversed(chain)) + [start]
            if w not in prev:
                prev[w] = v
                queue.append(w)
    return [start, start]


CHECKS = {
    "boundary": check_boundary, "allowlist": check_allowlist, "complexity": check_complexity,
    "function-length": check_function_length, "file-length": check_file_length,
    "fan-out": check_fan_out, "cycles": check_cycles,
}


def _severity(action, is_ai):
    if action in ("error", "warn"):
        return action
    sev, _, _ = action.partition("-on-")
    return sev if is_ai else None


def run_rules(cfg, mods, ai_files, focus):
    seen, findings = set(), []
    for rule in cfg.rules:
        if rule.action == "off":
            continue
        scoped = [m for m in mods.values() if _in_scope(m.path, rule)]
        for path, line, msg, hint in CHECKS[rule.type](rule, scoped, mods):
            if focus is not None and path not in focus:
                continue
            is_ai = path in ai_files
            sev = _severity(rule.action, is_ai)
            key = (rule.name, path, line, msg)
            if sev is None or key in seen:
                continue
            seen.add(key)
            findings.append(Finding(rule.name, sev, path, line, msg, is_ai, hint))
    return findings
