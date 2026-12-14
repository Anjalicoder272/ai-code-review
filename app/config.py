"""Application settings, read from environment variables (or a .env file)."""

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_IGNORED_PATHS = [
    "*.lock",
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "poetry.lock",
    "Pipfile.lock",
    "go.sum",
    "*.min.js",
    "*.min.css",
    "*.map",
    "*.svg",
    "*.png",
    "*.jpg",
    "*.jpeg",
    "*.gif",
    "*.ico",
    "*.pdf",
    "dist/*",
    "build/*",
    "vendor/*",
    "node_modules/*",
]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # Infrastructure
    redis_url: str = "redis://localhost:6379/0"

    # GitHub: either a GitHub App (recommended) or a personal access token.
    github_api_url: str = "https://api.github.com"
    github_git_url: str = "https://github.com"  # where repositories are cloned from
    clone_timeout_seconds: int = 180
    github_webhook_secret: str = ""
    github_token: str = ""
    github_app_id: str = ""
    github_app_private_key: str = ""  # PEM contents; or use the path below
    github_app_private_key_path: str = ""

    # Claude
    reviewer_mode: str = "claude"  # claude | demo (rule-based, no AI, free)
    anthropic_model: str = "claude-opus-5-5"
    review_effort: str = "high"  # low | medium | high | xhigh | max
    review_max_tokens: int = 32000
    enable_refusal_fallback: bool = True
    max_agent_turns: int = 25  # model turns per batch, including tool calls

    # Only post findings Claude verified against the code ("confirmed").
    # Set to false to also post "likely" findings, marked as unverified.
    require_confirmed: bool = True

    # Review behaviour
    max_files_per_batch: int = 20
    max_batch_chars: int = 120_000  # annotated diff characters sent per Claude call
    max_patch_chars: int = 60_000  # larger single-file patches are skipped
    max_inline_comments: int = 30
    min_severity: str = "low"  # drop findings below this: low | medium | high | critical
    fail_status_on_critical: bool = True
    ignored_paths: list[str] = DEFAULT_IGNORED_PATHS

    # API
    admin_api_key: str = ""  # enables POST /reviews (manual trigger) when set
    dedupe_ttl_seconds: int = 7 * 24 * 3600
    review_record_ttl_seconds: int = 30 * 24 * 3600

    def app_private_key(self) -> str:
        if self.github_app_private_key:
            return self.github_app_private_key.replace("\\n", "\n")
        if self.github_app_private_key_path:
            return Path(self.github_app_private_key_path).read_text()
        return ""

    @property
    def uses_github_app(self) -> bool:
        return bool(self.github_app_id and self.app_private_key())


@lru_cache
def get_settings() -> Settings:
    return Settings()
