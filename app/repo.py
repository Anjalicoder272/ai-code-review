"""Check out the pull request's head commit so the reviewer can read the whole repository.

Security: the checkout is only *read*. Nothing from the repository is executed (no
hooks, no install scripts, no tests), because PR code is untrusted.
"""

import base64
import os
import shutil
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path


class CheckoutError(Exception):
    pass


def _git(args: list[str], cwd: Path, env: dict, timeout: int) -> str:
    try:
        out = subprocess.run(
            ["git", *args],
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=True,
        )
    except subprocess.TimeoutExpired as exc:
        raise CheckoutError(f"git {args[0]} timed out after {timeout}s") from exc
    except subprocess.CalledProcessError as exc:
        raise CheckoutError(f"git {args[0]} failed: {exc.stderr.strip()[:500]}") from exc
    return out.stdout.strip()


def _git_env(token: str, home: Path) -> dict:
    """Environment for git: no prompts, no system/user config, token from a private config file.

    The token goes in an Authorization header written to `home/.gitconfig` (mode 600, deleted
    with the checkout), so it never appears in a URL, in the repository's .git/config, or in the
    process list. This works on every git version (GIT_CONFIG_COUNT needs git 2.31+).
    """
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home),
        "GIT_TERMINAL_PROMPT": "0",  # never hang waiting for a password
        "GIT_LFS_SKIP_SMUDGE": "1",  # don't download large LFS files
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    config = home / ".gitconfig"
    config.touch(mode=0o600)
    if token:
        basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        config.write_text(f"[http]\n\textraHeader = Authorization: Basic {basic}\n")
    return env


@contextmanager
def checkout_pull_request(git_url: str, repo: str, pr_number: int, head_sha: str, token: str, timeout: int = 180):
    """Yield a directory containing the repository at head_sha; delete it afterwards.

    Fetches refs/pull/<n>/head with depth 1, which also works for PRs from forks.
    """
    workdir = Path(tempfile.mkdtemp(prefix="review-"))
    home = Path(tempfile.mkdtemp(prefix="git-home-"))
    try:
        env = _git_env(token, home)
        _git(["init", "-q"], workdir, env, timeout)
        _git(["config", "core.hooksPath", "/dev/null"], workdir, env, timeout)
        remote = f"{git_url.rstrip('/')}/{repo}.git"
        _git(["fetch", "-q", "--depth", "1", "--no-tags", remote, f"refs/pull/{pr_number}/head"], workdir, env, timeout)
        _git(["checkout", "-q", "FETCH_HEAD"], workdir, env, timeout)
        actual = _git(["rev-parse", "HEAD"], workdir, env, timeout)
        if actual != head_sha:
            raise CheckoutError(f"PR head is {actual[:12]}, expected {head_sha[:12]} (a newer push?)")
        yield workdir
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
        shutil.rmtree(home, ignore_errors=True)
