"""Data models, Mermaid URL builder, and compact JSON serialization for study_coach."""

from __future__ import annotations

import base64
import json
import re
from dataclasses import dataclass, field
from typing import Any

MAX_WEAK_POINTS = 15
MAX_WEEKLY_SUMMARIES = 10
MAX_WEEKLY_SCORES = 12
MAX_MERMAID_CHARS = 1800

_MERMAID_FENCE_RE = re.compile(r"^```(?:mermaid)?\s*|\s*```$", re.IGNORECASE)
_MERMAID_VALID_PREFIXES = (
    "graph ",
    "graph\n",
    "flowchart ",
    "flowchart\n",
    "sequencediagram",
    "statediagram",
    "classdiagram",
    "erdiagram",
    "mindmap",
    "timeline",
    "pie",
)


def clean_mermaid_code(raw: str | None) -> str:
    """Normalize Mermaid code and return empty string if invalid or too long."""
    if not isinstance(raw, str):
        return ""
    cleaned = _MERMAID_FENCE_RE.sub("", raw.strip()).strip()
    if not cleaned or len(cleaned) > MAX_MERMAID_CHARS:
        return ""
    lowered = cleaned.lower()
    if not any(lowered.startswith(prefix) for prefix in _MERMAID_VALID_PREFIXES):
        return ""
    return cleaned


def build_mermaid_image_url(mermaid_code: str) -> str | None:
    """Convert valid Mermaid diagram source into a free mermaid.ink PNG URL."""
    cleaned = clean_mermaid_code(mermaid_code)
    if not cleaned:
        return None
    encoded = base64.urlsafe_b64encode(cleaned.encode("utf-8")).decode("ascii")
    return f"https://mermaid.ink/img/{encoded}?type=png&bgColor=FFFFFF"


@dataclass(frozen=True)
class RoadmapItem:
    """A single lesson entry inside the structured course syllabus."""

    index: int
    title: str
    focus: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "i": self.index,
            "t": self.title,
            "f": self.focus,
        }

    @classmethod
    def from_dict(cls, data: Any, fallback_index: int = 0) -> RoadmapItem | None:
        if not isinstance(data, dict):
            return None
        title = str(data.get("t", data.get("title", ""))).strip()
        if not title:
            return None
        focus = str(data.get("f", data.get("focus", ""))).strip()
        raw_idx = data.get("i", data.get("index", fallback_index))
        try:
            index = int(raw_idx)
        except (TypeError, ValueError):
            index = fallback_index
        return cls(index=index, title=title, focus=focus)


@dataclass(frozen=True)
class QuizQuestion:
    """A multiple-choice question (A/B/C/D) with explanation and concept tag."""

    question: str
    options: tuple[str, ...]
    correct_index: int
    explanation: str
    concept: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "q": self.question,
            "o": list(self.options),
            "c": self.correct_index,
            "e": self.explanation,
            "k": self.concept,
        }

    @classmethod
    def from_dict(cls, data: Any) -> QuizQuestion | None:
        if not isinstance(data, dict):
            return None
        question = str(data.get("q", data.get("question", ""))).strip()
        raw_options = data.get("o", data.get("options"))
        if not question or not isinstance(raw_options, list):
            return None
        options = tuple(str(opt).strip() for opt in raw_options if str(opt).strip())
        if len(options) < 2 or len(options) > 4:
            return None
        raw_correct = data.get("c", data.get("correct_index", 0))
        try:
            correct_index = int(raw_correct)
        except (TypeError, ValueError):
            return None
        if correct_index < 0 or correct_index >= len(options):
            return None
        explanation = str(data.get("e", data.get("explanation", ""))).strip()
        concept = str(data.get("k", data.get("concept", ""))).strip()
        return cls(
            question=question,
            options=options,
            correct_index=correct_index,
            explanation=explanation,
            concept=concept,
        )


