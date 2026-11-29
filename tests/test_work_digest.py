"""Unit tests for the multi-group Work Digest feature (Telethon + Gemini AI)."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

from bot.config import WorkDigestConfig
from bot.core.commands import CommandRouter
from bot.core.state import StateStore
from bot.features.ai_chat.tools import BotToolDispatcher
from bot.features.work_digest.feature import WorkDigestFeature
from bot.features.work_digest.formatter import (
    format_groups_list,
    format_search_results,
    format_work_digest,
)
from bot.features.work_digest.models import (
    GroupBatch,
    GroupMessage,
    TelegramGroupInfo,
    build_message_link,
    detect_mentions_me,
)
from bot.features.work_digest.summarizer import summarize_work_batches

VN_TZ = ZoneInfo("Asia/Ho_Chi_Minh")


class FakeReader:
    """In-memory mock replacement for TelethonGroupReader."""

    def __init__(
        self,
        *,
        configured: bool = True,
        groups: list[TelegramGroupInfo] | None = None,
        batches: list[GroupBatch] | None = None,
        my_display_name: str = "Truong (@truongdev)",
    ) -> None:
        self._configured = configured
        self._groups = groups or []
        self._batches = batches or []
        self._my_display_name = my_display_name
        self.fetch_calls: list[dict] = []
        self.search_calls: list[dict] = []

    @property
    def is_configured(self) -> bool:
        return self._configured

    def list_groups(self) -> list[TelegramGroupInfo]:
        return list(self._groups)

    def fetch_group_messages(
        self,
        group_ids: list[int],
        *,
        since: datetime,
        max_per_group: int = 150,
        my_keywords: tuple[str, ...] = (),
    ) -> tuple[list[GroupBatch], str]:
        self.fetch_calls.append(
            {
                "group_ids": list(group_ids),
                "since": since,
                "max_per_group": max_per_group,
                "my_keywords": my_keywords,
            }
        )
        selected = [b for b in self._batches if b.group_id in set(group_ids)]
        return selected, self._my_display_name

    def search_group_messages(
        self,
        group_ids: list[int],
        query: str,
        *,
        limit_per_group: int = 8,
        since: datetime | None = None,
    ) -> list[GroupBatch]:
        self.search_calls.append(
            {
                "group_ids": list(group_ids),
                "query": query,
                "limit_per_group": limit_per_group,
                "since": since,
            }
        )
        q = query.lower()
        results: list[GroupBatch] = []
        for batch in self._batches:
            if batch.group_id not in set(group_ids):
                continue
            matched = tuple(m for m in batch.messages if q in m.text.lower())[:limit_per_group]
            results.append(
                GroupBatch(
                    group_id=batch.group_id,
                    group_title=batch.group_title,
                    messages=matched,
                )
            )
        return results


class FakeResponse:
    def __init__(self, status_code: int, body: dict | str) -> None:
        self.status_code = status_code
        self._body = body
        self.text = json.dumps(body) if isinstance(body, dict) else body

    def json(self) -> dict:
        if isinstance(self._body, dict):
            return self._body
        return json.loads(self._body)


class WorkDigestModelsTests(unittest.TestCase):
    def test_build_message_link_supergroup_and_username(self) -> None:
        self.assertEqual(
            build_message_link(-1001234567890, 42),
            "https://t.me/c/1234567890/42",
        )
        self.assertEqual(
            build_message_link(-1001234567890, 42, username="@myteam"),
            "https://t.me/myteam/42",
        )
        self.assertEqual(build_message_link(-987654, 42), "")

    def test_detect_mentions_me(self) -> None:
        self.assertTrue(
            detect_mentions_me("Nhờ @truongdev review PR giúp nhé", my_username="truongdev")
        )
        self.assertTrue(
            detect_mentions_me("Anh Trường check giùm API này", my_keywords=("Trường", "Truong"))
        )
        self.assertTrue(detect_mentions_me("Ok nhé", is_reply_to_me=True))
        self.assertFalse(
            detect_mentions_me("Hôm nay đi ăn phở không mọi người", my_username="truongdev", my_keywords=("Trường",))
        )


class WorkDigestSummarizerTests(unittest.TestCase):
    def _sample_batches(self) -> list[GroupBatch]:
        ts = datetime(2026, 11, 29, 10, 30, tzinfo=timezone.utc)
        return [
            GroupBatch(
                group_id=-100111,
                group_title="Team Backend",
                messages=(
                    GroupMessage(
                        group_id=-100111,
                        group_title="Team Backend",
                        message_id=101,
                        sender_name="Minh",
                        timestamp=ts,
                        text="@truongdev review PR #420 phần auth trước 17:00 hôm nay nhé",
                        mentions_me=True,
                        link="https://t.me/c/111/101",
                    ),
                    GroupMessage(
                        group_id=-100111,
                        group_title="Team Backend",
                        message_id=102,
                        sender_name="Lan",
                        timestamp=ts,
                        text="Chốt dời lịch release sang thứ 4 tuần sau",
                        mentions_me=False,
                        link="https://t.me/c/111/102",
                    ),
                ),
            )
        ]

    def test_summarize_with_gemini_success_attaches_verified_link(self) -> None:
        ai_json = {
            "tasks_for_me": [
                {
                    "group_title": "Team Backend",
                    "summary": "Review PR #420 phần auth",
                    "requester": "Minh",
                    "deadline": "17:00 hôm nay",
                    "priority": "high",
                    "message_index": 1,
                }
            ],
            "group_summaries": [
                {
                    "group_title": "Team Backend",
                    "highlights": ["Dời lịch release sang thứ 4 tuần sau."],
                    "action_needed": True,
                }
            ],
        }
        mock_session = MagicMock()
        mock_session.post.return_value = FakeResponse(
            200,
            {"candidates": [{"content": {"parts": [{"text": json.dumps(ai_json)}]}}]},
        )

        report = summarize_work_batches(
            self._sample_batches(),
            generated_at=datetime(2026, 11, 29, 17, 30, tzinfo=VN_TZ),
            lookback_hours=24,
            tz=VN_TZ,
            my_display_name="Truong (@truongdev)",
            api_key="fake-key",
            session=mock_session,
        )

        self.assertTrue(report.used_ai)
        self.assertEqual(len(report.tasks_for_me), 1)
        self.assertEqual(report.tasks_for_me[0].message_link, "https://t.me/c/111/101")
        self.assertEqual(report.tasks_for_me[0].deadline, "17:00 hôm nay")
        rendered = format_work_digest(report)
        self.assertIn("TỔNG HỢP CÔNG VIỆC", rendered)
        self.assertIn("https://t.me/c/111/101", rendered)
        self.assertIn("Review PR #420", rendered)

    def test_summarize_fallback_without_api_key(self) -> None:
        report = summarize_work_batches(
            self._sample_batches(),
            generated_at=datetime(2026, 11, 29, 17, 30, tzinfo=VN_TZ),
            lookback_hours=24,
            tz=VN_TZ,
            api_key="",
        )
        self.assertFalse(report.used_ai)
        self.assertEqual(len(report.tasks_for_me), 1)
        self.assertIn("review PR #420", report.tasks_for_me[0].summary)


class WorkDigestFeatureTests(unittest.TestCase):
    def _make_feature(
        self,
        *,
        reader: FakeReader,
        group_ids: tuple[int, ...] = (-100111,),
        send_times: tuple[tuple[int, int], ...] = ((17, 30),),
        weekdays_only: bool = False,
        now_dt: datetime | None = None,
        github_vars: MagicMock | None = None,
        state_store: StateStore | None = None,
    ) -> tuple[WorkDigestFeature, MagicMock]:
        telegram = MagicMock()
        telegram.send_message.return_value = True
        cfg = WorkDigestConfig(
            enabled=True,
            telethon_api_id=12345,
            telethon_api_hash="hash",
            telethon_session="session",
            group_ids=group_ids,
            send_times=send_times,
            weekdays_only=weekdays_only,
            lookback_hours=24,
            gemini_api_key="",
        )
        fixed_now = now_dt or datetime(2026, 11, 29, 17, 35, tzinfo=VN_TZ)
        feature = WorkDigestFeature(
            telegram=telegram,
            config=cfg,
            state_store=state_store,
            github_vars=github_vars,
            reader=reader,
            now_provider=lambda _tz: fixed_now,
        )
        return feature, telegram

    def test_execute_sends_once_at_end_of_day_and_deduplicates(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            state = StateStore(Path(tmpdir) / "state.json")
            ts = datetime(2026, 11, 29, 9, 0, tzinfo=timezone.utc)
            reader = FakeReader(
                batches=[
                    GroupBatch(
                        group_id=-100111,
                        group_title="Team Backend",
                        messages=(
                            GroupMessage(
                                group_id=-100111,
                                group_title="Team Backend",
                                message_id=10,
                                sender_name="Minh",
                                timestamp=ts,
                                text="@truongdev fix bug login gấp",
                                mentions_me=True,
                                link="https://t.me/c/111/10",
                            ),
                        ),
                    )
                ]
            )
            feature, telegram = self._make_feature(
                reader=reader,
                state_store=state,
                now_dt=datetime(2026, 11, 29, 17, 35, tzinfo=VN_TZ),
            )
            feature.execute()
            self.assertEqual(telegram.send_message.call_count, 1)

            # Running again in same slot should not send duplicate
            feature.execute()
            self.assertEqual(telegram.send_message.call_count, 1)

    def test_execute_skips_before_send_time_and_on_weekend_when_weekdays_only(self) -> None:
        reader = FakeReader(batches=[])
        # 16:00 < 17:30 -> skip
        feature_early, telegram_early = self._make_feature(
            reader=reader,
            now_dt=datetime(2026, 11, 27, 16, 0, tzinfo=VN_TZ),
        )
        feature_early.execute()
        telegram_early.send_message.assert_not_called()

        # 2026-11-29 is Sunday -> skip if weekdays_only=True
        feature_wknd, telegram_wknd = self._make_feature(
            reader=reader,
            weekdays_only=True,
            now_dt=datetime(2026, 11, 29, 18, 0, tzinfo=VN_TZ),
        )
        feature_wknd.execute()
        telegram_wknd.send_message.assert_not_called()

    def test_commands_work_groups_add_remove_and_ai_tool(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            state = StateStore(Path(tmpdir) / "state.json")
            gh = MagicMock()
            gh.get_variable.return_value = None
            gh.set_variable.return_value = True

            ts = datetime(2026, 11, 29, 9, 0, tzinfo=timezone.utc)
            reader = FakeReader(
                groups=[
                    TelegramGroupInfo(group_id=-100111, title="Team Backend"),
                    TelegramGroupInfo(group_id=-100222, title="Dự án ABC"),
                ],
                batches=[
                    GroupBatch(
                        group_id=-100111,
                        group_title="Team Backend",
                        messages=(
                            GroupMessage(
                                group_id=-100111,
                                group_title="Team Backend",
                                message_id=55,
                                sender_name="Minh",
                                timestamp=ts,
                                text="@truongdev check deploy staging",
                                mentions_me=True,
                                link="https://t.me/c/111/55",
                            ),
                        ),
                    )
                ],
            )
            feature, _ = self._make_feature(
                reader=reader,
                group_ids=(-100111,),
                state_store=state,
                github_vars=gh,
            )
            router = CommandRouter()
            feature.register_commands(router)

            # /work_groups
            groups_out = router.invoke_command("work_groups", chat_id="1") or ""
            self.assertIn("Team Backend", groups_out)
            self.assertIn("Dự án ABC", groups_out)

            # /work_add
            add_out = router.invoke_command("work_add", args="-100222", chat_id="1") or ""
            self.assertIn("Đã thêm nhóm", add_out)
            self.assertEqual(feature.get_tracked_group_ids(), [-100111, -100222])
            gh.set_variable.assert_called_with("WORK_GROUP_IDS", "-100111,-100222")

            # /work_remove
            rem_out = router.invoke_command("work_remove", args="-100222", chat_id="1") or ""
            self.assertIn("Đã bỏ theo dõi", rem_out)
            self.assertEqual(feature.get_tracked_group_ids(), [-100111])

            # /work 12h Backend
            work_out = router.invoke_command("work", args="12h Backend", chat_id="1") or ""
            self.assertIn("Team Backend", work_out)
            self.assertIn("check deploy staging", work_out)

            # AI Chat Tool Dispatcher integration
            dispatcher = BotToolDispatcher(router, chat_id="1")
            ai_result = dispatcher.execute("get_work_digest", {"hours": 12, "group": "Backend"})
            self.assertIn("Team Backend", ai_result)
            self.assertIn("check deploy staging", ai_result)

            ai_groups = dispatcher.execute("list_work_groups", {})
            self.assertIn("Dự án ABC", ai_groups)

    def test_format_groups_list_empty_tracked(self) -> None:
        text = format_groups_list(
            [TelegramGroupInfo(group_id=-100333, title="Nhóm Sales")],
            tracked_ids=[],
        )
        self.assertIn("Chưa có nhóm nào", text)
        self.assertIn("-100333", text)

    def test_work_search_command_and_ai_tool(self) -> None:
        ts = datetime(2026, 11, 29, 9, 0, tzinfo=timezone.utc)
        reader = FakeReader(
            batches=[
                GroupBatch(
                    group_id=-100111,
                    group_title="[VUIHOC] Dev Team ONLY",
                    messages=(
                        GroupMessage(
                            group_id=-100111,
                            group_title="[VUIHOC] Dev Team ONLY",
                            message_id=77,
                            sender_name="Minh",
                            timestamp=ts,
                            text="Đã golive ticket TS-6535 thành công",
                            link="https://t.me/c/111/77",
                        ),
                        GroupMessage(
                            group_id=-100111,
                            group_title="[VUIHOC] Dev Team ONLY",
                            message_id=78,
                            sender_name="Lan",
                            timestamp=ts,
                            text="Hôm nay ăn gì mọi người",
                            link="https://t.me/c/111/78",
                        ),
                    ),
                )
            ]
        )
        feature, _ = self._make_feature(reader=reader, group_ids=(-100111,))
        router = CommandRouter()
        feature.register_commands(router)

        # Full-history search
        out = router.invoke_command("work_search", args="TS-6535", chat_id="1") or ""
        self.assertIn("<b>TS-6535</b>", out)
        self.assertIn("https://t.me/c/111/77", out)
        self.assertIn("toàn bộ lịch sử", out)
        self.assertIsNone(reader.search_calls[-1]["since"])

        # Windowed search (7d)
        out_7d = router.invoke_command("work_search", args="7d golive", chat_id="1") or ""
        self.assertIn("7 ngày qua", out_7d)
        self.assertIsNotNone(reader.search_calls[-1]["since"])

        # No-match search
        empty_out = router.invoke_command("work_search", args="khongtontai", chat_id="1") or ""
        self.assertIn("Không tìm thấy tin nhắn nào", empty_out)

        # AI Chat tool integration
        dispatcher = BotToolDispatcher(router, chat_id="1")
        ai_out = dispatcher.execute("search_work_messages", {"query": "TS-6535", "days": 14})
        self.assertIn("TS-6535", ai_out)
        self.assertIn("14 ngày qua", ai_out)

        # Formatter direct check
        rendered = format_search_results("golive", [], VN_TZ)
        self.assertIn("Không tìm thấy", rendered)


if __name__ == "__main__":
    unittest.main()
