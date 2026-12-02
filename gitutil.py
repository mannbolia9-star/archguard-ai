"""Thin git helpers."""
import subprocess


def git(root, *args):
    try:
        p = subprocess.run(["git", *args], cwd=str(root), capture_output=True, text=True)
    except FileNotFoundError:
        return 127, ""
    return p.returncode, p.stdout


def is_repo(root) -> bool:
    return git(root, "rev-parse", "--is-inside-work-tree")[0] == 0


def is_clean(root) -> bool:
    rc, out = git(root, "status", "--porcelain", "--untracked-files=no")
    return rc == 0 and not out.strip()


def current_branch(root) -> str:
    return git(root, "rev-parse", "--abbrev-ref", "HEAD")[1].strip()


def changed_files(root, base):
    """Files changed vs merge-base with `base`, plus uncommitted/untracked files. None if git fails."""
    rc, out = git(root, "diff", "--name-only", "--diff-filter=ACMR", f"{base}...HEAD")
    if rc != 0:
        return None
    files = set(out.split())
    files |= set(git(root, "diff", "--name-only", "--diff-filter=ACMR", "HEAD")[1].split())
    files |= set(git(root, "ls-files", "--others", "--exclude-standard")[1].split())
    return files
