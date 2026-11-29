"""Gemini AI work-digest summarizer with deterministic message-link grounding and fallback."""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import requests

from bot.config import (
    DEFAULT_GEMINI_MODEL,
    RETRYABLE_GEMINI_HTTP_STATUSES,
    build_gemini_model_candidates,
)
from bot.features.work_digest.models import (
    GroupBatch,
    GroupMessage,
    GroupSummary,
    WorkDigestReport,
    WorkTask,
)

logger = logging.getLogger(__name__)

GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta/models"
_CODE_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)
_WORK_FALLBACK_KEYWORDS: tuple[str, ...] = (
    "deadline",
    "gấp",
    "urgent",
    "review",
    "deploy",
    "release",
    "fix",
    "bug",
    "lỗi",
    "nhờ",
    "check",
    "kiểm tra",
    "báo cáo",
    "họp",
    "meeting",
    "confirm",
    "xác nhận",
    "task",
    "ticket",
    "khách hàng",
)
_MAX_PROMPT_CHARS = 28000


def _extract_gemini_text(payload: dict[str, Any]) -> str:
    candidates = payload.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        return ""
    content = candidates[0].get("content")
    if not isinstance(content, dict):
        return ""
    parts = content.get("parts")
    if not isinstance(parts, list):
        return ""
    chunks = [
        part["text"]
        for part in parts
        if isinstance(part, dict) and isinstance(part.get("text"), str)
    ]
    return "\n".join(chunks).strip()


def _build_prompt(
    batches: list[GroupBatch],
    *,
    my_display_name: str,
    my_keywords: tuple[str, ...],
    tz: ZoneInfo,
) -> tuple[str, dict[int, GroupMessage]]:
    """Build Gemini prompt and an index map ``{msg_idx: GroupMessage}`` for verified links."""
    msg_index: dict[int, GroupMessage] = {}
    sections: list[str] = []
    counter = 1
    used_chars = 0

    for batch in batches:
        if not batch.messages:
            continue
        lines = [f"=== NHÓM: {batch.group_title} ({len(batch.messages)} tin) ==="]
        for msg in batch.messages:
            local_ts = (
                msg.timestamp.astimezone(tz)
                if msg.timestamp.tzinfo is not None
                else msg.timestamp
            )
            time_str = local_ts.strftime("%H:%M %d/%m")
            tag_flag = " [TAG_TOI]" if msg.mentions_me else ""
            reply_part = ""
            if msg.reply_to_sender and msg.reply_to_snippet:
                reply_part = f' (trả lời {msg.reply_to_sender}: "{msg.reply_to_snippet}")'
            clean_text = " ".join(msg.text.split())
            if len(clean_text) > 500:
                clean_text = clean_text[:497] + "..."
            line = f"[M{counter}] {time_str} | {msg.sender_name}{tag_flag}{reply_part}: {clean_text}"

            if used_chars + len(line) > _MAX_PROMPT_CHARS:
                break
            used_chars += len(line) + 1
            msg_index[counter] = msg
            lines.append(line)
            counter += 1

        if len(lines) > 1:
            sections.append("\n".join(lines))
        if used_chars >= _MAX_PROMPT_CHARS:
            break

    joined = "\n\n".join(sections)
    aliases = ", ".join(my_keywords) if my_keywords else "(không có thêm)"
    identity_line = f"{my_display_name or 'Người dùng chính'} | Từ khóa tên: {aliases}"

    prompt = (
        "Bạn là trợ lý tổng hợp công việc cá nhân từ các nhóm chat Telegram.\n"
        f"Người dùng chính cần tổng hợp: {identity_line}\n"
        "Các tin nhắn có gắn nhãn [TAG_TOI] là tin nhắn nhắc trực tiếp hoặc trả lời người dùng.\n\n"
        "Hãy đọc toàn bộ hội thoại bên dưới, lọc bỏ tán gẫu/xã giao không liên quan công việc, "
        "và trả về DUY NHẤT một JSON object hợp lệ theo cấu trúc:\n"
        "{\n"
        '  "tasks_for_me": [\n'
        "    {\n"
        '      "group_title": "Tên nhóm",\n'
        '      "summary": "Mô tả ngắn gọn, rõ ràng đầu việc cần làm hoặc cần phản hồi (tối đa ~25 từ)",\n'
        '      "requester": "Tên người giao / hỏi (để trống nếu không rõ)",\n'
        '      "deadline": "Mốc thời gian nếu có (vd: 17:00 hôm nay, thứ 5), để trống nếu không có",\n'
        '      "priority": "high hoặc normal",\n'
        '      "message_index": 1\n'
        "    }\n"
        "  ],\n"
        '  "group_summaries": [\n'
        "    {\n"
        '      "group_title": "Tên nhóm",\n'
        '      "highlights": ["Ý chính/quyết định quan trọng 1", "Ý chính 2"],\n'
        '      "action_needed": true\n'
        "    }\n"
        "  ]\n"
        "}\n\n"
        "Quy tắc bắt buộc:\n"
        "- `tasks_for_me`: ưu tiên việc có [TAG_TOI], việc giao trực tiếp, câu hỏi đang chờ người dùng trả lời, "
        "hoặc deadline ảnh hưởng tới người dùng. Nếu không có việc nào, trả mảng rỗng [].\n"
        "- `message_index`: số nguyên khớp chính xác với mã [M<số>] của tin nhắn gốc (hoặc null nếu tổng hợp nhiều tin).\n"
        "- `group_summaries`: tóm tắt 1-3 gạch đầu dòng ngắn gọn nhất cho mỗi nhóm có nội dung công việc; "
        "nếu nhóm chỉ tán gẫu, ghi 1 câu 'Không có đầu việc nổi bật.' và `action_needed`: false.\n"
        "- Không dùng thẻ HTML hay Markdown trong giá trị JSON. Viết tiếng Việt tự nhiên, súc tích.\n\n"
        f"NỘI DUNG HỘI THOẠI:\n{joined}"
    )
    return prompt, msg_index


