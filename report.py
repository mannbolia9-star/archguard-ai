"""Output formats: text, json, github (workflow annotations), markdown (PR comment)."""
import json
from dataclasses import asdict


def counts(result):
    errors = sum(f.severity == "error" for f in result.findings)
    return errors, len(result.findings) - errors


def _esc(s: str) -> str:
    return s.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def render(result, fmt="text", color=False) -> str:
    errors, warns = counts(result)
    if fmt == "json":
        return json.dumps({"summary": {"errors": errors, "warnings": warns,
                                       "files_scanned": result.files_scanned,
                                       "files_checked": result.files_checked},
                           "findings": [asdict(f) for f in result.findings]}, indent=2)
    if fmt == "github":
        out = []
        for f in result.findings:
            level = "error" if f.severity == "error" else "warning"
            loc = f"file={f.file},line={f.line}," if f.file != "-" else ""
            out.append(f"::{level} {loc}title=ArchGuard {f.rule}::{_esc(f.message)}")
        return "\n".join(out + [f"ArchGuard: {errors} error(s), {warns} warning(s)"])
    if fmt == "markdown":
        if not result.findings:
            return "### ArchGuard\nNo architectural issues found."
        rows = ["### ArchGuard report", f"**{errors}** error(s), **{warns}** warning(s)", "",
                "| Sev | Rule | Location | Message |", "|---|---|---|---|"]
        for f in result.findings:
            ai = " 🤖" if f.ai_generated else ""
            rows.append(f"| {f.severity} | `{f.rule}` | `{f.file}:{f.line}`{ai} | {f.message.replace('|', '/')} |")
        return "\n".join(rows)
    paint = (lambda s, c: f"\033[{c}m{s}\033[0m") if color else (lambda s, c: s)
    lines = []
    for f in result.findings:
        tag = paint("error", "31") if f.severity == "error" else paint("warn ", "33")
        ai = paint(" [AI]", "35") if f.ai_generated else ""
        lines.append(f"{f.file}:{f.line}: {tag} [{f.rule}]{ai} {f.message}")
        if f.suggestion:
            lines.append(f"    -> {f.suggestion}")
    scope = (f"{result.files_checked} of {result.files_scanned} files checked"
             if result.files_checked != result.files_scanned else f"{result.files_scanned} files checked")
    lines.append(f"\nArchGuard: {errors} error(s), {warns} warning(s) - {scope}"
                 f", {len(result.ai_files)} AI-generated file(s) detected")
    return "\n".join(lines)
