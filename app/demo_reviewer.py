"""Demo reviewer: rule-based checks that need no AI model and cost nothing.

It has the same interface as ClaudeReviewer, so the whole pipeline (webhook, queue, checkout,
inline comments, commit status) runs for real. Only the analysis is simpler: a few patterns on
the added lines, plus one cross-file check that uses the repository tools to confirm that a
called function can return None before its result is used.

Set REVIEWER_MODE=demo to use it.
"""

import re

from .models import Category, Confidence, FileDiff, Finding, PullRequestContext, ReviewOutput, Severity
from .repo_tools import RepoTools, ToolInputError

_ADDED = re.compile(r"^\s*(\d+) \+ (.*)$")

SQL_FORMAT = re.compile(
    r"""(?ix)
    \bf(["']).*\b(?:select|insert|update|delete)\b.*\{.*\1          # f"SELECT ... {x}"
    | (["']).*\b(?:select|insert|update|delete)\b.*\2\s*(?:%|\+|\.format\()  # "..." % x / + x
    """
)
SECRET = re.compile(r"""(?i)\b(password|passwd|secret|api_key|apikey|token)\s*=\s*["'][^"']{6,}["']""")
EVAL = re.compile(r"\b(eval|exec)\s*\(")
BARE_EXCEPT = re.compile(r"^\s*except\s*:")
NONE_COMPARE = re.compile(r"[=!]=\s*None\b")
MUTABLE_DEFAULT = re.compile(r"\bdef\s+\w+\s*\([^)]*=\s*(\[\]|\{\})")
ASSIGN_CALL = re.compile(r"^\s*(\w+)\s*=\s*(?:await\s+)?([A-Za-z_]\w*)\(")


def added_lines(f: FileDiff) -> dict[int, str]:
    out = {}
    for row in f.annotated.splitlines():
        m = _ADDED.match(row)
        if m:
            out[int(m.group(1))] = m.group(2)
    return out


def _finding(f, line, severity, category, title, explanation, evidence, confidence=Confidence.confirmed, fix=""):
    return Finding(
        path=f.path, line=line, end_line=line, severity=severity, category=category,
        confidence=confidence, title=title, explanation=explanation, evidence=evidence, suggested_code=fix,
    )


class DemoReviewer:
    def review_batch(self, pr: PullRequestContext, files: list[FileDiff], tools: RepoTools | None = None) -> ReviewOutput:
        findings: list[Finding] = []
        for f in files:
            lines = added_lines(f)
            for n, text in lines.items():
                findings.extend(self._line_rules(f, n, text))
            findings.extend(self._none_checks(f, lines, tools))
        names = ", ".join(f.path for f in files[:5]) + ("…" if len(files) > 5 else "")
        summary = (
            f"Demo mode: rule-based checks on {len(files)} file(s) ({names}). "
            "No AI model was called, so only common patterns are caught."
        )
        return ReviewOutput(summary=summary, findings=findings)

    @staticmethod
    def _line_rules(f: FileDiff, n: int, text: str) -> list[Finding]:
        out = []
        where = f"{f.path}:{n}"
        if SQL_FORMAT.search(text):
            out.append(_finding(
                f, n, Severity.critical, Category.security, "SQL built from string formatting",
                "Values are put into the SQL text directly, so a crafted value can change the query (SQL injection). "
                "Pass them as query parameters instead.",
                f"{where}: the query string is formatted with a variable.",
            ))
        if SECRET.search(text):
            out.append(_finding(
                f, n, Severity.high, Category.security, "Hard-coded secret",
                "A credential is written in the source, so anyone with read access to the repository has it. "
                "Load it from an environment variable or a secret store and rotate this one.",
                f"{where}: a literal value is assigned to a secret-like name.",
            ))
        if EVAL.search(text):
            out.append(_finding(
                f, n, Severity.high, Category.security, "eval/exec on dynamic input",
                "eval and exec run any code they are given. If the input can come from a user, this is remote code execution.",
                f"{where}: calls eval/exec.",
            ))
        if BARE_EXCEPT.search(text):
            out.append(_finding(
                f, n, Severity.medium, Category.code_quality, "Bare except hides errors",
                "`except:` also catches KeyboardInterrupt and SystemExit and hides real bugs. Catch the specific exception.",
                f"{where}: bare except clause.",
                fix=text.replace("except:", "except Exception:"),
            ))
        if MUTABLE_DEFAULT.search(text):
            out.append(_finding(
                f, n, Severity.medium, Category.bug, "Mutable default argument",
                "The default list/dict is created once and shared by every call, so values leak between calls. "
                "Use None as the default and create the object inside the function.",
                f"{where}: default value is [] or {{}}.",
            ))
        if NONE_COMPARE.search(text):
            out.append(_finding(
                f, n, Severity.low, Category.code_quality, "Compare with None using `is`",
                "`== None` can be overridden by `__eq__`; `is None` is the reliable check.",
                f"{where}: uses == or != with None.",
                fix=text.replace("!= None", "is not None").replace("== None", "is None"),
            ))
        return out

    @staticmethod
    def _none_checks(f: FileDiff, lines: dict[int, str], tools: RepoTools | None) -> list[Finding]:
        """`user = get_user(..)` then `user.name` with no check: confirm get_user can return None."""
        out = []
        for n, text in lines.items():
            m = ASSIGN_CALL.match(text)
            if not m:
                continue
            var, func = m.groups()
            use = re.compile(rf"\b{re.escape(var)}\.\w+")
            guard = re.compile(rf"\bif\b.*\b{re.escape(var)}\b|\b{re.escape(var)}\s+is\s+(not\s+)?None")
            for k in sorted(x for x in lines if x > n):
                if guard.search(lines[k]):
                    break
                if use.search(lines[k]):
                    evidence = DemoReviewer._returns_none(func, tools)
                    if evidence is None and tools is not None:
                        break  # checked: the function never returns None
                    out.append(_finding(
                        f, k, Severity.high, Category.bug, f"`{var}` may be None here",
                        f"`{func}()` can return None, and `{var}` is used on line {k} without a check, "
                        "which raises AttributeError.",
                        evidence or f"Not checked: the definition of {func}() could not be read.",
                        confidence=Confidence.confirmed if evidence else Confidence.likely,
                    ))
                    break
        return out

    @staticmethod
    def _returns_none(func: str, tools: RepoTools | None) -> str | None:
        if tools is None:
            return None
        try:
            hits = tools.run("search_code", {"query": rf"def {func}\b", "regex": True})
        except (ToolInputError, OSError):
            return None
        for hit in hits.splitlines():
            parts = hit.split(":", 2)
            if len(parts) < 3 or not parts[1].isdigit():
                continue
            path, start = parts[0], int(parts[1])
            try:
                body = tools.run("read_file", {"path": path, "start_line": start, "end_line": start + 60})
            except (ToolInputError, OSError):
                continue
            for row in body.splitlines()[2:]:  # skip header and the def line
                num, _, code = row.strip().partition("  ")
                if re.match(r"\S", code) and not code.startswith(("#", "@")):
                    break  # next top-level statement: function ended
                if re.search(r"\breturn(\s+None)?\s*$", code.strip()) or re.search(r"\breturn None\b", code):
                    return f"{path}:{num}: {func}() returns None on this path."
        return None
