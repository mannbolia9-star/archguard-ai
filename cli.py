"""archguard command line interface."""
import argparse
import datetime
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from . import __version__, gitutil, refactor
from .config import ArchGuardError, load_config
from .engine import analyze, write_baseline
from .report import counts, render

TEMPLATES = Path(__file__).parent / "templates"


def build_parser():
    p = argparse.ArgumentParser(prog="archguard", description="Architecture guardrails for AI-assisted codebases")
    p.add_argument("--version", action="version", version=f"archguard {__version__}")
    p.add_argument("--root", default=".", help="repository root (default: .)")
    p.add_argument("--config", help="path to .archguard.yml")
    sub = p.add_subparsers(dest="cmd", required=True)

    i = sub.add_parser("init", help="create .archguard.yml (and optional CI files)")
    i.add_argument("--ci", choices=["github", "gitlab"])
    i.add_argument("--force", action="store_true")

    c = sub.add_parser("check", help="lint architecture rules and (optionally) review AI-written code")
    c.add_argument("--diff", metavar="BASE", help="only report on files changed vs BASE (e.g. main)")
    c.add_argument("--files", nargs="+", help="only report on these files (used by the IDE extension)")
    c.add_argument("--review", action="store_true", help="also run the AI-code reviewer sub-agent")
    c.add_argument("--llm", action="store_true", help="add LLM-based review (needs ANTHROPIC_API_KEY); implies --review")
    c.add_argument("--format", choices=["text", "json", "github", "markdown"], default="text")
    c.add_argument("--fail-on", choices=["error", "warn", "never"], default="error")
    c.add_argument("--no-baseline", action="store_true")

    b = sub.add_parser("baseline", help="record current findings so only NEW issues fail CI")
    b.add_argument("--review", action="store_true")

    r = sub.add_parser("refactor", help="plan / apply behaviour-preserving micro-refactors")
    r.add_argument("--target", default=".", help="directory or glob to refactor")
    r.add_argument("--apply", action="store_true", help="write changes to the working tree")
    r.add_argument("--auto-pr", action="store_true", help="branch, commit, push and open a PR (implies --apply)")
    r.add_argument("--no-push", action="store_true", help="with --auto-pr: stop after committing locally")
    r.add_argument("--strategy", action="append", help="limit to a strategy (repeatable)")
    r.add_argument("--max-files", type=int, help="cap files per PR (default from config, else 10)")
    r.add_argument("--base-branch", help="PR base branch (default from config, else current)")
    r.add_argument("--verify", help="command that must pass after changes (default: refactor.verify-command)")
    return p


# ------------------------------------------------------------------ commands

def cmd_init(a, root):
    dest = root / ".archguard.yml"
    if dest.exists() and not a.force:
        print(f"{dest.name} already exists (use --force to overwrite)")
    else:
        dest.write_text((TEMPLATES / "default.archguard.yml").read_text())
        print(f"created {dest.name}")
    if a.ci == "github":
        wf = root / ".github" / "workflows"
        wf.mkdir(parents=True, exist_ok=True)
        for name, out in (("github-check.yml", "archguard.yml"), ("github-refactor.yml", "archguard-refactor.yml")):
            (wf / out).write_text((TEMPLATES / name).read_text())
            print(f"created .github/workflows/{out}")
    elif a.ci == "gitlab":
        (root / ".gitlab-ci.archguard.yml").write_text((TEMPLATES / "gitlab-ci.yml").read_text())
        print("created .gitlab-ci.archguard.yml  (add `include: .gitlab-ci.archguard.yml` to .gitlab-ci.yml)")
    return 0


def cmd_check(a, root):
    cfg = load_config(root, a.config)
    res = analyze(root, cfg, base=a.diff, files=a.files, review=a.review or a.llm, llm=a.llm,
                  use_baseline=not a.no_baseline)
    print(render(res, a.format, color=sys.stdout.isatty() and not os.environ.get("NO_COLOR")))
    errors, warns = counts(res)
    if a.fail_on == "error" and errors or a.fail_on == "warn" and (errors or warns):
        return 1
    return 0


def cmd_baseline(a, root):
    cfg = load_config(root, a.config)
    res = analyze(root, cfg, review=a.review, use_baseline=False)
    n = write_baseline(root, res.findings)
    print(f"baseline written: {n} existing finding(s) will be ignored; new ones will fail CI")
    return 0


def _run(cmd, root):
    print(f"$ {cmd}")
    return subprocess.run(cmd, shell=True, cwd=str(root)).returncode == 0