def _parse_ai_response(
    raw_text: str,
    *,
    batches: list[GroupBatch],
    msg_index: dict[int, GroupMessage],
    generated_at: datetime,
    lookback_hours: int,
    errors: tuple[str, ...],
) -> WorkDigestReport | None:
    cleaned = _CODE_FENCE_RE.sub("", raw_text.strip()).strip()
    if not cleaned:
        return None
    try:
        data = json.loads(cleaned)
    except json.JSONDecodeError:
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start == -1 or end == -1 or end <= start:
            return None
        try:
            data = json.loads(cleaned[start : end + 1])
        except json.JSONDecodeError:
            return None

    if not isinstance(data, dict):
        return None

    count_by_title = {b.group_title.lower(): len(b.messages) for b in batches}

    tasks: list[WorkTask] = []
    raw_tasks = data.get("tasks_for_me")
    if isinstance(raw_tasks, list):
        for item in raw_tasks[:15]:
            if not isinstance(item, dict):
                continue
            summary = str(item.get("summary") or "").strip()
            if not summary:
                continue
            group_title = str(item.get("group_title") or "").strip()
            requester = str(item.get("requester") or "").strip()
            deadline = str(item.get("deadline") or "").strip()
            priority = str(item.get("priority") or "normal").strip().lower()
            if priority not in {"high", "normal"}:
                priority = "normal"

            link = ""
            raw_idx = item.get("message_index")
            if isinstance(raw_idx, int) and raw_idx in msg_index:
                matched_msg = msg_index[raw_idx]
                link = matched_msg.link
                if not group_title:
                    group_title = matched_msg.group_title

            tasks.append(
                WorkTask(
                    group_title=group_title or "Nhóm",
                    summary=summary,
                    requester=requester,
                    deadline=deadline,
                    priority=priority,
                    message_link=link,
                )
            )

    summaries: list[GroupSummary] = []
    raw_summaries = data.get("group_summaries")
    if isinstance(raw_summaries, list):
        for item in raw_summaries:
            if not isinstance(item, dict):
                continue
            title = str(item.get("group_title") or "").strip()
            if not title:
                continue
            raw_hl = item.get("highlights")
            highlights = tuple(
                str(h).strip()
                for h in (raw_hl if isinstance(raw_hl, list) else [])
                if str(h).strip()
            )[:4]
            summaries.append(
                GroupSummary(
                    group_title=title,
                    message_count=count_by_title.get(title.lower(), 0),
                    highlights=highlights,
                    action_needed=bool(item.get("action_needed", False)),
                )
            )

    total_messages = sum(len(b.messages) for b in batches)
    return WorkDigestReport(
        generated_at=generated_at,
        lookback_hours=lookback_hours,
        total_groups=len(batches),
        total_messages=total_messages,
        tasks_for_me=tuple(tasks),
        group_summaries=tuple(summaries),
        used_ai=True,
        errors=errors,
    )


