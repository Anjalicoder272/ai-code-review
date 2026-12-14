"""FastAPI app: GitHub webhook receiver, manual trigger and review status API."""

import hmac
import json
from typing import Callable

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from .config import Settings, get_settings
from .github_client import GitHubError, build_github_client
from .security import verify_github_signature
from .store import ReviewStore, build_store

PR_ACTIONS = {"opened", "synchronize", "reopened", "ready_for_review"}

app = FastAPI(title="AI Code Review", version="1.0.0")


def get_store(settings: Settings = Depends(get_settings)) -> ReviewStore:
    return build_store(settings)


def get_enqueuer() -> Callable[[str], None]:
    from .worker import review_pull_request  # imported lazily so the API starts without a broker

    return lambda review_id: review_pull_request.delay(review_id)


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


@app.post("/webhooks/github")
async def github_webhook(
    request: Request,
    x_github_event: str = Header(default=""),
    x_hub_signature_256: str | None = Header(default=None),
    settings: Settings = Depends(get_settings),
    store: ReviewStore = Depends(get_store),
    enqueue: Callable[[str], None] = Depends(get_enqueuer),
):
    if not settings.github_webhook_secret:
        raise HTTPException(503, "GITHUB_WEBHOOK_SECRET is not configured")
    body = await request.body()
    if not verify_github_signature(settings.github_webhook_secret, body, x_hub_signature_256):
        raise HTTPException(401, "Invalid webhook signature")

    if x_github_event == "ping":
        return {"status": "pong"}
    if x_github_event != "pull_request":
        return JSONResponse({"status": "ignored", "reason": f"event {x_github_event!r}"}, 202)

    payload = json.loads(body)
    action = payload.get("action")
    pr = payload["pull_request"]
    if action not in PR_ACTIONS:
        return JSONResponse({"status": "ignored", "reason": f"action {action!r}"}, 202)
    if pr.get("draft") or pr.get("state") != "open":
        return JSONResponse({"status": "ignored", "reason": "draft or closed pull request"}, 202)

    repo = payload["repository"]["full_name"]
    number = pr["number"]
    sha = pr["head"]["sha"]
    installation_id = (payload.get("installation") or {}).get("id")

    store.set_latest_sha(repo, number, sha)
    review_id, created = store.create_review(repo, number, sha, installation_id, trigger=f"webhook:{action}")
    if not created:
        return {"status": "duplicate", "review_id": review_id}
    enqueue(review_id)
    return JSONResponse({"status": "queued", "review_id": review_id}, 202)


class ManualReviewRequest(BaseModel):
    repo: str  # "owner/name"
    pr_number: int
    force: bool = False  # review again even if this commit was already reviewed


@app.post("/reviews", status_code=202)
def trigger_review(
    req: ManualReviewRequest,
    x_api_key: str = Header(default=""),
    settings: Settings = Depends(get_settings),
    store: ReviewStore = Depends(get_store),
    enqueue: Callable[[str], None] = Depends(get_enqueuer),
):
    if not settings.admin_api_key:
        raise HTTPException(404, "Manual reviews are disabled (set ADMIN_API_KEY)")
    if not hmac.compare_digest(x_api_key, settings.admin_api_key):
        raise HTTPException(401, "Invalid API key")
    try:
        pr = build_github_client(settings, repo=req.repo).get_pull_request(req.repo, req.pr_number)
    except GitHubError as exc:
        raise HTTPException(exc.status_code or 502, str(exc))

    sha = pr["head"]["sha"]
    store.set_latest_sha(req.repo, req.pr_number, sha)
    review_id, created = store.create_review(
        req.repo, req.pr_number, sha, installation_id=None, trigger="manual", force=req.force
    )
    if created:
        enqueue(review_id)
    return {"status": "queued" if created else "duplicate", "review_id": review_id}


@app.get("/reviews/{review_id}")
def get_review(
    review_id: str,
    x_api_key: str = Header(default=""),
    settings: Settings = Depends(get_settings),
    store: ReviewStore = Depends(get_store),
) -> dict:
    # Records include repo names and error text: require the key when one is set.
    if settings.admin_api_key and not hmac.compare_digest(x_api_key, settings.admin_api_key):
        raise HTTPException(401, "Invalid API key")
    job = store.get(review_id)
    if job is None:
        raise HTTPException(404, "Review not found")
    return job
