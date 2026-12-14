# AI Code Review

A GitHub pull request reviewer. When a PR is opened or updated, GitHub sends a webhook; a
Celery worker fetches the diff, asks Claude to review it for **bugs, security issues,
performance problems and code quality**, and posts the results back to the PR as **inline
review comments** (with one-click suggested fixes) plus a summary and a commit status.

```
GitHub ──webhook──▶ FastAPI ──enqueue──▶ Redis ──▶ Celery worker ──▶ Claude
   ▲                  │                                  │
   │                  └─ dedupe + job status (Redis)     │
   └──────────── inline review comments + commit status ◀┘
```

## Features

- **GitHub integration:** verifies webhook signatures (`X-Hub-Signature-256`) and reacts to
  `pull_request` events (`opened`, `synchronize`, `reopened`, `ready_for_review`). Draft and
  closed PRs are skipped. Authenticates as a GitHub App or with a token.
- **AI review that verifies instead of guessing:** the worker checks out the PR's head commit,
  and Claude (`claude-opus-5-5` by default) gets read-only tools on that checkout:
  `read_file`, `search_code` (git grep) and `list_dir`. When a possible problem depends on
  code outside the diff, such as a function defined in another file or a caller of a changed
  signature, Claude reads that code before reporting.
  - Every finding comes back through structured outputs (a JSON schema) with a file, a line
    range, a severity (critical/high/medium/low), a category
    (bug/security/performance/code_quality), an explanation, an optional fix, and **evidence**:
    the files and lines it checked.
  - Findings Claude could not verify are not posted (`REQUIRE_CONFIRMED=true`).
  - Repository code is only read, never executed.
- **Inline feedback:** the diff is sent with new-file line numbers, and every finding is
  checked against the lines GitHub allows comments on before posting. Findings that can't be
  placed go into the review summary. Fixes are posted as GitHub ```` ```suggestion ```` blocks.
- **Asynchronous jobs:** the webhook returns `202` immediately; reviews run in Celery workers
  with retries and exponential backoff for rate limits, 5xx errors and network failures.
- **Safe with real traffic:**
  - Each commit is reviewed only once, even when GitHub redelivers the webhook.
  - If a newer commit is pushed during a review, the old review is not posted.
  - Large PRs are split into batches.
  - Lock files, build output and binaries are skipped.
  - If GitHub rejects a comment position, the review is posted as a summary instead.
- **Commit status** `ai-code-review`: pending while running, then success, or failure when
  there is a critical finding (configurable).

## Project layout

| File | What it does |
|---|---|
| `app/main.py` | FastAPI: `POST /webhooks/github`, `POST /reviews` (manual trigger), `GET /reviews/{id}`, `GET /health` |
| `app/worker.py` | Celery app and the `review_pull_request` task (retries, failure handling) |
| `app/pipeline.py` | The review job: fetch files, batch, call Claude, validate lines, post the review |
| `app/reviewer.py` | Claude prompt, JSON schema and the agent loop (tool calls until a final review) |
| `app/repo.py` | Shallow checkout of `refs/pull/<n>/head`, token passed via env config, deleted afterwards |
| `app/repo_tools.py` | `read_file` / `search_code` / `list_dir`, confined to the checkout (no `..`, symlinks or `.git`) |
| `app/diff_parser.py` | Parses unified diff hunks into numbered lines and commentable lines |
| `app/github_client.py` | GitHub REST client and App/token authentication |
| `app/store.py` | Redis job records, de-duplication, latest commit per PR |
| `app/formatter.py` | Markdown for inline comments and the summary |

## Setup

### 1. Credentials

Copy `.env.example` to `.env` and fill it in:

- **Claude:** `ANTHROPIC_API_KEY` from the [Claude Console](https://platform.claude.com/).
  For local runs outside Docker you can instead run `ant auth login`.
- **Webhook secret:** any long random string, e.g. `openssl rand -hex 32`.
- **GitHub, option A (recommended): a GitHub App.**
  1. Create the App under Settings → Developer settings → GitHub Apps.
  2. Permissions: *Pull requests* read and write, *Contents* read, *Commit statuses* read and
     write. Subscribe to the *Pull request* event.
  3. Set the webhook URL to `https://<your-host>/webhooks/github`, then install the App on
     your repositories.
  4. Set `GITHUB_APP_ID` and `GITHUB_APP_PRIVATE_KEY_PATH`.
- **GitHub, option B: a fine-grained personal access token** with the same permissions, set
  as `GITHUB_TOKEN`. Add a repository webhook (content type `application/json`, the
  *Pull requests* event) pointing to `/webhooks/github`.

### 2. Run with Docker

```bash
docker compose up --build
```

This starts Redis, the API on port 8000 and a Celery worker. To receive webhooks on your
machine, expose port 8000 with a tunnel such as `ngrok http 8000` or `cloudflared`.

### 3. Run without Docker

```bash
python3.10 -m venv .venv && . .venv/bin/activate   # Python 3.10+
pip install -r requirements-dev.txt
redis-server &                                      # or point REDIS_URL at any Redis
uvicorn app.main:app --reload
celery -A app.worker.celery_app worker --loglevel=info   # in a second terminal
```

### 4. Try it

Open or push to a pull request in a connected repository. Or trigger a review by hand
(needs `ADMIN_API_KEY`):

```bash
curl -X POST localhost:8000/reviews -H "X-API-Key: $ADMIN_API_KEY" \
  -H "Content-Type: application/json" -d '{"repo": "owner/name", "pr_number": 12}'
# -> {"status": "queued", "review_id": "..."}

curl localhost:8000/reviews/<review_id> -H "X-API-Key: $ADMIN_API_KEY"
# -> status: queued | running | retrying | completed | superseded | failed
```
