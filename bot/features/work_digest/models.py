"""Data models and helpers for the multi-group Work Digest feature."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class TelegramGroupInfo:
    """Metadata for a Telegram group or channel visible to the user's account."""

    group_id: int
    title: str
    username: str = ""
    is_channel: bool = False


@dataclass(frozen=True)
class GroupMessage:
    """A single relevant message read from a Telegram group."""

    group_id: int
    group_title: str
    message_id: int
    sender_name: str
    timestamp: datetime
    text: str
    mentions_me: bool = False
    reply_to_sender: str = ""
    reply_to_snippet: str = ""
    link: str = ""


@dataclass(frozen=True)
class GroupBatch:
    """Messages collected from one tracked Telegram group."""

    group_id: int
    group_title: str
    messages: tuple[GroupMessage, ...] = ()
    error: str = ""


@dataclass(frozen=True)
class WorkTask:
    """An actionable work item extracted for the user."""

    group_title: str
    summary: str
    requester: str = ""
    deadline: str = ""
    priority: str = "normal"  # "high" | "normal"
    message_link: str = ""


@dataclass(frozen=True)
class GroupSummary:
    """Concise overview of activity in one tracked group."""

    group_title: str
    message_count: int
    highlights: tuple[str, ...] = ()
    action_needed: bool = False


@dataclass(frozen=True)
class WorkDigestReport:
    """Complete synthesized work digest ready to render for Telegram."""

    generated_at: datetime
    lookback_hours: int
    total_groups: int
    total_messages: int
    tasks_for_me: tuple[WorkTask, ...] = ()
    group_summaries: tuple[GroupSummary, ...] = ()
    used_ai: bool = False
    fallback_reason: str = ""
    errors: tuple[str, ...] = ()


def build_message_link(group_id: int, message_id: int, username: str = "") -> str:
    """Build a direct Telegram message link when supported (public username or supergroup)."""
    if message_id <= 0:
        return ""
    clean_user = username.strip().lstrip("@")
    if clean_user:
        return f"https://t.me/{clean_user}/{message_id}"
    raw_id = str(group_id)
    if raw_id.startswith("-100") and len(raw_id) > 4:
        return f"https://t.me/c/{raw_id[4:]}/{message_id}"
    return ""


def detect_mentions_me(
    text: str,
    *,
    my_username: str = "",
    my_keywords: tuple[str, ...] = (),
    is_reply_to_me: bool = False,
) -> bool:
    """Return True if a message directly tags, replies to, or calls out the user."""
    if is_reply_to_me:
        return True
    if not text:
        return False
    lowered = text.lower()
    clean_user = my_username.strip().lstrip("@").lower()
    if clean_user:
        if re.search(rf"(?<!\w)@{re.escape(clean_user)}(?!\w)", lowered):
            return True
    for kw in my_keywords:
        cleaned = kw.strip().lower()
        if not cleaned:
            continue
        if re.search(rf"(?<!\w){re.escape(cleaned)}(?!\w)", lowered):
            return True
    return False
