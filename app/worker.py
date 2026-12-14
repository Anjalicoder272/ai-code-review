"""Celery worker: runs review jobs off the request path, with retries for transient errors."""

import logging

import anthropic
from celery import Celery

from .config import get_settings
from .demo_reviewer import DemoReviewer
from .github_client import GitHubError, TransientGitHubError, build_github_client
from .pipeline import run_review
from .repo import checkout_pull_request
from .reviewer import ClaudeReviewer
from .store import build_store

log = logging.getLogger(__name__)
settings = get_settings()

celery_app = Celery("ai_code_reviewer", broker=settings.redis_url, backend=settings.redis_url)
celery_app.conf.update(
    task_acks_late=True,  # a crashed worker's job goes back to the queue
    worker_prefetch_multiplier=1,  # reviews are long; don't hoard them
    task_time_limit=20 * 60,
    task_soft_time_limit=18 * 60,
    result_expires=24 * 3600,
)

TRANSIENT_ERRORS = (
    anthropic.APIConnectionError,  # includes timeouts
    anthropic.RateLimitError,
    anthropic.InternalServerError,
    TransientGitHubError,
)
MAX_RETRIES = 3


def _fail(store, github, review_id: str, exc: Exception) -> None:
    store.update(review_id, status="failed", error=str(exc)[:1000])
    job = store.get(review_id)
    if job and github is not None:
        try:
            github.set_commit_status(job["repo"], job["head_sha"], "error", "AI review failed")
        except GitHubError:
            pass


@celery_app.task(bind=True, name="reviews.review_pull_request", max_retries=MAX_RETRIES)
def review_pull_request(self, review_id: str) -> dict:
    store = build_store(settings)
    job = store.get(review_id)
    if job is None:
        log.error("Review %s not found (expired?)", review_id)
        return {"id": review_id, "status": "missing"}

    github = None
    try:
        github = build_github_client(settings, installation_id=job["installation_id"], repo=job["repo"])

        def checkout(repo: str, number: int, sha: str):
            return checkout_pull_request(
                settings.github_git_url,
                repo,
                number,
                sha,
                token=github.tokens.get_token(),
                timeout=settings.clone_timeout_seconds,
            )

        return run_review(
            review_id,
            store=store,
            github=github,
            reviewer=DemoReviewer() if settings.reviewer_mode == "demo" else ClaudeReviewer(settings),
            settings=settings,
            checkout=checkout,
        )
    except TRANSIENT_ERRORS as exc:
        if self.request.retries < MAX_RETRIES:
            delay = 30 * 2**self.request.retries
            store.update(review_id, status="retrying", error=f"{exc} (retry in {delay}s)")
            raise self.retry(exc=exc, countdown=delay)
        _fail(store, github, review_id, exc)
        raise
    except Exception as exc:
        log.exception("Review %s failed", review_id)
        _fail(store, github, review_id, exc)
        raise
