"""Markdown for inline review comments and the review summary."""

from collections import Counter

from .models import Finding

SEVERITY_ICON = {"critical": "🔴", "high": "🟠", "medium": "🟡", "low": "🔵"}
CATEGORY_LABEL = {
    "bug": "Bug",
    "security": "Security",
    "performance": "Performance",
    "code_quality": "Code quality",
}


def _label(f: Finding) -> str:
    return f"{SEVERITY_ICON[f.severity.value]} **{f.severity.value.capitalize()} · {CATEGORY_LABEL[f.category.value]}**"


def format_inline_comment(f: Finding) -> str:
    body = f"{_label(f)}: {f.title}\n\n{f.explanation}"
    if f.evidence.strip():
        prefix = "Checked" if f.confidence.value == "confirmed" else "Not fully verified"
        body += f"\n\n<sub>🔎 {prefix}: {f.evidence.strip()}</sub>"
    if f.suggested_code.strip():
        # A GitHub suggestion block replaces exactly the commented lines.
        body += f"\n\n```suggestion\n{f.suggested_code.rstrip(chr(10))}\n```"
    return body


def format_summary(
    summaries: list[str],
    inline: list[Finding],
    unplaced: list[Finding],
    skipped: list[tuple[str, str]],
    failed_batches: int,
    notes: list[str] | None = None,
) -> str:
    all_findings = inline + unplaced
    lines = ["## 🤖 AI code review", ""]

    if all_findings:
        sev = Counter(f.severity.value for f in all_findings)
        cat = Counter(f.category.value for f in all_findings)
        sev_text = ", ".join(f"{SEVERITY_ICON[s]} {sev[s]} {s}" for s in SEVERITY_ICON if sev[s])
        cat_text = ", ".join(f"{cat[c]} {CATEGORY_LABEL[c].lower()}" for c in CATEGORY_LABEL if cat[c])
        lines.append(f"**{len(all_findings)} issue(s):** {sev_text} ({cat_text}).")
    else:
        lines.append("**No issues found** in the reviewed changes.")
    lines.append("")

    for s in summaries:
        if s.strip():
            lines.append(s.strip())
            lines.append("")

    if unplaced:
        lines.append("### Other findings")
        lines.append("These could not be attached to a line in the diff:")
        lines.append("")
        for f in unplaced:
            lines.append(f"- {_label(f)} `{f.path}:{f.line}`: {f.title} {f.explanation}")
        lines.append("")

    if skipped:
        lines.append("<details><summary>Files not reviewed</summary>")
        lines.append("")
        for path, reason in skipped:
            lines.append(f"- `{path}`: {reason}")
        lines.append("")
        lines.append("</details>")
        lines.append("")

    if failed_batches:
        lines.append(f"⚠️ {failed_batches} batch(es) of files could not be reviewed this time.")
        lines.append("")
    for note in notes or []:
        lines.append(f"ℹ️ {note}")
        lines.append("")

    lines.append(
        "<sub>Automated review by Claude. Each finding says what was checked; "
        "review it before acting.</sub>"
    )
    return "\n".join(lines)