@dataclass
class DailyPackage:
    """Full day's learning bundle generated once in the morning (theory + diagram + quizzes)."""

    date: str
    lesson_index: int
    lesson_title: str
    theory_html: str
    diagram_mermaid: str = ""
    diagram_caption: str = ""
    key_takeaways: list[str] = field(default_factory=list)
    afternoon_questions: list[QuizQuestion] = field(default_factory=list)
    evening_questions: list[QuizQuestion] = field(default_factory=list)
    morning_sent: bool = False
    afternoon_sent: bool = False
    evening_sent: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "date": self.date,
            "idx": self.lesson_index,
            "title": self.lesson_title,
            "theory": self.theory_html,
            "mermaid": self.diagram_mermaid,
            "dcap": self.diagram_caption,
            "keys": self.key_takeaways[:6],
            "aq": [q.to_dict() for q in self.afternoon_questions],
            "eq": [q.to_dict() for q in self.evening_questions],
            "ms": self.morning_sent,
            "as": self.afternoon_sent,
            "es": self.evening_sent,
        }

    @classmethod
    def from_dict(cls, data: Any) -> DailyPackage | None:
        if not isinstance(data, dict):
            return None
        date = str(data.get("date", "")).strip()
        lesson_title = str(data.get("title", "")).strip()
        theory_html = str(data.get("theory", "")).strip()
        if not date or not lesson_title or not theory_html:
            return None
        try:
            lesson_index = int(data.get("idx", 0))
        except (TypeError, ValueError):
            lesson_index = 0
        raw_keys = data.get("keys")
        key_takeaways = (
            [str(k).strip() for k in raw_keys if str(k).strip()]
            if isinstance(raw_keys, list)
            else []
        )
        afternoon_questions = [
            parsed
            for item in (data.get("aq") or [])
            if (parsed := QuizQuestion.from_dict(item)) is not None
        ]
        evening_questions = [
            parsed
            for item in (data.get("eq") or [])
            if (parsed := QuizQuestion.from_dict(item)) is not None
        ]
        return cls(
            date=date,
            lesson_index=lesson_index,
            lesson_title=lesson_title,
            theory_html=theory_html,
            diagram_mermaid=clean_mermaid_code(data.get("mermaid", "")),
            diagram_caption=str(data.get("dcap", "")).strip(),
            key_takeaways=key_takeaways,
            afternoon_questions=afternoon_questions,
            evening_questions=evening_questions,
            morning_sent=bool(data.get("ms", False)),
            afternoon_sent=bool(data.get("as", False)),
            evening_sent=bool(data.get("es", False)),
        )


@dataclass
class ActiveQuizSession:
    """Currently active interactive multiple-choice quiz session."""

    session_id: str
    kind: str  # "afternoon" | "evening" | "weekly"
    title: str
    questions: list[QuizQuestion]
    current_index: int = 0
    correct_count: int = 0
    completed: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "sid": self.session_id,
            "kind": self.kind,
            "title": self.title,
            "qs": [q.to_dict() for q in self.questions],
            "ci": self.current_index,
            "cc": self.correct_count,
            "done": self.completed,
        }

    @classmethod
    def from_dict(cls, data: Any) -> ActiveQuizSession | None:
        if not isinstance(data, dict):
            return None
        session_id = str(data.get("sid", "")).strip()
        kind = str(data.get("kind", "")).strip()
        title = str(data.get("title", "")).strip()
        questions = [
            parsed
            for item in (data.get("qs") or [])
            if (parsed := QuizQuestion.from_dict(item)) is not None
        ]
        if not session_id or not kind or not questions:
            return None
        try:
            current_index = int(data.get("ci", 0))
            correct_count = int(data.get("cc", 0))
        except (TypeError, ValueError):
            current_index, correct_count = 0, 0
        return cls(
            session_id=session_id,
            kind=kind,
            title=title,
            questions=questions,
            current_index=max(0, current_index),
            correct_count=max(0, correct_count),
            completed=bool(data.get("done", False)),
        )


@dataclass(frozen=True)
class WeeklyLessonSummary:
    """Compact summary of a lesson completed during the current week."""

    date: str
    lesson_index: int
    title: str
    key_takeaways: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "d": self.date,
            "i": self.lesson_index,
            "t": self.title,
            "k": list(self.key_takeaways[:4]),
        }

    @classmethod
    def from_dict(cls, data: Any) -> WeeklyLessonSummary | None:
        if not isinstance(data, dict):
            return None
        title = str(data.get("t", "")).strip()
        if not title:
            return None
        date = str(data.get("d", "")).strip()
        try:
            lesson_index = int(data.get("i", 0))
        except (TypeError, ValueError):
            lesson_index = 0
        raw_keys = data.get("k")
        takeaways = (
            tuple(str(k).strip() for k in raw_keys if str(k).strip())
            if isinstance(raw_keys, list)
            else ()
        )
        return cls(date=date, lesson_index=lesson_index, title=title, key_takeaways=takeaways)


@dataclass
class StudyStats:
    """Cumulative learning metrics and streak tracking."""

    total_answered: int = 0
    total_correct: int = 0
    streak_days: int = 0
    last_active_date: str = ""
    last_weekly_quiz_week: str = ""
    weekly_scores: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ans": self.total_answered,
            "cor": self.total_correct,
            "str": self.streak_days,
            "lad": self.last_active_date,
            "lwq": self.last_weekly_quiz_week,
            "ws": self.weekly_scores[-MAX_WEEKLY_SCORES:],
        }

    @classmethod
    def from_dict(cls, data: Any) -> StudyStats:
        if not isinstance(data, dict):
            return cls()

        def _int(key: str) -> int:
            try:
                return max(0, int(data.get(key, 0)))
            except (TypeError, ValueError):
                return 0

        raw_scores = data.get("ws")
        weekly_scores = (
            [str(s).strip() for s in raw_scores if str(s).strip()][-MAX_WEEKLY_SCORES:]
            if isinstance(raw_scores, list)
            else []
        )
        return cls(
            total_answered=_int("ans"),
            total_correct=_int("cor"),
            streak_days=_int("str"),
            last_active_date=str(data.get("lad", "")).strip(),
            last_weekly_quiz_week=str(data.get("lwq", "")).strip(),
            weekly_scores=weekly_scores,
        )


