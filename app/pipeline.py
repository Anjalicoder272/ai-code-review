"""The review job: fetch the PR diff, review it with Claude, post inline comments."""

import fnmatch
import logging
from contextlib import ExitStack

from .diff_parser import build_file_diff
from .formatter import format_inline_comment, format_summary
from .github_client import GitHubError
from .models import Confidence, FileDiff, Finding, PullRequestContext, Severity
from .repo import CheckoutError
from .repo_tools import RepoTools
from .reviewer import ReviewError

log = logging.getLogger(__name__)


def is_ignored(path: str, patterns: list[str]) -> bool:
    name = path.rsplit("/", 1)[-1]
    return any(fnmatch.fnmatch(path, p) or fnmatch.fnmatch(name, p) for p in patterns)


def select_files(raw_files: list[dict], settings) -> tuple[list[FileDiff], list[tuple[str, str]]]:
    """Split GitHub's changed-file list into reviewable diffs and skipped files (with reasons)."""
    reviewable: list[FileDiff] = []
    skipped: list[tuple[str, str]] = []
    for f in raw_files:
        path, status, patch = f["filename"], f.get("status", "modified"), f.get("patch")
        if status == "removed":
            continue
        if is_ignored(path, settings.ignored_paths):
            skipped.append((path, "ignored (generated, lock or binary file)"))
        elif not patch:
            skipped.append((path, "no text diff (binary, renamed only, or too large for GitHub)"))
        elif len(patch) > settings.max_patch_chars:
            skipped.append((path, f"diff too large ({len(patch):,} characters)"))
        else:
            diff = build_file_diff(path, status, patch)
            if diff.added_lines:
                reviewable.append(diff)
    return reviewable, skipped


def make_batches(files: list[FileDiff], max_files: int, max_chars: int) -> list[list[FileDiff]]:
    batches: list[list[FileDiff]] = []
    current: list[FileDiff] = []
    size = 0
    for f in files:
        if current and (len(current) >= max_files or size + len(f.annotated) > max_chars):
            batches.append(current)
            current, size = [], 0
        current.append(f)
        size += len(f.annotated)
    if current:
        batches.append(current)
    return batches


def place_findings(
    findings: list[Finding], files: dict[str, FileDiff], min_severity: str, max_inline: int
) -> tuple[list[Finding], list[Finding]]:
    """Validate line numbers against the diff. Returns (inline, unplaced)."""
    threshold = Severity(min_severity).rank
    seen: set[tuple[str, int, str]] = set()
    inline: list[Finding] = []
    unplaced: list[Finding] = []

    for f in sorted(findings, key=lambda x: (x.severity.rank, x.path, x.line)):
        if f.severity.rank > threshold:
            continue
        key = (f.path, f.line, f.title.strip().lower())
        if key in seen:
            continue
        seen.add(key)

        diff = files.get(f.path)
        if diff is None or f.line not in diff.commentable_lines:
            unplaced.append(f)
            continue
        if f.end_line != f.line:
            span = range(f.line, f.end_line + 1)
            if f.end_line < f.line or not all(n in diff.commentable_lines for n in span):
                # Fall back to a one-line comment. The suggestion was written for the
                # whole range, so applying it to one line would be wrong: drop it.
                f = f.model_copy(update={"end_line": f.line, "suggested_code": ""})
        inline.append(f)

    if len(inline) > max_inline:
        unplaced = inline[max_inline:] + unplaced
        inline = inline[:max_inline]
    return inline, unplaced


def to_review_comment(f: Finding) -> dict:
    comment = {"path": f.path, "line": f.end_line, "side": "RIGHT", "body": format_inline_comment(f)}
    if f.end_line > f.line:
        comment.update(start_line=f.line, start_side="RIGHT")
    return comment


def _safe_status(github, repo: str, sha: str, state: str, description: str, url: str = "") -> None:
    try:
        github.set_commit_status(repo, sha, state, description, url)
    except GitHubError as exc:  # needs the "Commit statuses" permission; never fatal
        log.warning("Could not set commit status: %s", exc)


