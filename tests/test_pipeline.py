from contextlib import contextmanager

import pytest

from app.github_client import GitHubError
from app.models import Finding, ReviewOutput
from app.pipeline import make_batches, run_review, select_files
from app.repo import CheckoutError
from app.repo_tools import RepoTools
from app.reviewer import ReviewError

PATCH = "@@ -1,3 +1,5 @@\n import db\n-q = 1\n+q = f\"SELECT * FROM users WHERE id={uid}\"\n+rows = db.run(q)\n print(rows)\n done()"


def finding(path="app/db.py", line=2, end_line=None, severity="critical", category="security", **kw):
    return Finding(
        path=path,
        line=line,
        end_line=end_line if end_line is not None else line,
        severity=severity,
        category=category,
        title=kw.get("title", f"Issue at {line}"),
        explanation=kw.get("explanation", "Explain."),
        suggested_code=kw.get("suggested_code", ""),
        confidence=kw.get("confidence", "confirmed"),
        evidence=kw.get("evidence", "app/db.py:2: uid goes into the query unescaped."),
    )


class FakeGitHub:
    def __init__(self, head_sha="sha1", files=None, reject_inline=False):
        self.head_sha = head_sha
        self.files = files if files is not None else [{"filename": "app/db.py", "status": "modified", "patch": PATCH}]
        self.reject_inline = reject_inline
        self.reviews: list[dict] = []
        self.statuses: list[tuple[str, str]] = []

    def get_pull_request(self, repo, number):
        return {"title": "Add lookup", "body": "", "head": {"sha": self.head_sha, "ref": "feat"}, "base": {"ref": "main"}}

    def list_pull_request_files(self, repo, number):
        return self.files

    def create_review(self, repo, number, sha, body, comments):
        if self.reject_inline and comments:
            raise GitHubError("Unprocessable", 422)
        self.reviews.append({"sha": sha, "body": body, "comments": comments})
        return {"html_url": "https://github.com/acme/shop/pull/7#review-1"}

    def set_commit_status(self, repo, sha, state, description, url=""):
        self.statuses.append((state, description))


class FakeReviewer:
    def __init__(self, output=None, error=None):
        self.output = output or ReviewOutput(summary="Adds a user lookup.", findings=[])
        self.error = error
        self.calls = 0
        self.tools = []

    def review_batch(self, pr, files, tools=None):
        self.calls += 1
        self.tools.append(tools)
        if self.error:
            raise self.error
        return self.output


@pytest.fixture
def job(store):
    review_id, _ = store.create_review("acme/shop", 7, "sha1", 42, trigger="test")
    return review_id


def run(job, store, settings, github, reviewer, checkout=None):
    return run_review(job, store=store, github=github, reviewer=reviewer, settings=settings, checkout=checkout)


def test_posts_inline_comments_and_summary(job, store, settings):
    github = FakeGitHub()
    reviewer = FakeReviewer(
        ReviewOutput(
            summary="Adds a user lookup.",
            findings=[
                finding(line=2, end_line=3, suggested_code='rows = db.run("SELECT * FROM users WHERE id=%s", (uid,))'),
                finding(line=99, severity="low", category="code_quality", title="Not in diff"),
            ],
        )
    )
    result = run(job, store, settings, github, reviewer)

    assert result["status"] == "completed"
    assert result["findings_count"] == 2 and result["inline_comments"] == 1
    review = github.reviews[0]
    comment = review["comments"][0]
    assert comment == {
        "path": "app/db.py",
        "line": 3,
        "start_line": 2,
        "side": "RIGHT",
        "start_side": "RIGHT",
        "body": comment["body"],
    }
    assert "```suggestion" in comment["body"] and "Critical · Security" in comment["body"]
    # The finding on a line outside the diff goes into the summary instead.
    assert "Other findings" in review["body"] and "app/db.py:99" in review["body"]
    assert github.statuses[0][0] == "pending"
    assert github.statuses[-1] == ("failure", "2 issue(s), 1 critical")


def test_no_findings_sets_success(job, store, settings):
    github = FakeGitHub()
    result = run(job, store, settings, github, FakeReviewer())
    assert result["status"] == "completed" and result["findings_count"] == 0
    assert "No issues found" in github.reviews[0]["body"]
    assert github.statuses[-1] == ("success", "No issues found")


def test_skips_review_when_a_newer_commit_exists(job, store, settings):
    store.set_latest_sha("acme/shop", 7, "sha2")
    github, reviewer = FakeGitHub(), FakeReviewer()
    assert run(job, store, settings, github, reviewer)["status"] == "superseded"
    assert reviewer.calls == 0 and github.reviews == []


def test_skips_when_pr_head_moved(job, store, settings):
    github = FakeGitHub(head_sha="sha2")
    assert run(job, store, settings, github, FakeReviewer())["status"] == "superseded"
    assert github.reviews == []


