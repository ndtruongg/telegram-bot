"""Telegram HTML formatters for the multi-group Work Digest feature."""

from __future__ import annotations

import html
import re
from zoneinfo import ZoneInfo

from bot.features.work_digest.models import GroupBatch, TelegramGroupInfo, WorkDigestReport


_DIVIDER = "───────────────"


def format_work_digest(report: WorkDigestReport) -> str:
    """Format a WorkDigestReport as a clean, scannable Telegram HTML message."""
    date_str = report.generated_at.strftime("%d/%m/%Y %H:%M")
    blocks: list[str] = [
        "\n".join(
            [
                "📋 <b>TỔNG HỢP CÔNG VIỆC</b>",
                f"🗓 {html.escape(date_str)}  •  ⏱ {report.lookback_hours}h qua  •  💬 {report.total_groups} nhóm / {report.total_messages} tin",
                _DIVIDER,
            ]
        )
    ]

    if report.total_messages == 0 and not report.errors:
        blocks.append("✅ Không có tin nhắn mới nào trong các nhóm đang theo dõi.")
        return "\n\n".join(blocks)

    if report.tasks_for_me:
        task_lines: list[str] = []
        for idx, task in enumerate(report.tasks_for_me, start=1):
            badge = "🔴 " if task.priority == "high" else ""
            group_label = html.escape(task.group_title)
            summary = html.escape(task.summary)
            first_line = f"{idx}. {badge}<b>[{group_label}]</b> {summary}"

            meta_parts: list[str] = []
            if task.requester:
                meta_parts.append(f"👤 {html.escape(task.requester)}")
            if task.deadline:
                meta_parts.append(f"⏰ {html.escape(task.deadline)}")
            if task.message_link:
                meta_parts.append(
                    f'<a href="{html.escape(task.message_link, quote=True)}">Xem tin ↗</a>'
                )

            if meta_parts:
                task_lines.append(f"{first_line}\n    <i>{'  •  '.join(meta_parts)}</i>")
            else:
                task_lines.append(first_line)

        blocks.append(
            f"🔥 <b>VIỆC CẦN BẠN XỬ LÝ / ĐƯỢC TAG ({len(report.tasks_for_me)})</b>\n"
            f"<blockquote>" + "\n\n".join(task_lines) + "</blockquote>"
        )
    elif report.total_messages > 0:
        blocks.append("✅ <i>Không có đầu việc mới nào giao trực tiếp cho bạn.</i>")

    if report.group_summaries:
        ordered_groups = sorted(
            report.group_summaries,
            key=lambda g: (not g.action_needed,),
        )
        blocks.append(f"{_DIVIDER}\n📌 <b>CHI TIẾT TỪNG NHÓM ({len(ordered_groups)})</b>")

        for idx, gs in enumerate(ordered_groups, start=1):
            title = html.escape(gs.group_title)
            status_tag = "  •  ⚡ <i>Cần chú ý</i>" if gs.action_needed else ""
            header = f"<b>{idx}. {title}</b>  •  <i>{gs.message_count} tin</i>{status_tag}"
            if gs.highlights:
                body = "\n".join(f"• {html.escape(hl)}" for hl in gs.highlights)
            else:
                body = "• <i>Không có đầu việc nổi bật.</i>"
            blocks.append(f"{header}\n<blockquote>{body}</blockquote>")

    if report.errors:
        err_lines = "\n".join(f"• {html.escape(err)}" for err in report.errors)
        blocks.append(f"⚠️ <b>Cảnh báo khi quét nhóm:</b>\n<blockquote>{err_lines}</blockquote>")

    if not report.used_ai and report.fallback_reason and report.total_messages > 0:
        blocks.append(
            f"<i>ℹ️ Đang dùng chế độ lọc từ khóa dự phòng ({html.escape(report.fallback_reason)}).</i>"
        )

    return "\n\n".join(blocks)