def run_review(review_id: str, *, store, github, reviewer, settings, checkout=None) -> dict:
    """Review one pull request commit.

    `checkout(repo, pr_number, sha)` is a context manager yielding a directory with the
    repository at that commit; without it Claude reviews the diff alone.
    """
    job = store.get(review_id)
    if job is None:
        raise ValueError(f"Unknown review {review_id}")
    repo, number, sha = job["repo"], job["pr_number"], job["head_sha"]
    store.update(review_id, status="running", error="")

    def superseded() -> bool:
        latest = store.get_latest_sha(repo, number)
        return bool(latest and latest != sha)

    if superseded():
        store.update(review_id, status="superseded")
        return store.get(review_id)

    _safe_status(github, repo, sha, "pending", "AI review in progress")

    pr_data = github.get_pull_request(repo, number)
    if pr_data["head"]["sha"] != sha:
        store.update(review_id, status="superseded")
        return store.get(review_id)
    pr = PullRequestContext(
        repo=repo,
        number=number,
        title=pr_data.get("title", ""),
        body=pr_data.get("body") or "",
        head_sha=sha,
        base_ref=pr_data.get("base", {}).get("ref", ""),
        head_ref=pr_data.get("head", {}).get("ref", ""),
    )

    files, skipped = select_files(github.list_pull_request_files(repo, number), settings)
    files_by_path = {f.path: f for f in files}
    batches = make_batches(files, settings.max_files_per_batch, settings.max_batch_chars)
    notes: list[str] = []

    summaries: list[str] = []
    findings: list[Finding] = []
    failed_batches = 0
    with ExitStack() as stack:
        tools = None
        if batches and checkout is not None:
            try:
                tools = RepoTools(stack.enter_context(checkout(repo, number, sha)))
            except CheckoutError as exc:
                log.warning("Checkout failed for %s#%s, reviewing the diff only: %s", repo, number, exc)
                notes.append("The repository could not be checked out, so only the diff was reviewed.")

        for batch in batches:
            try:
                result = reviewer.review_batch(pr, batch, tools)
            except ReviewError as exc:
                log.warning("Review batch failed for %s#%s: %s", repo, number, exc)
                failed_batches += 1
                skipped += [(f.path, "review failed") for f in batch]
                continue
            summaries.append(result.summary)
            findings.extend(result.findings)

    if batches and failed_batches == len(batches):
        raise ReviewError("Every review batch failed")

    if settings.require_confirmed:
        unverified = [f for f in findings if f.confidence != Confidence.confirmed]
        findings = [f for f in findings if f.confidence == Confidence.confirmed]
        if unverified:
            notes.append(f"{len(unverified)} possible issue(s) could not be verified against the code and were not posted.")

    inline, unplaced = place_findings(findings, files_by_path, settings.min_severity, settings.max_inline_comments)

    # A newer push may have arrived while Claude was reviewing: don't post stale comments.
    if superseded():
        store.update(review_id, status="superseded")
        return store.get(review_id)

    body = format_summary(summaries, inline, unplaced, skipped, failed_batches, notes)
    comments = [to_review_comment(f) for f in inline]
    try:
        review = github.create_review(repo, number, sha, body, comments)
    except GitHubError as exc:
        if exc.status_code != 422 or not comments:
            raise
        # GitHub rejected a comment position: post everything in the summary instead.
        log.warning("Inline comments rejected, posting summary only: %s", exc)
        body = format_summary(summaries, [], inline + unplaced, skipped, failed_batches, notes)
        review = github.create_review(repo, number, sha, body, [])
        unplaced, inline = inline + unplaced, []

    all_found = inline + unplaced
    critical = sum(f.severity == Severity.critical for f in all_found)
    state = "failure" if critical and settings.fail_status_on_critical else "success"
    description = f"{len(all_found)} issue(s), {critical} critical" if all_found else "No issues found"
    review_url = review.get("html_url", "")
    _safe_status(github, repo, sha, state, description, review_url)

    store.update(
        review_id,
        status="completed",
        findings_count=len(all_found),
        inline_comments=len(inline),
        critical_count=critical,
        review_url=review_url,
    )
    return store.get(review_id)