def test_falls_back_to_summary_when_github_rejects_positions(job, store, settings):
    github = FakeGitHub(reject_inline=True)
    reviewer = FakeReviewer(ReviewOutput(summary="s", findings=[finding(line=2)]))
    result = run(job, store, settings, github, reviewer)
    assert result["inline_comments"] == 0 and result["findings_count"] == 1
    assert github.reviews[0]["comments"] == []
    assert "app/db.py:2" in github.reviews[0]["body"]


def test_range_over_unchanged_gap_becomes_single_line_without_suggestion(job, store, settings):
    github = FakeGitHub()
    reviewer = FakeReviewer(ReviewOutput(summary="s", findings=[finding(line=3, end_line=9, suggested_code="x")]))
    run(job, store, settings, github, reviewer)
    comment = github.reviews[0]["comments"][0]
    assert comment["line"] == 3 and "start_line" not in comment
    assert "```suggestion" not in comment["body"]


def test_min_severity_and_inline_cap(job, store, settings):
    settings.min_severity = "medium"
    settings.max_inline_comments = 1
    github = FakeGitHub()
    findings = [finding(line=2, severity="medium", title="a"), finding(line=3, severity="high", title="b"),
                finding(line=4, severity="low", title="c")]
    result = run(job, store, settings, github, FakeReviewer(ReviewOutput(summary="s", findings=findings)))
    # low is dropped; high is inline (sorted first); medium overflows into the summary.
    assert result["findings_count"] == 2 and result["inline_comments"] == 1
    assert github.reviews[0]["comments"][0]["line"] == 3


def test_all_batches_failing_raises(job, store, settings):
    with pytest.raises(ReviewError):
        run(job, store, settings, FakeGitHub(), FakeReviewer(error=ReviewError("refused")))


def test_select_files_skips_lockfiles_binaries_and_removed(settings):
    raw = [
        {"filename": "src/a.py", "status": "modified", "patch": "@@ -1 +1 @@\n-a\n+b"},
        {"filename": "web/package-lock.json", "status": "modified", "patch": "@@ -1 +1 @@\n-a\n+b"},
        {"filename": "logo.png", "status": "added"},
        {"filename": "old.py", "status": "removed", "patch": "@@ -1 +0,0 @@\n-a"},
        {"filename": "only_deletes.py", "status": "modified", "patch": "@@ -1,2 +1 @@\n a\n-b"},
    ]
    files, skipped = select_files(raw, settings)
    assert [f.path for f in files] == ["src/a.py"]
    assert [p for p, _ in skipped] == ["web/package-lock.json", "logo.png"]


def test_make_batches_respects_limits():
    from app.diff_parser import build_file_diff

    files = [build_file_diff(f"f{i}.py", "modified", "@@ -0,0 +1 @@\n+" + "x" * 50) for i in range(5)]
    batches = make_batches(files, max_files=2, max_chars=10_000)
    assert [len(b) for b in batches] == [2, 2, 1]
    assert len(make_batches(files, max_files=10, max_chars=100)) == 5


def test_checkout_gives_reviewer_repo_tools_and_cleans_up(job, store, settings, tmp_path):
    events = []

    @contextmanager
    def checkout(repo, number, sha):
        events.append(("open", repo, number, sha))
        yield tmp_path
        events.append(("close",))

    reviewer = FakeReviewer()
    run(job, store, settings, FakeGitHub(), reviewer, checkout=checkout)
    assert events == [("open", "acme/shop", 7, "sha1"), ("close",)]
    assert isinstance(reviewer.tools[0], RepoTools) and reviewer.tools[0].root == tmp_path.resolve()


def test_checkout_failure_falls_back_to_diff_only_with_note(job, store, settings):
    @contextmanager
    def checkout(repo, number, sha):
        raise CheckoutError("auth failed")
        yield

    github, reviewer = FakeGitHub(), FakeReviewer()
    result = run(job, store, settings, github, reviewer, checkout=checkout)
    assert result["status"] == "completed"
    assert reviewer.tools == [None]
    assert "only the diff was reviewed" in github.reviews[0]["body"]


def test_unverified_findings_are_not_posted_by_default(job, store, settings):
    findings = [finding(line=2, title="real"), finding(line=3, title="guess", confidence="likely")]
    github = FakeGitHub()
    result = run(job, store, settings, github, FakeReviewer(ReviewOutput(summary="s", findings=findings)))
    assert result["findings_count"] == 1
    assert [c["line"] for c in github.reviews[0]["comments"]] == [2]
    assert "Checked: app/db.py:2" in github.reviews[0]["comments"][0]["body"]
    assert "1 possible issue(s) could not be verified" in github.reviews[0]["body"]

    settings.require_confirmed = False
    store.r.flushall()
    review_id, _ = store.create_review("acme/shop", 7, "sha1", 42, trigger="test")
    github = FakeGitHub()
    result = run(review_id, store, settings, github, FakeReviewer(ReviewOutput(summary="s", findings=findings)))
    assert result["findings_count"] == 2
    assert "Not fully verified" in github.reviews[0]["comments"][1]["body"]