@dataclass
class StudyState:
    """Complete persisted state for the single active study course."""

    topic: str
    created_at: str
    roadmap: list[RoadmapItem] = field(default_factory=list)
    current_lesson_index: int = 0
    paused: bool = False
    weekly_summaries: list[WeeklyLessonSummary] = field(default_factory=list)
    weak_points: list[str] = field(default_factory=list)
    today_package: DailyPackage | None = None
    active_quiz: ActiveQuizSession | None = None
    stats: StudyStats = field(default_factory=StudyStats)

    def add_weak_point(self, concept: str) -> None:
        cleaned = concept.strip()
        if not cleaned:
            return
        lowered = cleaned.lower()
        self.weak_points = [wp for wp in self.weak_points if wp.lower() != lowered]
        self.weak_points.append(cleaned)
        if len(self.weak_points) > MAX_WEAK_POINTS:
            self.weak_points = self.weak_points[-MAX_WEAK_POINTS:]

    def record_weekly_summary(self, summary: WeeklyLessonSummary) -> None:
        self.weekly_summaries = [
            item for item in self.weekly_summaries if item.lesson_index != summary.lesson_index
        ]
        self.weekly_summaries.append(summary)
        if len(self.weekly_summaries) > MAX_WEEKLY_SUMMARIES:
            self.weekly_summaries = self.weekly_summaries[-MAX_WEEKLY_SUMMARIES:]

    def to_dict(self) -> dict[str, Any]:
        return {
            "v": 1,
            "topic": self.topic,
            "created": self.created_at,
            "paused": self.paused,
            "idx": self.current_lesson_index,
            "rm": [item.to_dict() for item in self.roadmap],
            "ws": [item.to_dict() for item in self.weekly_summaries[-MAX_WEEKLY_SUMMARIES:]],
            "wp": self.weak_points[-MAX_WEAK_POINTS:],
            "pkg": self.today_package.to_dict() if self.today_package else None,
            "quiz": self.active_quiz.to_dict() if self.active_quiz else None,
            "st": self.stats.to_dict(),
        }

    @classmethod
    def from_dict(cls, data: Any) -> StudyState | None:
        if not isinstance(data, dict):
            return None
        topic = str(data.get("topic", "")).strip()
        if not topic:
            return None
        created_at = str(data.get("created", "")).strip()
        raw_rm = data.get("rm") or []
        roadmap: list[RoadmapItem] = []
        if isinstance(raw_rm, list):
            for idx, item in enumerate(raw_rm):
                parsed = RoadmapItem.from_dict(item, fallback_index=idx)
                if parsed is not None:
                    roadmap.append(parsed)
        try:
            current_lesson_index = max(0, int(data.get("idx", 0)))
        except (TypeError, ValueError):
            current_lesson_index = 0
        raw_ws = data.get("ws") or []
        weekly_summaries = [
            parsed
            for item in raw_ws
            if isinstance(raw_ws, list)
            and (parsed := WeeklyLessonSummary.from_dict(item)) is not None
        ]
        raw_wp = data.get("wp") or []
        weak_points = (
            [str(w).strip() for w in raw_wp if str(w).strip()][-MAX_WEAK_POINTS:]
            if isinstance(raw_wp, list)
            else []
        )
        return cls(
            topic=topic,
            created_at=created_at,
            paused=bool(data.get("paused", False)),
            roadmap=roadmap,
            current_lesson_index=current_lesson_index,
            weekly_summaries=weekly_summaries,
            weak_points=weak_points,
            today_package=DailyPackage.from_dict(data.get("pkg")),
            active_quiz=ActiveQuizSession.from_dict(data.get("quiz")),
            stats=StudyStats.from_dict(data.get("st")),
        )


def serialize_study_state(state: StudyState | None) -> str:
    """Serialize StudyState into compact JSON suitable for GitHub Variables."""
    if state is None:
        return ""
    return json.dumps(state.to_dict(), ensure_ascii=False, separators=(",", ":"))


def deserialize_study_state(raw: Any) -> StudyState | None:
    """Parse StudyState from a JSON string or dict; returns None if empty/invalid."""
    if raw is None or raw == "":
        return None
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return None
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            return None
        return StudyState.from_dict(parsed)
    if isinstance(raw, dict):
        return StudyState.from_dict(raw)
    return None
