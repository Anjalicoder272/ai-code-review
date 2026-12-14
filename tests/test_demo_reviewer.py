import subprocess

from app.demo_reviewer import DemoReviewer
from app.diff_parser import build_file_diff
from app.models import PullRequestContext
from app.repo_tools import RepoTools

PR = PullRequestContext(repo="a/b", number=1, title="t", body="", head_sha="s")

PATCH = """@@ -0,0 +1,12 @@
+API_KEY = "sk_live_1234567890"
+def add(item, bucket=[]):
+    bucket.append(item)
+    return bucket
+def profile(uid):
+    rows = db.execute(f"SELECT * FROM users WHERE id = {uid}")
+    user = get_user(uid)
+    return user.name
+def safe(uid):
+    user = get_user(uid)
+    if user is None:
+        return ""
"""


def make_repo(tmp_path, returns_none=True):
    (tmp_path / "db.py").write_text(
        "def get_user(uid):\n    row = find(uid)\n    if not row:\n        return None\n    return row\n"
        if returns_none else "def get_user(uid):\n    return User(uid)\n"
    )
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    return RepoTools(tmp_path)


def by_title(out):
    return {f.title: f for f in out.findings}


def test_rules_and_verified_none_check(tmp_path):
    out = DemoReviewer().review_batch(PR, [build_file_diff("app/views.py", "added", PATCH)], make_repo(tmp_path))
    found = by_title(out)
    assert found["SQL built from string formatting"].line == 6
    assert found["Hard-coded secret"].line == 1
    assert found["Mutable default argument"].line == 2
    none = found["`user` may be None here"]
    assert none.line == 8 and none.confidence.value == "confirmed"
    assert none.evidence == "db.py:4: get_user() returns None on this path."
    assert sum(f.title.startswith("`user`") for f in out.findings) == 1  # guarded use not flagged
    assert "Demo mode" in out.summary


def test_none_check_dropped_when_function_never_returns_none(tmp_path):
    out = DemoReviewer().review_batch(PR, [build_file_diff("v.py", "added", PATCH)], make_repo(tmp_path, False))
    assert "`user` may be None here" not in by_title(out)


def test_without_checkout_none_check_is_unverified():
    out = DemoReviewer().review_batch(PR, [build_file_diff("v.py", "added", PATCH)], None)
    assert by_title(out)["`user` may be None here"].confidence.value == "likely"
