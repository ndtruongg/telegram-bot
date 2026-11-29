"""Conversation history & session persistence (local StateStore + GitHub Variables)."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from bot.core.github_vars import GitHubVariablesClient
    from bot.core.state import StateStore

logger = logging.getLogger(__name__)

GITHUB_VAR_CHAT_HISTORY = "CHAT_HISTORY"
MAX_SERIALIZED_BYTES = 32_000  # Safely below GitHub Repository Variable 48 KB limit
MAX_MESSAGE_CHARS = 2_000


@dataclass
class ChatMessage:
    """Single user or model turn stored in conversation history."""

    role: str  # "user" or "model"
    text: str
    ts: str = ""

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {"r": self.role, "t": self.text}
        if self.ts:
            data["ts"] = self.ts
        return data

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "ChatMessage | None":
        role = str(raw.get("r") or raw.get("role") or "").strip().lower()
        text = str(raw.get("t") or raw.get("text") or "").strip()
        ts = str(raw.get("ts") or "").strip()
        if role not in {"user", "model"} or not text:
            return None
        return cls(role=role, text=text[:MAX_MESSAGE_CHARS], ts=ts)


@dataclass
class ChatSession:
    """Persisted conversational state for the bot's free-text chat mode."""

    enabled: bool = True
    last_update_id: int = 0
    messages: list[ChatMessage] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "last_update_id": self.last_update_id,
            "messages": [m.to_dict() for m in self.messages],
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "ChatSession":
        enabled = bool(raw.get("enabled", True))
        raw_update_id = raw.get("last_update_id", 0)
        try:
            last_update_id = int(raw_update_id)
        except (TypeError, ValueError):
            last_update_id = 0

        messages: list[ChatMessage] = []
        raw_msgs = raw.get("messages")
        if isinstance(raw_msgs, list):
            for item in raw_msgs:
                if isinstance(item, dict):
                    parsed = ChatMessage.from_dict(item)
                    if parsed is not None:
                        messages.append(parsed)

        return cls(
            enabled=enabled,
            last_update_id=last_update_id,
            messages=messages,
        )

    def trim(self, max_messages: int, max_bytes: int = MAX_SERIALIZED_BYTES) -> None:
        """Keep at most ``max_messages`` turns and enforce a serialized byte budget."""
        limit = max(2, max_messages)
        if len(self.messages) > limit:
            self.messages = self.messages[-limit:]

        # Gemini multi-turn history should begin with a 'user' message
        while self.messages and self.messages[0].role != "user":
            self.messages.pop(0)

        while self.messages:
            encoded = json.dumps(
                self.to_dict(),
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8")
            if len(encoded) <= max_bytes:
                break
            # Drop the oldest turn (prefer dropping a user+model pair)
            self.messages.pop(0)
            while self.messages and self.messages[0].role != "user":
                self.messages.pop(0)


class ChatMemoryStore:
    """Loads and persists ChatSession across GitHub Variables, StateStore, and env JSON."""

    STATE_FEATURE_KEY = "ai_chat"
    STATE_SESSION_KEY = "session"

    def __init__(
        self,
        *,
        max_history: int = 16,
        state_store: "StateStore | None" = None,
        github_vars: "GitHubVariablesClient | None" = None,
        initial_json: str = "",
        default_enabled: bool = True,
    ) -> None:
        self._max_history = max(2, max_history)
        self._state_store = state_store
        self._github_vars = github_vars
        self._initial_json = initial_json
        self._default_enabled = default_enabled

    def load(self) -> ChatSession:
        """Load session from GitHub Variables (primary), falling back to StateStore / env JSON."""
        if self._github_vars is not None:
            remote = self._github_vars.get_variable(GITHUB_VAR_CHAT_HISTORY)
            if remote is not None:
                session = self._parse_json(remote)
                if session is not None:
                    return session

        if self._state_store is not None:
            stored = self._state_store.get(self.STATE_FEATURE_KEY, self.STATE_SESSION_KEY)
            if isinstance(stored, dict):
                return ChatSession.from_dict(stored)

        if self._initial_json:
            session = self._parse_json(self._initial_json)
            if session is not None:
                return session

        return ChatSession(enabled=self._default_enabled)

    def save(self, session: ChatSession) -> bool:
        """Trim and persist the session to GitHub Variables and/or local StateStore."""
        session.trim(self._max_history)
        saved_remote = True

        if self._github_vars is not None:
            compact = json.dumps(
                session.to_dict(),
                ensure_ascii=False,
                separators=(",", ":"),
            )
            saved_remote = self._github_vars.set_variable(GITHUB_VAR_CHAT_HISTORY, compact)
            if not saved_remote:
                logger.warning("Không thể đồng bộ lịch sử chat lên GitHub Variable '%s'.", GITHUB_VAR_CHAT_HISTORY)

        if self._state_store is not None:
            self._state_store.set(self.STATE_FEATURE_KEY, self.STATE_SESSION_KEY, session.to_dict())

        return saved_remote

    @staticmethod
    def _parse_json(raw: str) -> ChatSession | None:
        text = (raw or "").strip()
        if not text:
            return None
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            logger.warning("Không thể parse JSON lịch sử chat (%s).", exc)
            return None
        if not isinstance(data, dict):
            return None
        return ChatSession.from_dict(data)
