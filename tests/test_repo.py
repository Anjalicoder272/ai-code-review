import os
import subprocess

import pytest

from app.repo import CheckoutError, checkout_pull_request
from app.repo_tools import RepoTools, ToolInputError


def git(cwd, *args):
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=cwd, check=True, capture_output=True, text=True,
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "work"
    (root / "app").mkdir(parents=True)
    (root / "app" / "users.py").write_text("".join(f"line {i}\n" for i in range(1, 601)))
    (root / "app" / "db.py").write_text("def get_user(uid):\n    return None\n")
    (root / "logo.bin").write_bytes(b"\x00\x01binary")
    secret = tmp_path / "secret.txt"
    secret.write_text("TOP SECRET")
    os.symlink(secret, root / "leak.txt")
    git(root, "init", "-q")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "init")
    return root


def test_read_file_ranges_and_limits(repo):
    tools = RepoTools(repo)
    out = tools.run("read_file", {"path": "app/users.py", "start_line": 10, "end_line": 12})
    assert out.splitlines() == ["app/users.py (lines 10-12 of 600)", "    10  line 10", "    11  line 11", "    12  line 12"]
    whole = tools.run("read_file", {"path": "app/users.py"})
    assert "(lines 1-400 of 600)" in whole


@pytest.mark.parametrize("path", ["../secret.txt", "/etc/passwd", "leak.txt", ".git/config"])
def test_cannot_escape_the_repository(repo, path):
    with pytest.raises(ToolInputError):
        RepoTools(repo).run("read_file", {"path": path})


def test_bad_input_and_binary_files_are_errors(repo):
    tools = RepoTools(repo)
    with pytest.raises(ToolInputError):
        tools.run("read_file", {"start_line": 1})  # missing path
    with pytest.raises(ToolInputError):
        tools.run("read_file", {"path": "logo.bin"})
    with pytest.raises(ToolInputError):
        tools.run("delete_everything", {})


def test_search_and_list(repo):
    tools = RepoTools(repo)
    assert tools.run("search_code", {"query": "def get_user"}) == "app/db.py:1:def get_user(uid):"
    assert "No matches" in tools.run("search_code", {"query": "nowhere_to_be_found"})
    assert tools.run("search_code", {"query": "line 59[0-9]$", "regex": True, "path_glob": "app/"}).count("\n") == 9
    assert tools.run("list_dir", {"path": ""}).splitlines() == ["app/", "leak.txt", "logo.bin"]


def test_checkout_fetches_pull_request_head(repo, tmp_path):
    # A bare "remote" laid out like github.com/<owner>/<name>.git, with a PR ref.
    remote = tmp_path / "remote" / "acme" / "shop.git"
    remote.parent.mkdir(parents=True)
    git(tmp_path, "clone", "-q", "--bare", str(repo), str(remote))
    sha = git(repo, "rev-parse", "HEAD")
    git(remote, "update-ref", "refs/pull/7/head", sha)
    git_url = f"file://{tmp_path / 'remote'}"

    with checkout_pull_request(git_url, "acme/shop", 7, sha, token="") as workdir:
        assert (workdir / "app" / "db.py").read_text().startswith("def get_user")
        checked_out = workdir
    assert not checked_out.exists()  # cleaned up

    with pytest.raises(CheckoutError, match="expected"):
        with checkout_pull_request(git_url, "acme/shop", 7, "0" * 40, token=""):
            pass
    with pytest.raises(CheckoutError):
        with checkout_pull_request(git_url, "acme/missing", 7, sha, token=""):
            pass