def _revert(root, originals, branch=None, back_to=None):
    for rel, text in originals.items():  # restore from memory: works with or without git
        (root / rel).write_text(text, encoding="utf-8")
    if branch and back_to:
        gitutil.git(root, "checkout", back_to)
        gitutil.git(root, "branch", "-D", branch)


def cmd_refactor(a, root):
    cfg = load_config(root, a.config)
    rc = cfg.refactor
    res = analyze(root, cfg, use_baseline=False)
    target = a.target.replace("\\", "/").lstrip("./") if a.target != "." else "."
    strategies = a.strategy or rc.get("strategies") or ["unused-imports"]
    changes, manual = refactor.plan(res.mods, res.findings, target, strategies)
    cap = a.max_files or int(rc.get("max-files-per-pr", 10))

    print(f"ArchGuard refactor plan for '{target}': {len(changes)} automatic change(s), "
          f"{len(manual)} item(s) needing a human")
    for c in changes[:cap]:
        print(f"  [auto]   {c.file}: {c.description}")
    if len(changes) > cap:
        print(f"  ... {len(changes) - cap} more change(s) deferred to the next run (max-files-per-pr={cap})")
    for s in manual[:15]:
        print(f"  [manual] {s.file}:{s.line} {s.rule}: {s.message}")
    if not (a.apply or a.auto_pr):
        print("\nDry run. Re-run with --apply to write changes, or --auto-pr to open a pull request.")
        return 0
    if not changes:
        print("Nothing to do.")
        return 0
    changes = changes[:cap]
    files = [c.file for c in changes]
    originals = {c.file: res.mods[c.file].source for c in changes}

    branch = back_to = None
    if a.auto_pr:
        if not gitutil.is_repo(root) or not gitutil.is_clean(root):
            print("error: --auto-pr needs a git repo with a clean working tree", file=sys.stderr)
            return 2
        back_to = gitutil.current_branch(root)
        slug = re.sub(r"[^a-z0-9]+", "-", target.lower()).strip("-") or "repo"
        branch = f"archguard/refactor-{slug}-{datetime.date.today():%Y%m%d}"
        if gitutil.git(root, "checkout", "-b", branch)[0] != 0:
            print(f"error: cannot create branch {branch}", file=sys.stderr)
            return 2

    for c in changes:
        (root / c.file).write_text(c.new_source, encoding="utf-8")
    print(f"applied {len(changes)} change(s)")

    verify = a.verify or rc.get("verify-command")
    if verify and not _run(verify, root):
        print("verify-command failed; reverting all changes", file=sys.stderr)
        _revert(root, originals, branch, back_to)
        return 3
    if not a.auto_pr:
        return 0

    title = f"refactor(archguard): {len(changes)} micro-refactor(s) in {target}"
    body = refactor.pr_body(changes, manual)
    gitutil.git(root, "add", *files)
    if gitutil.git(root, "-c", "user.name=archguard[bot]", "-c", "user.email=archguard@users.noreply.local",
                   "commit", "-m", title, "-m", body)[0] != 0:
        print("error: commit failed", file=sys.stderr)
        return 2
    print(f"committed on branch {branch}")
    if a.no_push:
        return 0
    base = a.base_branch or rc.get("base-branch") or back_to
    push = ["push", "-u", "origin", branch]
    if os.environ.get("GITLAB_CI"):
        push += ["-o", "merge_request.create", "-o", f"merge_request.target={base}",
                 "-o", f"merge_request.title={title}"]
    if gitutil.git(root, *push)[0] != 0:
        print("error: push failed (check remote/permissions)", file=sys.stderr)
        return 2
    if shutil.which("gh"):
        cmd = ["gh", "pr", "create", "--title", title, "--body", body, "--base", base]
        labels = [x for l in (rc.get("labels") or []) for x in ("--label", str(l))]
        if subprocess.run(cmd + labels, cwd=str(root)).returncode != 0:
            subprocess.run(cmd, cwd=str(root))  # retry without labels (they may not exist)
    else:
        print(f"pushed {branch}; open a PR/MR manually (GitHub CLI `gh` not found)")
    return 0


def main(argv=None):
    a = build_parser().parse_args(argv)
    root = Path(a.root).resolve()
    try:
        return {"init": cmd_init, "check": cmd_check, "baseline": cmd_baseline,
                "refactor": cmd_refactor}[a.cmd](a, root)
    except ArchGuardError as exc:
        print(f"archguard: {exc}", file=sys.stderr)
        return 2