def format_groups_list(
    all_groups: list[TelegramGroupInfo],
    tracked_ids: list[int],
) -> str:
    """Format the list of Telegram groups and highlight which ones are currently tracked."""
    tracked_set = set(tracked_ids)
    tracked_items = [g for g in all_groups if g.group_id in tracked_set]
    other_items = [g for g in all_groups if g.group_id not in tracked_set]

    lines: list[str] = ["📂 <b>DANH SÁCH NHÓM TELEGRAM</b>"]

    lines.append("")
    lines.append(f"✅ <b>Đang theo dõi ({len(tracked_items)}):</b>")
    if tracked_items:
        for g in tracked_items:
            kind = "Kênh" if g.is_channel else "Nhóm"
            lines.append(f"• <b>{html.escape(g.title)}</b> ({kind}) — <code>{g.group_id}</code>")
    else:
        lines.append("<i>Chưa có nhóm nào. Dùng <code>/work_add &lt;group_id&gt;</code> để thêm.</i>")

    if other_items:
        lines.append("")
        shown = other_items[:30]
        lines.append(f"🗂 <b>Các nhóm khác ({len(other_items)}):</b>")
        for g in shown:
            kind = "Kênh" if g.is_channel else "Nhóm"
            lines.append(f"• {html.escape(g.title)} ({kind}) — <code>{g.group_id}</code>")
        if len(other_items) > len(shown):
            lines.append(f"<i>... và {len(other_items) - len(shown)} nhóm nữa.</i>")

    lines.append("")
    lines.append("💡 <i>Thêm nhóm: <code>/work_add &lt;group_id&gt;</code> • Bỏ nhóm: <code>/work_remove &lt;group_id&gt;</code></i>")
    return "\n".join(lines)


def _highlight_snippet(text: str, query: str, max_chars: int = 180) -> str:
    """Create a compact HTML-escaped snippet centered around ``query`` with bold match highlighting."""
    compact = " ".join(text.split())
    clean_query = query.strip()
    if len(compact) > max_chars:
        pos = compact.lower().find(clean_query.lower()) if clean_query else -1
        if pos == -1:
            compact = compact[: max_chars - 3].rstrip() + "..."
        else:
            half = max_chars // 2
            start = max(0, pos - half)
            end = min(len(compact), start + max_chars)
            if end - start < max_chars:
                start = max(0, end - max_chars)
            prefix = "..." if start > 0 else ""
            suffix = "..." if end < len(compact) else ""
            compact = prefix + compact[start:end].strip() + suffix

    escaped = html.escape(compact)
    if not clean_query:
        return escaped
    escaped_query = html.escape(clean_query)
    return re.sub(
        re.escape(escaped_query),
        lambda m: f"<b>{m.group(0)}</b>",
        escaped,
        flags=re.IGNORECASE,
    )


def format_search_results(
    query: str,
    batches: list[GroupBatch],
    tz: ZoneInfo,
    *,
    scope_label: str = "toàn bộ lịch sử",
) -> str:
    """Format multi-group keyword search results into scannable per-group Telegram HTML cards."""
    matched_batches = [b for b in batches if b.messages]
    errors = [b.error for b in batches if b.error]
    total_matches = sum(len(b.messages) for b in matched_batches)

    blocks: list[str] = [
        "\n".join(
            [
                f'🔍 <b>KẾT QUẢ TÌM KIẾM: "{html.escape(query)}"</b>',
                f"💬 {total_matches} kết quả trong {len(matched_batches)}/{len(batches)} nhóm  •  ⏱ {html.escape(scope_label)}",
                _DIVIDER,
            ]
        )
    ]

    if not matched_batches:
        blocks.append(
            f'ℹ️ Không tìm thấy tin nhắn nào khớp với <code>{html.escape(query)}</code> '
            f"trong các nhóm đang theo dõi."
        )
    else:
        for idx, batch in enumerate(matched_batches, start=1):
            title = html.escape(batch.group_title)
            header = f"<b>{idx}. {title}</b>  •  <i>{len(batch.messages)} kết quả</i>"
            item_lines: list[str] = []
            for msg in batch.messages:
                local_ts = (
                    msg.timestamp.astimezone(tz)
                    if msg.timestamp.tzinfo is not None
                    else msg.timestamp
                )
                ts_str = local_ts.strftime("%d/%m %H:%M")
                sender = html.escape(msg.sender_name)
                snippet_html = _highlight_snippet(msg.text, query)
                link_part = (
                    f'  •  <a href="{html.escape(msg.link, quote=True)}">Xem tin ↗</a>'
                    if msg.link
                    else ""
                )
                item_lines.append(
                    f"• <i>{ts_str} • {sender}</i>{link_part}\n  {snippet_html}"
                )
            blocks.append(f"{header}\n<blockquote>" + "\n\n".join(item_lines) + "</blockquote>")

    if errors:
        err_lines = "\n".join(f"• {html.escape(err)}" for err in errors)
        blocks.append(f"⚠️ <b>Cảnh báo khi tìm kiếm:</b>\n<blockquote>{err_lines}</blockquote>")

    return "\n\n".join(blocks)
