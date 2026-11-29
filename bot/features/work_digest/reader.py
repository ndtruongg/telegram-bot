"""Read-only Telethon (MTProto) client for listing groups and fetching recent messages."""

from __future__ import annotations

import asyncio
import concurrent.futures
import logging
from datetime import datetime, timezone
from typing import Any

from bot.features.work_digest.models import (
    GroupBatch,
    GroupMessage,
    TelegramGroupInfo,
    build_message_link,
    detect_mentions_me,
)

logger = logging.getLogger(__name__)


def _run_coro_sync(coro: Any) -> Any:
    """Run an async coroutine from synchronous code, even if an event loop is already running."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


def _format_sender_name(sender: Any) -> str:
    if sender is None:
        return "Ẩn danh"
    first = str(getattr(sender, "first_name", "") or "").strip()
    last = str(getattr(sender, "last_name", "") or "").strip()
    full = " ".join(part for part in (first, last) if part).strip()
    username = str(getattr(sender, "username", "") or "").strip()
    title = str(getattr(sender, "title", "") or "").strip()
    if full and username:
        return f"{full} (@{username})"
    if full:
        return full
    if title:
        return title
    if username:
        return f"@{username}"
    return "Ẩn danh"


class TelethonGroupReader:
    """Strictly read-only Telethon reader using a pre-generated StringSession."""

    def __init__(
        self,
        api_id: int | None,
        api_hash: str,
        session_string: str,
        timeout: int = 20,
    ) -> None:
        self._api_id = api_id
        self._api_hash = (api_hash or "").strip()
        self._session_string = (session_string or "").strip()
        self._timeout = timeout

    @property
    def is_configured(self) -> bool:
        return bool(self._api_id and self._api_hash and self._session_string)

    def _create_client(self) -> Any:
        try:
            from telethon import TelegramClient as TelethonClient
            from telethon.sessions import StringSession
        except ImportError as exc:
            raise RuntimeError(
                "Chưa cài đặt thư viện 'telethon'. Chạy: pip install -r requirements.txt"
            ) from exc

        return TelethonClient(
            StringSession(self._session_string),
            int(self._api_id or 0),
            self._api_hash,
            timeout=self._timeout,
            request_retries=2,
            connection_retries=2,
        )

    def list_groups(self) -> list[TelegramGroupInfo]:
        """Return all groups and channels visible to the user's Telegram account."""
        if not self.is_configured:
            raise RuntimeError(
                "Thiếu cấu hình TELETHON_API_ID, TELETHON_API_HASH hoặc TELETHON_SESSION."
            )
        return _run_coro_sync(self._list_groups_async())

    async def _list_groups_async(self) -> list[TelegramGroupInfo]:
        client = self._create_client()
        await client.connect()
        try:
            if not await client.is_user_authorized():
                raise RuntimeError(
                    "TELETHON_SESSION đã hết hạn hoặc không hợp lệ. "
                    "Hãy chạy lại scripts/telethon_login.py để tạo session mới."
                )
            groups: list[TelegramGroupInfo] = []
            async for dialog in client.iter_dialogs():
                if not (dialog.is_group or dialog.is_channel):
                    continue
                entity = dialog.entity
                username = str(getattr(entity, "username", "") or "").strip()
                is_channel = bool(dialog.is_channel and not dialog.is_group)
                groups.append(
                    TelegramGroupInfo(
                        group_id=int(dialog.id),
                        title=str(dialog.name or f"Group {dialog.id}").strip(),
                        username=username,
                        is_channel=is_channel,
                    )
                )
            return groups
        finally:
            await client.disconnect()

    def fetch_group_messages(
        self,
        group_ids: list[int],
        *,
        since: datetime,
        max_per_group: int = 150,
        my_keywords: tuple[str, ...] = (),
    ) -> tuple[list[GroupBatch], str]:
        """Fetch recent text messages from the specified group IDs (read-only)."""
        if not self.is_configured:
            raise RuntimeError(
                "Thiếu cấu hình TELETHON_API_ID, TELETHON_API_HASH hoặc TELETHON_SESSION."
            )
        return _run_coro_sync(
            self._fetch_group_messages_async(
                group_ids=group_ids,
                since=since,
                max_per_group=max_per_group,
                my_keywords=my_keywords,
            )
        )

    async def _fetch_group_messages_async(
        self,
        *,
        group_ids: list[int],
        since: datetime,
        max_per_group: int,
        my_keywords: tuple[str, ...],
    ) -> tuple[list[GroupBatch], str]:
        since_utc = (
            since.astimezone(timezone.utc)
            if since.tzinfo is not None
            else since.replace(tzinfo=timezone.utc)
        )

        client = self._create_client()
        await client.connect()
        try:
            if not await client.is_user_authorized():
                raise RuntimeError(
                    "TELETHON_SESSION đã hết hạn hoặc không hợp lệ. "
                    "Hãy chạy lại scripts/telethon_login.py để tạo session mới."
                )

            me = await client.get_me()
            my_id = int(getattr(me, "id", 0) or 0)
            my_username = str(getattr(me, "username", "") or "").strip()
            my_display_name = _format_sender_name(me)

            # Warm dialog cache so get_entity resolves private group IDs reliably
            dialog_map: dict[int, tuple[str, str, Any]] = {}
            async for dialog in client.iter_dialogs():
                if dialog.is_group or dialog.is_channel:
                    entity = dialog.entity
                    username = str(getattr(entity, "username", "") or "").strip()
                    dialog_map[int(dialog.id)] = (
                        str(dialog.name or f"Group {dialog.id}").strip(),
                        username,
                        entity,
                    )

            batches: list[GroupBatch] = []
            for gid in group_ids:
                info = dialog_map.get(gid)
                if info is not None:
                    title, username, entity = info
                else:
                    try:
                        entity = await client.get_entity(gid)
                        title = str(getattr(entity, "title", None) or f"Group {gid}").strip()
                        username = str(getattr(entity, "username", "") or "").strip()
                    except Exception as exc:
                        logger.warning("Không thể truy cập nhóm %s: %s", gid, exc)
                        batches.append(
                            GroupBatch(
                                group_id=gid,
                                group_title=f"Group {gid}",
                                messages=(),
                                error=f"Không tìm thấy hoặc không có quyền đọc nhóm {gid}.",
                            )
                        )
                        continue

                try:
                    raw_messages: list[Any] = []
                    async for msg in client.iter_messages(entity, limit=max_per_group):
                        msg_date = getattr(msg, "date", None)
                        if msg_date is None:
                            continue
                        msg_utc = (
                            msg_date.astimezone(timezone.utc)
                            if msg_date.tzinfo is not None
                            else msg_date.replace(tzinfo=timezone.utc)
                        )
                        if msg_utc < since_utc:
                            break
                        raw_messages.append(msg)

                    # Process oldest -> newest so reply context is naturally available
                    raw_messages.reverse()
                    seen_by_id: dict[int, tuple[str, str, int]] = {}
                    collected: list[GroupMessage] = []

                    for msg in raw_messages:
                        text = str(getattr(msg, "message", "") or "").strip()
                        if not text:
                            continue
                        sender = await msg.get_sender()
                        if bool(getattr(sender, "bot", False)):
                            continue
                        sender_id = int(getattr(sender, "id", 0) or 0)
                        sender_name = _format_sender_name(sender)

                        reply_to_id = getattr(msg, "reply_to_msg_id", None)
                        reply_sender = ""
                        reply_snippet = ""
                        is_reply_to_me = False
                        if isinstance(reply_to_id, int) and reply_to_id in seen_by_id:
                            r_sender, r_text, r_sender_id = seen_by_id[reply_to_id]
                            reply_sender = r_sender
                            reply_snippet = r_text[:100]
                            is_reply_to_me = my_id > 0 and r_sender_id == my_id

                        is_self = my_id > 0 and sender_id == my_id
                        mentions_me = (
                            False
                            if is_self
                            else detect_mentions_me(
                                text,
                                my_username=my_username,
                                my_keywords=my_keywords,
                                is_reply_to_me=is_reply_to_me,
                            )
                        )

                        msg_id = int(getattr(msg, "id", 0) or 0)
                        seen_by_id[msg_id] = (sender_name, text, sender_id)

                        msg_date = getattr(msg, "date", datetime.now(timezone.utc))
                        collected.append(
                            GroupMessage(
                                group_id=gid,
                                group_title=title,
                                message_id=msg_id,
                                sender_name=sender_name,
                                timestamp=msg_date,
                                text=text,
                                mentions_me=mentions_me,
                                reply_to_sender=reply_sender,
                                reply_to_snippet=reply_snippet,
                                link=build_message_link(gid, msg_id, username=username),
                            )
                        )

                    batches.append(
                        GroupBatch(
                            group_id=gid,
                            group_title=title,
                            messages=tuple(collected),
                        )
                    )
                except Exception as exc:
                    logger.exception("Lỗi đọc tin nhắn từ nhóm '%s' (%s)", title, gid)
                    batches.append(
                        GroupBatch(
                            group_id=gid,
                            group_title=title,
                            messages=(),
                            error=f"Lỗi đọc nhóm {title}: {exc}",
                        )
                    )

            return batches, my_display_name
        finally:
            await client.disconnect()

    def search_group_messages(
        self,
        group_ids: list[int],
        query: str,
        *,
        limit_per_group: int = 8,
        since: datetime | None = None,
    ) -> list[GroupBatch]:
        """Search messages across specified groups using Telegram server-side search (read-only)."""
        if not self.is_configured:
            raise RuntimeError(
                "Thiếu cấu hình TELETHON_API_ID, TELETHON_API_HASH hoặc TELETHON_SESSION."
            )
        clean_query = (query or "").strip()
        if not clean_query:
            return []
        return _run_coro_sync(
            self._search_group_messages_async(
                group_ids=group_ids,
                query=clean_query,
                limit_per_group=max(1, min(30, limit_per_group)),
                since=since,
            )
        )

    async def _search_group_messages_async(
        self,
        *,
        group_ids: list[int],
        query: str,
        limit_per_group: int,
        since: datetime | None,
    ) -> list[GroupBatch]:
        since_utc: datetime | None = None
        if since is not None:
            since_utc = (
                since.astimezone(timezone.utc)
                if since.tzinfo is not None
                else since.replace(tzinfo=timezone.utc)
            )

        client = self._create_client()
        await client.connect()
        try:
            if not await client.is_user_authorized():
                raise RuntimeError(
                    "TELETHON_SESSION đã hết hạn hoặc không hợp lệ. "
                    "Hãy chạy lại scripts/telethon_login.py để tạo session mới."
                )

            dialog_map: dict[int, tuple[str, str, Any]] = {}
            async for dialog in client.iter_dialogs():
                if dialog.is_group or dialog.is_channel:
                    entity = dialog.entity
                    username = str(getattr(entity, "username", "") or "").strip()
                    dialog_map[int(dialog.id)] = (
                        str(dialog.name or f"Group {dialog.id}").strip(),
                        username,
                        entity,
                    )

            batches: list[GroupBatch] = []
            for gid in group_ids:
                info = dialog_map.get(gid)
                if info is not None:
                    title, username, entity = info
                else:
                    try:
                        entity = await client.get_entity(gid)
                        title = str(getattr(entity, "title", None) or f"Group {gid}").strip()
                        username = str(getattr(entity, "username", "") or "").strip()
                    except Exception as exc:
                        logger.warning("Không thể truy cập nhóm %s khi tìm kiếm: %s", gid, exc)
                        batches.append(
                            GroupBatch(
                                group_id=gid,
                                group_title=f"Group {gid}",
                                messages=(),
                                error=f"Không tìm thấy hoặc không có quyền đọc nhóm {gid}.",
                            )
                        )
                        continue

                try:
                    collected: list[GroupMessage] = []
                    async for msg in client.iter_messages(
                        entity,
                        search=query,
                        limit=limit_per_group * 2,
                    ):
                        msg_date = getattr(msg, "date", None)
                        if msg_date is not None and since_utc is not None:
                            msg_utc = (
                                msg_date.astimezone(timezone.utc)
                                if msg_date.tzinfo is not None
                                else msg_date.replace(tzinfo=timezone.utc)
                            )
                            if msg_utc < since_utc:
                                break
                        text = str(getattr(msg, "message", "") or "").strip()
                        if not text:
                            continue
                        sender = await msg.get_sender()
                        if bool(getattr(sender, "bot", False)):
                            continue
                        msg_id = int(getattr(msg, "id", 0) or 0)
                        collected.append(
                            GroupMessage(
                                group_id=gid,
                                group_title=title,
                                message_id=msg_id,
                                sender_name=_format_sender_name(sender),
                                timestamp=msg_date or datetime.now(timezone.utc),
                                text=text,
                                link=build_message_link(gid, msg_id, username=username),
                            )
                        )
                        if len(collected) >= limit_per_group:
                            break

                    batches.append(
                        GroupBatch(
                            group_id=gid,
                            group_title=title,
                            messages=tuple(collected),
                        )
                    )
                except Exception as exc:
                    logger.exception("Lỗi tìm kiếm trong nhóm '%s' (%s)", title, gid)
                    batches.append(
                        GroupBatch(
                            group_id=gid,
                            group_title=title,
                            messages=(),
                            error=f"Lỗi tìm kiếm trong nhóm {title}: {exc}",
                        )
                    )

            return batches
        finally:
            await client.disconnect()
