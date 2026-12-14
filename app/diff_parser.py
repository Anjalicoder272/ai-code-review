"""Turn GitHub's per-file unified diff patches into line-numbered text for the model.

GitHub only accepts inline review comments on lines that appear in the diff. For
comments on the new version of a file (side=RIGHT) that means added lines and
unchanged context lines. We number those lines so the model can cite them, and
keep the set of valid line numbers to validate what the model returns.
"""

import re

from .models import FileDiff

HUNK_HEADER = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(.*)$")


def parse_patch(patch: str) -> tuple[str, set[int], set[int]]:
    """Return (annotated_text, commentable_lines, added_lines) for one file patch."""
    annotated: list[str] = []
    commentable: set[int] = set()
    added: set[int] = set()
    new_line = 0
    in_hunk = False

    for raw in patch.splitlines():
        header = HUNK_HEADER.match(raw)
        if header:
            new_line = int(header.group(3))
            in_hunk = True
            annotated.append(raw)
            continue
        if not in_hunk or raw.startswith("\\"):
            # "\ No newline at end of file" and anything before the first hunk.
            continue

        marker, text = (raw[:1], raw[1:]) if raw else (" ", "")
        if marker == "+":
            annotated.append(f"{new_line:>6} + {text}")
            commentable.add(new_line)
            added.add(new_line)
            new_line += 1
        elif marker == "-":
            annotated.append(f"{'':>6} - {text}")
        else:
            annotated.append(f"{new_line:>6}   {text}")
            commentable.add(new_line)
            new_line += 1

    return "\n".join(annotated), commentable, added


def build_file_diff(path: str, status: str, patch: str) -> FileDiff:
    annotated, commentable, added = parse_patch(patch)
    return FileDiff(
        path=path,
        status=status,
        patch=patch,
        annotated=annotated,
        commentable_lines=commentable,
        added_lines=added,
    )
