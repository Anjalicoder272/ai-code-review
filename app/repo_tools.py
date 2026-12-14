"""Read-only tools Claude uses to check its findings against the real repository."""

import subprocess
from pathlib import Path

from pydantic import BaseModel, Field, ValidationError

MAX_READ_LINES = 400
MAX_OUTPUT_CHARS = 30_000
MAX_SEARCH_RESULTS = 60
MAX_LIST_ENTRIES = 300


class ToolInputError(Exception):
    """The model sent input we can't run; returned to it as an error result."""


class ReadFileInput(BaseModel):
    path: str = Field(min_length=1)
    start_line: int = 1
    end_line: int = 0


class SearchCodeInput(BaseModel):
    query: str = Field(min_length=1, max_length=200)
    regex: bool = False
    path_glob: str = ""


class ListDirInput(BaseModel):
    path: str = ""


TOOL_DEFINITIONS = [
    {
        "name": "read_file",
        "description": (
            "Read a file from the repository at the pull request's head commit. Returns lines "
            "prefixed with their line numbers. Use it to see the full code around a change, "
            "the definition of a function or class, or how a value is set. Reads at most "
            f"{MAX_READ_LINES} lines per call: use start_line/end_line for long files."
        ),
        "eager_input_streaming": True,
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Path relative to the repository root, e.g. 'src/app.py'"},
                "start_line": {"type": "integer", "description": "First line to read (1-based). Default 1."},
                "end_line": {"type": "integer", "description": "Last line to read. 0 means as far as the limit allows."},
            },
            "required": ["path"],
            "additionalProperties": False,
        },
    },
    {
        "name": "search_code",
        "description": (
            "Search all files in the repository for text (git grep). Returns 'path:line: text' "
            f"matches, at most {MAX_SEARCH_RESULTS}. Use it to find where a function is defined "
            "or called, where a variable or setting is used, or whether a check exists elsewhere."
        ),
        "eager_input_streaming": True,
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Text to find, e.g. 'def get_user' or 'get_user('"},
                "regex": {"type": "boolean", "description": "Treat query as an extended regular expression. Default false."},
                "path_glob": {"type": "string", "description": "Optional pathspec to limit the search, e.g. '*.py' or 'src/'"},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "list_dir",
        "description": "List files and folders in a repository directory ('' for the root). Folders end with '/'.",
        "eager_input_streaming": True,
        "input_schema": {
            "type": "object",
            "properties": {"path": {"type": "string", "description": "Directory relative to the repository root"}},
            "required": ["path"],
            "additionalProperties": False,
        },
    },
]


class RepoTools:
    def __init__(self, root: Path):
        self.root = Path(root).resolve()

    def _resolve(self, rel: str) -> Path:
        """Map a model-supplied path into the checkout, refusing anything outside it."""
        candidate = (self.root / rel.lstrip("/")).resolve()  # resolve() follows symlinks
        if candidate != self.root and self.root not in candidate.parents:
            raise ToolInputError(f"Path is outside the repository: {rel}")
        if ".git" in candidate.relative_to(self.root).parts:
            raise ToolInputError("The .git directory is not readable")
        return candidate

    def run(self, name: str, raw_input: dict) -> str:
        try:
            if name == "read_file":
                return self.read_file(ReadFileInput.model_validate(raw_input))
            if name == "search_code":
                return self.search_code(SearchCodeInput.model_validate(raw_input))
            if name == "list_dir":
                return self.list_dir(ListDirInput.model_validate(raw_input))
        except ValidationError as exc:
            raise ToolInputError(f"Invalid input for {name}: {exc.errors(include_url=False)}") from exc
        raise ToolInputError(f"Unknown tool: {name}")

    def read_file(self, args: ReadFileInput) -> str:
        path = self._resolve(args.path)
        if not path.is_file():
            raise ToolInputError(f"File not found: {args.path}")
        data = path.read_bytes()
        if b"\0" in data[:8000]:
            raise ToolInputError(f"{args.path} is a binary file")
        lines = data.decode("utf-8", errors="replace").splitlines()
        start = max(args.start_line, 1)
        end = len(lines) if args.end_line <= 0 else min(args.end_line, len(lines))
        end = min(end, start + MAX_READ_LINES - 1)
        if start > len(lines):
            return f"{args.path} has only {len(lines)} lines."
        body = "\n".join(f"{n:>6}  {lines[n - 1]}" for n in range(start, end + 1))
        header = f"{args.path} (lines {start}-{end} of {len(lines)})"
        return _cap(f"{header}\n{body}")

    def search_code(self, args: SearchCodeInput) -> str:
        cmd = ["git", "grep", "-n", "-I", "--no-color", "-E" if args.regex else "-F", "-e", args.query]
        if args.path_glob:
            cmd += ["--", args.path_glob]
        try:
            out = subprocess.run(cmd, cwd=self.root, capture_output=True, text=True, timeout=20)
        except subprocess.TimeoutExpired:
            raise ToolInputError("Search timed out; use a more specific query or path_glob")
        if out.returncode == 1:
            return f"No matches for {args.query!r}."
        if out.returncode != 0:
            raise ToolInputError(f"Search failed: {out.stderr.strip()[:300]}")
        matches = out.stdout.splitlines()
        shown = [m if len(m) <= 300 else m[:300] + "…" for m in matches[:MAX_SEARCH_RESULTS]]
        extra = f"\n… {len(matches) - MAX_SEARCH_RESULTS} more matches" if len(matches) > MAX_SEARCH_RESULTS else ""
        return _cap("\n".join(shown) + extra)

    def list_dir(self, args: ListDirInput) -> str:
        path = self._resolve(args.path or ".")
        if not path.is_dir():
            raise ToolInputError(f"Not a directory: {args.path}")
        entries = sorted(p for p in path.iterdir() if p.name != ".git")
        names = [p.name + ("/" if p.is_dir() else "") for p in entries[:MAX_LIST_ENTRIES]]
        if len(entries) > MAX_LIST_ENTRIES:
            names.append(f"… {len(entries) - MAX_LIST_ENTRIES} more")
        return "\n".join(names) or "(empty directory)"


def _cap(text: str) -> str:
    if len(text) <= MAX_OUTPUT_CHARS:
        return text
    return text[:MAX_OUTPUT_CHARS] + "\n… (output truncated; narrow the request)"
