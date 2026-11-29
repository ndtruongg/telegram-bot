"""Multi-group Work Digest feature using read-only Telethon + Gemini AI."""

from __future__ import annotations

import html
import logging
import re
from datetime import datetime, timedelta
from typing import Any, Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from bot.config import WorkDigestConfig
from bot.core.commands import CommandContext, CommandRouter
from bot.core.feature import BaseFeature
from bot.core.github_vars import GitHubVariablesClient
from bot.core.state import StateStore
from bot.core.telegram_client import TelegramClient
from bot.features.work_digest.formatter import (
    format_groups_list,
    format_search_results,
    format_work_digest,
)
from bot.features.work_digest.models import GroupBatch, TelegramGroupInfo, WorkDigestReport
from bot.features.work_digest.reader import TelethonGroupReader
from bot.features.work_digest.summarizer import summarize_work_batches

logger = logging.getLogger(__name__)

_HOURS_RE = re.compile(r"^(\d{1,3})\s*(?:h|giờ|gio|hour|hours)?$", re.IGNORECASE)
_SEARCH_WINDOW_RE = re.compile(r"^(\d{1,3})\s*(d|ngày|ngay|h|giờ|gio)$", re.IGNORECASE)


class WorkDigestFeature(BaseFeature):
    """Reads tracked Telegram groups (read-only) and sends an AI work digest to the owner."""

    _GITHUB_VAR_GROUPS = "WORK_GROUP_IDS"
    _STATE_KEY_GROUPS = "tracked_group_ids"
    _STATE_KEY_LAST_SLOT = "last_sent_slot"

    def __init__(
        self,
        telegram: TelegramClient,
        config: WorkDigestConfig,
        state_store: StateStore | None = None,
        github_vars: GitHubVariablesClient | None = None,
        reader: TelethonGroupReader | None = None,
        summarizer: Callable[..., WorkDigestReport] | None = None,
        now_provider: Callable[[ZoneInfo], datetime] | None = None,
    ) -> None:
        super().__init__(telegram)
        self._config = config
        self._state_store = state_store
        self._github_vars = github_vars
        self._reader = reader or TelethonGroupReader(
            api_id=config.telethon_api_id,
            api_hash=config.telethon_api_hash,
            session_string=config.telethon_session,
        )
        self._summarizer = summarizer or summarize_work_batches
        self._now_provider = now_provider or (lambda tz: datetime.now(tz))
        self._tracked_group_ids: list[int] = self._load_initial_group_ids()
        self._last_sent_slot: str | None = self._load_last_sent_slot()

    @property
    def name(self) -> str:
        return "work_digest"

    @property
    def interval_seconds(self) -> int:
        return self._config.check_interval

    def _get_timezone(self) -> ZoneInfo:
        try:
            return ZoneInfo(self._config.timezone)
        except ZoneInfoNotFoundError:
            logger.warning(
                "Múi giờ '%s' không hợp lệ, dùng mặc định Asia/Ho_Chi_Minh.",
                self._config.timezone,
            )
            return ZoneInfo("Asia/Ho_Chi_Minh")

    @staticmethod
    def _parse_group_ids_csv(raw: str) -> list[int]:
        ids: list[int] = []
        seen: set[int] = set()
        for part in (raw or "").split(","):
            cleaned = part.strip()
            if not cleaned:
                continue
            try:
                val = int(cleaned)
            except ValueError:
                continue
            if val not in seen:
                seen.add(val)
                ids.append(val)
        return ids

    def _load_initial_group_ids(self) -> list[int]:
        if self._state_store is not None:
            saved = self._state_store.get(self.name, self._STATE_KEY_GROUPS)
            if isinstance(saved, list) and saved:
                parsed: list[int] = []
                for item in saved:
                    try:
                        val = int(item)
                    except (TypeError, ValueError):
                        continue
                    if val not in parsed:
                        parsed.append(val)
                if parsed:
                    return parsed
        return list(self._config.group_ids)

    def _load_last_sent_slot(self) -> str | None:
        if self._state_store is None:
            return None
        val = self._state_store.get(self.name, self._STATE_KEY_LAST_SLOT)
        return str(val) if isinstance(val, str) and val.strip() else None

    def get_tracked_group_ids(self, *, refresh_from_github: bool = False) -> list[int]:
        """Return tracked group IDs, optionally syncing from GitHub Variables."""
        if refresh_from_github and self._github_vars is not None:
            raw = self._github_vars.get_variable(self._GITHUB_VAR_GROUPS)
            if raw is not None:
                self._tracked_group_ids = self._parse_group_ids_csv(raw)
        return list(self._tracked_group_ids)

    def _persist_group_ids(self, group_ids: list[int]) -> tuple[bool, str]:
        self._tracked_group_ids = list(group_ids)
        csv_val = ",".join(str(gid) for gid in group_ids)

        saved_remote = False
        if self._github_vars is not None:
            saved_remote = self._github_vars.set_variable(self._GITHUB_VAR_GROUPS, csv_val)

        if self._state_store is not None:
            self._state_store.set(self.name, self._STATE_KEY_GROUPS, list(group_ids))

        if self._github_vars is not None and not saved_remote:
            return (
                False,
                "Đã cập nhật cục bộ nhưng không thể đồng bộ WORK_GROUP_IDS lên GitHub Variables.",
            )
        return True, ""

    def _due_slot_key(self, now: datetime) -> str | None:
        if self._config.weekdays_only and now.weekday() >= 5:
            return None
        today_str = now.date().isoformat()
        due_slots: list[str] = []
        for hour, minute in self._config.send_times:
            if (now.hour, now.minute) >= (hour, minute):
                due_slots.append(f"{today_str} {hour:02d}:{minute:02d}")
        if not due_slots:
            return None
        latest_slot = due_slots[-1]
        if self._last_sent_slot == latest_slot:
            return None
        return latest_slot

    def _not_configured_message(self) -> str:
        return (
            "⚙️ <b>Chưa cấu hình Telethon cho tổng hợp công việc đa nhóm.</b>\n"
            "Hãy chạy <code>python scripts/telethon_login.py</code> trên máy cá nhân để lấy "
            "<code>TELETHON_SESSION</code>, rồi cấu hình:\n"
            "• <code>TELETHON_API_ID</code>\n"
            "• <code>TELETHON_API_HASH</code>\n"
            "• <code>TELETHON_SESSION</code>"
        )

    def _build_digest_message(
        self,
        *,
        lookback_hours: int | None = None,
        group_filter: str = "",
        refresh_from_github: bool = False,
    ) -> tuple[str, bool]:
        """Fetch messages, run summarizer, and return ``(html_message, had_content_or_ok)``."""
        if not self._reader.is_configured:
            return self._not_configured_message(), False

        group_ids = self.get_tracked_group_ids(refresh_from_github=refresh_from_github)
        if not group_ids:
            return (
                "📂 <b>Chưa có nhóm công việc nào được theo dõi.</b>\n"
                "Gõ <code>/work_groups</code> để xem danh sách nhóm và dùng "
                "<code>/work_add &lt;group_id&gt;</code> để thêm nhóm bạn muốn tổng hợp."
            ), False

        hours = max(1, min(168, lookback_hours or self._config.lookback_hours))
        tz = self._get_timezone()
        now = self._now_provider(tz)
        since = now - timedelta(hours=hours)

        batches, my_display_name = self._reader.fetch_group_messages(
            group_ids=group_ids,
            since=since,
            max_per_group=self._config.max_messages_per_group,
            my_keywords=self._config.my_keywords,
        )

        clean_filter = group_filter.strip().lower()
        if clean_filter:
            filtered = [
                b for b in batches if clean_filter in b.group_title.lower() or clean_filter == str(b.group_id)
            ]
            if not filtered:
                available = ", ".join(html.escape(b.group_title) for b in batches)
                return (
                    f"❓ Không tìm thấy nhóm khớp với <code>{html.escape(group_filter)}</code> "
                    f"trong danh sách đang theo dõi.\nNhóm hiện có: {available}"
                ), False
            batches = filtered

        report = self._summarizer(
            batches,
            generated_at=now,
            lookback_hours=hours,
            tz=tz,
            my_display_name=my_display_name,
            my_keywords=self._config.my_keywords,
            api_key=self._config.gemini_api_key,
            model=self._config.gemini_model,
        )
        return format_work_digest(report), True

    def execute(self) -> None:
        if not self._reader.is_configured:
            logger.info("Bỏ qua work_digest: chưa cấu hình TELETHON_API_ID / API_HASH / SESSION.")
            return

        group_ids = self.get_tracked_group_ids(refresh_from_github=True)
        if not group_ids:
            logger.info("Bỏ qua work_digest: chưa cấu hình WORK_GROUP_IDS.")
            return

        tz = self._get_timezone()
        now = self._now_provider(tz)
        slot_key = self._due_slot_key(now)
        if slot_key is None:
            logger.debug("Chưa đến giờ gửi tổng hợp công việc hoặc đã gửi slot hiện tại.")
            return

        message, ok = self._build_digest_message(refresh_from_github=False)
        if not ok:
            logger.warning("Không tạo được bản tổng hợp công việc tự động.")
            return

        sent = self.telegram.send_message(message, disable_web_page_preview=True)
        if sent:
            self._last_sent_slot = slot_key
            if self._state_store is not None:
                self._state_store.set(self.name, self._STATE_KEY_LAST_SLOT, slot_key)

    def register_commands(self, router: CommandRouter) -> None:
        router.register(
            command="work",
            description="Tổng hợp công việc từ các nhóm Telegram đang theo dõi",
            usage="/work [24h | tên nhóm]",
            handler=self._handle_work_command,
        )
        router.register(
            command="work_groups",
            description="Xem danh sách nhóm Telegram & trạng thái theo dõi",
            usage="/work_groups",
            handler=self._handle_work_groups_command,
        )
        router.register(
            command="work_add",
            description="Thêm nhóm vào danh sách tổng hợp công việc",
            usage="/work_add <group_id>",
            handler=self._handle_work_add_command,
        )
        router.register(
            command="work_remove",
            description="Bỏ nhóm khỏi danh sách tổng hợp công việc",
            usage="/work_remove <group_id>",
            handler=self._handle_work_remove_command,
        )
        router.register(
            command="work_search",
            description="Tìm kiếm tin nhắn theo từ khóa trong các nhóm công việc",
            usage="/work_search [7d] <từ khóa>",
            handler=self._handle_work_search_command,
        )

    def _parse_work_args(self, raw_args: str) -> tuple[int | None, str]:
        """Parse optional ``<hours>h`` and/or group name filter from `/work` arguments."""
        tokens = raw_args.strip().split()
        if not tokens:
            return None, ""
        match = _HOURS_RE.match(tokens[0])
        if match:
            hours = int(match.group(1))
            rest = " ".join(tokens[1:]).strip()
            return hours, rest
        return None, raw_args.strip()

    def _handle_work_command(self, ctx: CommandContext) -> str:
        hours, group_filter = self._parse_work_args(ctx.args)
        try:
            message, _ = self._build_digest_message(
                lookback_hours=hours,
                group_filter=group_filter,
                refresh_from_github=True,
            )
            return message
        except Exception as exc:
            logger.exception("Lỗi khi chạy lệnh /work.")
            return f"⚠️ Không thể tổng hợp công việc lúc này: {html.escape(str(exc))}"

    def _handle_work_groups_command(self, _ctx: CommandContext) -> str:
        if not self._reader.is_configured:
            return self._not_configured_message()
        try:
            all_groups: list[TelegramGroupInfo] = self._reader.list_groups()
            tracked = self.get_tracked_group_ids(refresh_from_github=True)
            return format_groups_list(all_groups, tracked)
        except Exception as exc:
            logger.exception("Lỗi khi lấy danh sách nhóm /work_groups.")
            return f"⚠️ Không thể tải danh sách nhóm Telegram: {html.escape(str(exc))}"

    def _handle_work_add_command(self, ctx: CommandContext) -> str:
        raw = ctx.args.strip()
        if not raw:
            return (
                "❓ Thiếu ID nhóm.\n"
                "Cách dùng: <code>/work_add -1001234567890</code>\n"
                "Gõ <code>/work_groups</code> để xem ID các nhóm bạn đang tham gia."
            )
        new_ids = self._parse_group_ids_csv(re.sub(r"[\s,]+", ",", raw))
        if not new_ids:
            return "❓ ID nhóm không hợp lệ (phải là số nguyên, ví dụ <code>-1001234567890</code>)."

        current = self.get_tracked_group_ids(refresh_from_github=True)
        added: list[int] = []
        for gid in new_ids:
            if gid not in current:
                current.append(gid)
                added.append(gid)

        if not added:
            return "ℹ️ Các nhóm này đã có sẵn trong danh sách theo dõi."

        ok, warn = self._persist_group_ids(current)
        added_str = ", ".join(f"<code>{gid}</code>" for gid in added)
        reply = f"✅ Đã thêm nhóm {added_str} vào danh sách tổng hợp (tổng: {len(current)} nhóm)."
        if not ok and warn:
            reply += f"\n⚠️ {html.escape(warn)}"
        return reply

    def _handle_work_remove_command(self, ctx: CommandContext) -> str:
        raw = ctx.args.strip()
        if not raw:
            return "❓ Thiếu ID nhóm. Cách dùng: <code>/work_remove -1001234567890</code>"
        target_ids = set(self._parse_group_ids_csv(re.sub(r"[\s,]+", ",", raw)))
        if not target_ids:
            return "❓ ID nhóm không hợp lệ."

        current = self.get_tracked_group_ids(refresh_from_github=True)
        remaining = [gid for gid in current if gid not in target_ids]
        removed = [gid for gid in current if gid in target_ids]

        if not removed:
            return "ℹ️ Không tìm thấy ID nhóm này trong danh sách đang theo dõi."

        ok, warn = self._persist_group_ids(remaining)
        removed_str = ", ".join(f"<code>{gid}</code>" for gid in removed)
        reply = f"🗑️ Đã bỏ theo dõi nhóm {removed_str} (còn lại: {len(remaining)} nhóm)."
        if not ok and warn:
            reply += f"\n⚠️ {html.escape(warn)}"
        return reply

    def _parse_search_args(self, raw_args: str) -> tuple[timedelta | None, str, str]:
        """Parse optional leading window (e.g. ``7d``, ``48h``) and keyword query."""
        tokens = raw_args.strip().split()
        if not tokens:
            return None, "", "toàn bộ lịch sử"
        if len(tokens) >= 2:
            match = _SEARCH_WINDOW_RE.match(tokens[0])
            if match:
                amount = max(1, min(365, int(match.group(1))))
                unit = match.group(2).lower()
                query = " ".join(tokens[1:]).strip()
                if unit in {"h", "giờ", "gio"}:
                    return timedelta(hours=amount), query, f"{amount}h qua"
                return timedelta(days=amount), query, f"{amount} ngày qua"
        return None, raw_args.strip(), "toàn bộ lịch sử"

    def _handle_work_search_command(self, ctx: CommandContext) -> str:
        if not self._reader.is_configured:
            return self._not_configured_message()

        window, query, scope_label = self._parse_search_args(ctx.args)
        if not query:
            return (
                "❓ Thiếu từ khóa tìm kiếm.\n"
                "Cách dùng:\n"
                "• <code>/work_search TS-6535</code> — tìm trong toàn bộ lịch sử các nhóm\n"
                "• <code>/work_search 7d golive</code> — chỉ tìm trong 7 ngày gần nhất"
            )

        group_ids = self.get_tracked_group_ids(refresh_from_github=True)
        if not group_ids:
            return (
                "📂 <b>Chưa có nhóm công việc nào được theo dõi.</b>\n"
                "Gõ <code>/work_groups</code> và dùng <code>/work_add &lt;group_id&gt;</code> trước."
            )

        tz = self._get_timezone()
        since = (self._now_provider(tz) - window) if window is not None else None
        try:
            batches = self._reader.search_group_messages(
                group_ids=group_ids,
                query=query,
                limit_per_group=8,
                since=since,
            )
            return format_search_results(query, batches, tz, scope_label=scope_label)
        except Exception as exc:
            logger.exception("Lỗi khi tìm kiếm /work_search '%s'.", query)
            return f"⚠️ Không thể tìm kiếm lúc này: {html.escape(str(exc))}"
