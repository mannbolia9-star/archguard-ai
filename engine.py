"""Orchestration: scan -> detect AI code -> run rules -> review -> baseline filter."""
import json
from dataclasses import dataclass, field
from pathlib import Path

from . import reviewer
from .aidetect import detect_ai_files
from .config import ArchGuardError
from .gitutil import changed_files
from .rules import run_rules
from .scanner import discover, scan_file

BASELINE_FILE = ".archguard-baseline.json"


@dataclass
class Result:
    findings: list
    files_scanned: int
    files_checked: int
    mods: dict = field(default_factory=dict)
    ai_files: set = field(default_factory=set)


def _rules_text(cfg):
    return "\n".join(f"- {r.name} ({r.type}): scope={r.scope} {r.params} action={r.action}" for r in cfg.rules)


def analyze(root, cfg, base=None, files=None, review=False, llm=False, use_baseline=True) -> Result:
    root = Path(root)
    paths = discover(root, cfg.exclude)
    index = set(paths)
    mods = {p: scan_file(root, p, index, cfg.source_roots) for p in paths}

    focus = None
    if files:
        focus = {f.replace("\\", "/").lstrip("./") for f in files} & set(mods)
    elif base:
        changed = changed_files(root, base)
        if changed is None:
            raise ArchGuardError(f"Cannot diff against '{base}'. Is this a git repo and does the ref exist? "
                                 "(In CI use fetch-depth: 0.)")
        focus = changed & set(mods)

    ai_files = detect_ai_files(root, mods, cfg, base)
    findings = run_rules(cfg, mods, ai_files, focus)
    if review:
        findings += reviewer.review(mods, cfg, focus)
        if llm:
            findings += reviewer.llm_review(root, cfg, base, _rules_text(cfg))
    for f in findings:
        f.ai_generated = f.file in ai_files

    if use_baseline and (root / BASELINE_FILE).is_file():
        known = set(json.loads((root / BASELINE_FILE).read_text()).get("fingerprints", []))
        findings = [f for f in findings if f.fingerprint() not in known]

    findings.sort(key=lambda f: (f.file, f.line, f.rule))
    return Result(findings, len(mods), len(focus) if focus is not None else len(mods), mods, ai_files)


def write_baseline(root, findings) -> int:
    data = {"version": 1, "fingerprints": sorted({f.fingerprint() for f in findings})}
    (Path(root) / BASELINE_FILE).write_text(json.dumps(data, indent=2) + "\n")
    return len(data["fingerprints"])
