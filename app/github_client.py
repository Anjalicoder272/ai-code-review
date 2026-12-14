"""Minimal GitHub REST client: PR data, changed files, reviews and commit statuses.

Authenticates as a GitHub App installation (recommended) or with a token.
"""

import time

import httpx
import jwt

STATUS_CONTEXT = "ai-code-review"


class GitHubError(Exception):
    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


class TransientGitHubError(GitHubError):
    """Rate limits, 5xx and network errors: worth retrying later."""


class TokenProvider:
    """Hands out an access token: a static one, or a cached GitHub App installation token."""

    def __init__(
        self,
        api_url: str,
        token: str = "",
        app_id: str = "",
        private_key: str = "",
        installation_id: int | None = None,
        repo: str | None = None,
        http: httpx.Client | None = None,
    ):
        self.api_url = api_url.rstrip("/")
        self.static_token = token
        self.app_id = app_id
        self.private_key = private_key
        self.installation_id = installation_id
        self.repo = repo
        self.http = http or httpx.Client(timeout=30)
        self._token: str | None = None
        self._expires_at = 0.0

    def _app_jwt(self) -> str:
        now = int(time.time())
        payload = {"iat": now - 60, "exp": now + 9 * 60, "iss": self.app_id}
        return jwt.encode(payload, self.private_key, algorithm="RS256")

    def _app_request(self, method: str, path: str) -> dict:
        resp = self.http.request(
            method,
            f"{self.api_url}{path}",
            headers={
                "Authorization": f"Bearer {self._app_jwt()}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        _raise_for_status(resp)
        return resp.json()

    def get_token(self) -> str:
        if not self.app_id:
            if not self.static_token:
                raise GitHubError("No GitHub credentials configured (set GITHUB_TOKEN or a GitHub App)")
            return self.static_token
        if self._token and time.time() < self._expires_at - 60:
            return self._token
        if self.installation_id is None:
            if not self.repo:
                raise GitHubError("GitHub App auth needs an installation id or a repository")
            self.installation_id = self._app_request("GET", f"/repos/{self.repo}/installation")["id"]
        data = self._app_request("POST", f"/app/installations/{self.installation_id}/access_tokens")
        self._token = data["token"]
        # Installation tokens last one hour.
        self._expires_at = time.time() + 3600
        return self._token


def _raise_for_status(resp: httpx.Response) -> None:
    if resp.is_success:
        return
    message = f"GitHub API {resp.request.method} {resp.request.url.path} failed: {resp.status_code} {resp.text[:500]}"
    rate_limited = resp.status_code == 429 or (
        resp.status_code == 403 and resp.headers.get("x-ratelimit-remaining") == "0"
    )
    if rate_limited or resp.status_code >= 500:
        raise TransientGitHubError(message, resp.status_code)
    raise GitHubError(message, resp.status_code)


class GitHubClient:
    def __init__(self, tokens: TokenProvider, http: httpx.Client | None = None):
        self.tokens = tokens
        self.api_url = tokens.api_url
        self.http = http or httpx.Client(timeout=30)

    def _request(self, method: str, path: str, **kwargs) -> httpx.Response:
        headers = {
            "Authorization": f"Bearer {self.tokens.get_token()}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        try:
            resp = self.http.request(method, f"{self.api_url}{path}", headers=headers, **kwargs)
        except httpx.TransportError as exc:
            raise TransientGitHubError(f"GitHub request failed: {exc}") from exc
        _raise_for_status(resp)
        return resp

    def get_pull_request(self, repo: str, number: int) -> dict:
        return self._request("GET", f"/repos/{repo}/pulls/{number}").json()

    def list_pull_request_files(self, repo: str, number: int) -> list[dict]:
        files: list[dict] = []
        page = 1
        while True:
            batch = self._request(
                "GET",
                f"/repos/{repo}/pulls/{number}/files",
                params={"per_page": 100, "page": page},
            ).json()
            files.extend(batch)
            # GitHub returns at most 3000 files for a pull request.
            if len(batch) < 100 or len(files) >= 3000:
                return files
            page += 1

    def create_review(self, repo: str, number: int, commit_sha: str, body: str, comments: list[dict]) -> dict:
        payload = {"commit_id": commit_sha, "body": body, "event": "COMMENT", "comments": comments}
        return self._request("POST", f"/repos/{repo}/pulls/{number}/reviews", json=payload).json()

    def set_commit_status(self, repo: str, sha: str, state: str, description: str, target_url: str = "") -> None:
        payload = {"state": state, "context": STATUS_CONTEXT, "description": description[:140]}
        if target_url:
            payload["target_url"] = target_url
        self._request("POST", f"/repos/{repo}/statuses/{sha}", json=payload)


def build_github_client(settings, installation_id: int | None = None, repo: str | None = None) -> GitHubClient:
    if settings.uses_github_app:
        tokens = TokenProvider(
            settings.github_api_url,
            app_id=settings.github_app_id,
            private_key=settings.app_private_key(),
            installation_id=installation_id,
            repo=repo,
        )
    else:
        tokens = TokenProvider(settings.github_api_url, token=settings.github_token)
    return GitHubClient(tokens)
