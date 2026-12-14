"""Data models shared by the reviewer, the pipeline and the API."""

from dataclasses import dataclass, field
from enum import Enum

from pydantic import BaseModel


class Severity(str, Enum):
    critical = "critical"
    high = "high"
    medium = "medium"
    low = "low"

    @property
    def rank(self) -> int:
        return {"critical": 0, "high": 1, "medium": 2, "low": 3}[self.value]


class Category(str, Enum):
    bug = "bug"
    security = "security"
    performance = "performance"
    code_quality = "code_quality"


class Confidence(str, Enum):
    confirmed = "confirmed"  # checked against the code; evidence says where
    likely = "likely"  # could not be fully verified


class Finding(BaseModel):
    path: str
    line: int
    end_line: int
    severity: Severity
    category: Category
    confidence: Confidence = Confidence.confirmed
    title: str
    explanation: str
    evidence: str = ""
    suggested_code: str = ""


class ReviewOutput(BaseModel):
    summary: str
    findings: list[Finding]


@dataclass
class PullRequestContext:
    repo: str
    number: int
    title: str
    body: str
    head_sha: str
    base_ref: str = ""
    head_ref: str = ""


@dataclass
class FileDiff:
    path: str
    status: str
    patch: str
    annotated: str
    commentable_lines: set[int] = field(default_factory=set)
    added_lines: set[int] = field(default_factory=set)