def _build_fallback_report(
    batches: list[GroupBatch],
    *,
    generated_at: datetime,
    lookback_hours: int,
    fallback_reason: str,
    errors: tuple[str, ...],
) -> WorkDigestReport:
    """Keyword & mention-based fallback when Gemini API is unavailable."""
    tasks: list[WorkTask] = []
    summaries: list[GroupSummary] = []

    for batch in batches:
        matched_msgs: list[GroupMessage] = []
        for msg in batch.messages:
            lowered = msg.text.lower()
            is_work = msg.mentions_me or any(kw in lowered for kw in _WORK_FALLBACK_KEYWORDS)
            if is_work:
                matched_msgs.append(msg)
                if msg.mentions_me and len(tasks) < 12:
                    snippet = " ".join(msg.text.split())
                    if len(snippet) > 140:
                        snippet = snippet[:137] + "..."
                    tasks.append(
                        WorkTask(
                            group_title=batch.group_title,
                            summary=snippet,
                            requester=msg.sender_name,
                            priority="high",
                            message_link=msg.link,
                        )
                    )

        if not batch.messages:
            if not batch.error:
                summaries.append(
                    GroupSummary(
                        group_title=batch.group_title,
                        message_count=0,
                        highlights=("Không có tin nhắn mới.",),
                        action_needed=False,
                    )
                )
            continue

        if matched_msgs:
            highlights = tuple(
                f"{m.sender_name}: {' '.join(m.text.split())[:100]}"
                for m in matched_msgs[-3:]
            )
            summaries.append(
                GroupSummary(
                    group_title=batch.group_title,
                    message_count=len(batch.messages),
                    highlights=highlights,
                    action_needed=any(m.mentions_me for m in matched_msgs),
                )
            )
        else:
            summaries.append(
                GroupSummary(
                    group_title=batch.group_title,
                    message_count=len(batch.messages),
                    highlights=("Không phát hiện tin nhắn có từ khóa công việc nổi bật.",),
                    action_needed=False,
                )
            )

    return WorkDigestReport(
        generated_at=generated_at,
        lookback_hours=lookback_hours,
        total_groups=len(batches),
        total_messages=sum(len(b.messages) for b in batches),
        tasks_for_me=tuple(tasks),
        group_summaries=tuple(summaries),
        used_ai=False,
        fallback_reason=fallback_reason,
        errors=errors,
    )


def summarize_work_batches(
    batches: list[GroupBatch],
    *,
    generated_at: datetime,
    lookback_hours: int,
    tz: ZoneInfo,
    my_display_name: str = "",
    my_keywords: tuple[str, ...] = (),
    api_key: str = "",
    model: str = DEFAULT_GEMINI_MODEL,
    session: requests.Session | None = None,
    timeout: int = 35,
) -> WorkDigestReport:
    """Summarize collected Telegram group batches into a WorkDigestReport using Gemini AI."""
    errors = tuple(b.error for b in batches if b.error)
    total_messages = sum(len(b.messages) for b in batches)
    if total_messages == 0:
        return WorkDigestReport(
            generated_at=generated_at,
            lookback_hours=lookback_hours,
            total_groups=len(batches),
            total_messages=0,
            tasks_for_me=(),
            group_summaries=tuple(
                GroupSummary(
                    group_title=b.group_title,
                    message_count=0,
                    highlights=("Không có tin nhắn mới.",),
                    action_needed=False,
                )
                for b in batches
                if not b.error
            ),
            used_ai=False,
            errors=errors,
        )

    clean_key = (api_key or "").strip()
    if not clean_key:
        return _build_fallback_report(
            batches,
            generated_at=generated_at,
            lookback_hours=lookback_hours,
            fallback_reason="Chưa cấu hình GEMINI_API_KEY",
            errors=errors,
        )

    prompt, msg_index = _build_prompt(
        batches,
        my_display_name=my_display_name,
        my_keywords=my_keywords,
        tz=tz,
    )
    http = session or requests.Session()
    candidates = build_gemini_model_candidates(model)
    last_error = "Không nhận được phản hồi hợp lệ từ Gemini API"

    for idx, candidate_model in enumerate(candidates):
        url = f"{GEMINI_API_BASE}/{candidate_model}:generateContent"
        payload = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {
                "temperature": 0.2,
                "responseMimeType": "application/json",
            },
        }
        try:
            resp = http.post(
                url,
                params={"key": clean_key},
                json=payload,
                timeout=timeout,
            )
        except requests.RequestException as exc:
            last_error = f"Lỗi kết nối Gemini API: {exc}"
            logger.warning("Lỗi kết nối Gemini (%s): %s", candidate_model, exc)
            continue

        if resp.status_code == 200:
            try:
                body = resp.json()
            except ValueError:
                last_error = "Phản hồi Gemini không phải JSON hợp lệ"
                continue
            raw_text = _extract_gemini_text(body)
            parsed = _parse_ai_response(
                raw_text,
                batches=batches,
                msg_index=msg_index,
                generated_at=generated_at,
                lookback_hours=lookback_hours,
                errors=errors,
            )
            if parsed is not None:
                return parsed
            last_error = "Không thể phân tích JSON tóm tắt từ Gemini"
            continue

        if resp.status_code in RETRYABLE_GEMINI_HTTP_STATUSES and idx < len(candidates) - 1:
            logger.warning(
                "Model Gemini '%s' trả về HTTP %s, thử model dự phòng '%s'.",
                candidate_model,
                resp.status_code,
                candidates[idx + 1],
            )
            last_error = f"HTTP {resp.status_code}"
            continue

        last_error = f"Gemini HTTP {resp.status_code}"
        logger.error("Gemini API lỗi (%s) với model '%s': %s", resp.status_code, candidate_model, resp.text[:200])
        break

    return _build_fallback_report(
        batches,
        generated_at=generated_at,
        lookback_hours=lookback_hours,
        fallback_reason=last_error,
        errors=errors,
    )
