"""Review job state in Redis: status records, de-duplication and latest-commit tracking."""

import time
import uuid

import redis


class ReviewStore:
    def __init__(self, client: redis.Redis, dedupe_ttl: int, record_ttl: int):
        self.r = client
        self.dedupe_ttl = dedupe_ttl
        self.record_ttl = record_ttl

    @staticmethod
    def _record_key(review_id: str) -> str:
        return f"review:{review_id}"

    @staticmethod
    def _dedupe_key(repo: str, pr: int, sha: str) -> str:
        return f"review-key:{repo}:{pr}:{sha}"

    @staticmethod
    def _latest_key(repo: str, pr: int) -> str:
        return f"pr-latest:{repo}:{pr}"

    def create_review(
        self,
        repo: str,
        pr_number: int,
        head_sha: str,
        installation_id: int | None,
        trigger: str,
        force: bool = False,
    ) -> tuple[str, bool]:
        """Create a review record unless one exists for this exact commit.

        Returns (review_id, created). GitHub retries webhook deliveries and sends
        several events per push, so the same commit must only be reviewed once.
        """
        dedupe_key = self._dedupe_key(repo, pr_number, head_sha)
        review_id = uuid.uuid4().hex
        if force:
            self.r.set(dedupe_key, review_id, ex=self.dedupe_ttl)
        elif not self.r.set(dedupe_key, review_id, nx=True, ex=self.dedupe_ttl):
            return self.r.get(dedupe_key), False

        now = str(time.time())
        key = self._record_key(review_id)
        self.r.hset(
            key,
            mapping={
                "id": review_id,
                "repo": repo,
                "pr_number": str(pr_number),
                "head_sha": head_sha,
                "installation_id": str(installation_id or ""),
                "trigger": trigger,
                "status": "queued",
                "created_at": now,
                "updated_at": now,
            },
        )
        self.r.expire(key, self.record_ttl)
        return review_id, True

    def get(self, review_id: str) -> dict | None:
        data = self.r.hgetall(self._record_key(review_id))
        if not data:
            return None
        data["pr_number"] = int(data["pr_number"])
        data["installation_id"] = int(data["installation_id"]) if data.get("installation_id") else None
        for field in ("findings_count", "inline_comments"):
            if field in data:
                data[field] = int(data[field])
        return data

    def update(self, review_id: str, **fields) -> None:
        fields["updated_at"] = time.time()
        self.r.hset(
            self._record_key(review_id),
            mapping={k: "" if v is None else str(v) for k, v in fields.items()},
        )

    def set_latest_sha(self, repo: str, pr_number: int, sha: str) -> None:
        self.r.set(self._latest_key(repo, pr_number), sha, ex=self.record_ttl)

    def get_latest_sha(self, repo: str, pr_number: int) -> str | None:
        return self.r.get(self._latest_key(repo, pr_number))


def build_store(settings) -> ReviewStore:
    client = redis.Redis.from_url(settings.redis_url, decode_responses=True)
    return ReviewStore(client, settings.dedupe_ttl_seconds, settings.review_record_ttl_seconds)
