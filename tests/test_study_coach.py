"""Unit tests for the study_coach feature, Mermaid URL builder, and callback_query routing."""

from __future__ import annotations

import json
import unittest
from datetime import datetime
from typing import Any
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

from bot.config import StudyCoachConfig
from bot.core.commands import CommandRouter
from bot.core.webhook import process_webhook_request
from bot.features.study_coach.feature import StudyCoachFeature
from bot.features.study_coach.generator import (
    StudyGeneratorError,
    generate_daily_package,
    generate_roadmap,
    generate_weekly_quiz,
    sanitize_telegram_html,
)
from bot.features.study_coach.models import (
    DailyPackage,
    QuizQuestion,
    RoadmapItem,
    StudyState,
    WeeklyLessonSummary,
    build_mermaid_image_url,
    clean_mermaid_code,
    deserialize_study_state,
    serialize_study_state,
)


class FakeTelegram:
    """In-memory TelegramClient stub recording sent messages, photos, edits, and callback acks."""

    def __init__(self) -> None:
        self.messages: list[dict[str, Any]] = []
        self.photos: list[dict[str, Any]] = []
        self.edits: list[dict[str, Any]] = []
        self.callback_acks: list[dict[str, Any]] = []
        self.fail_photo: bool = False

    def send_message(
        self,
        text: str,
        chat_id: str | None = None,
        parse_mode: str = "HTML",
        disable_web_page_preview: bool = False,
        reply_markup: dict[str, Any] | None = None,
    ) -> bool:
        self.messages.append(
            {
                "text": text,
                "chat_id": chat_id,
                "parse_mode": parse_mode,
                "reply_markup": reply_markup,
            }
        )
        return True

    def send_photo(
        self,
        photo: str,
        caption: str | None = None,
        chat_id: str | None = None,
        parse_mode: str = "HTML",
        reply_markup: dict[str, Any] | None = None,
    ) -> bool:
        if self.fail_photo:
            return False
        self.photos.append(
            {
                "photo": photo,
                "caption": caption,
                "chat_id": chat_id,
            }
        )
        return True

    def answer_callback_query(
        self,
        callback_query_id: str,
        text: str | None = None,
        show_alert: bool = False,
    ) -> bool:
        self.callback_acks.append(
            {
                "callback_query_id": callback_query_id,
                "text": text,
                "show_alert": show_alert,
            }
        )
        return True

    def edit_message_text(
        self,
        text: str,
        chat_id: str | None = None,
        message_id: int | None = None,
        parse_mode: str = "HTML",
        disable_web_page_preview: bool = True,
        reply_markup: dict[str, Any] | None = None,
    ) -> bool:
        self.edits.append(
            {
                "text": text,
                "chat_id": chat_id,
                "message_id": message_id,
                "reply_markup": reply_markup,
            }
        )
        return True


class FakeGitHubVars:
    """In-memory GitHubVariablesClient stub."""

    def __init__(self) -> None:
        self.repository = "tester/telegram-bot"
        self.vars: dict[str, str] = {}

    def get_variable(self, name: str) -> str | None:
        return self.vars.get(name)

    def set_variable(self, name: str, value: str) -> bool:
        self.vars[name] = value
        return True


def _sample_roadmap() -> list[RoadmapItem]:
    return [
        RoadmapItem(index=0, title="Node và Scene Tree trong Godot 4", focus="Hiểu cấu trúc cây Node"),
        RoadmapItem(index=1, title="GDScript cơ bản & @export", focus="Biến, hàm và vòng đời _ready"),
        RoadmapItem(index=2, title="Signal và giao tiếp giữa Node", focus="Kết nối signal an toàn"),
    ]


def _sample_daily_package(
    _topic: str,
    lesson: RoadmapItem,
    date_str: str,
    _weak_points: Any,
) -> DailyPackage:
    return DailyPackage(
        date=date_str,
        lesson_index=lesson.index,
        lesson_title=lesson.title,
        theory_html=(
            "<b>1. Khái niệm</b>\nTrong Godot 4, mọi thứ đều là <code>Node</code>.\n"
            "<pre><code>extends CharacterBody2D\nfunc _ready():\n    print(\"Hi\")</code></pre>"
        ),
        diagram_mermaid="flowchart TD\n  Root[CharacterBody2D] --> Sprite[Sprite2D]\n  Root --> Col[CollisionShape2D]",
        diagram_caption="Cấu trúc Scene Tree cơ bản của nhân vật 2D",
        key_takeaways=["Mọi đối tượng là Node", "Scene là cây Node tái sử dụng"],
        afternoon_questions=[
            QuizQuestion(
                question="Trong Godot 4, thành phần cơ bản nhất tạo nên Scene là gì?",
                options=("Prefab", "Node", "Actor", "Entity"),
                correct_index=1,
                explanation="Godot xây dựng mọi Scene từ cấu trúc cây các Node.",
                concept="Node & Scene Tree",
            ),
            QuizQuestion(
                question="Hàm nào chạy 1 lần khi Node và các con đã vào Scene Tree?",
                options=("_process", "_physics_process", "_ready", "_input"),
                correct_index=2,
                explanation="_ready() được gọi 1 lần sau khi Node cùng các Node con sẵn sàng.",
                concept="Vòng đời _ready()",
            ),
        ],
        evening_questions=[
            QuizQuestion(
                question="Node nhân vật 2D trong Godot 4 có tên là gì?",
                options=("KinematicBody2D", "CharacterBody2D", "PlayerBody2D", "DynamicBody2D"),
                correct_index=1,
                explanation="Godot 4 đổi tên KinematicBody2D thành CharacterBody2D.",
                concept="CharacterBody2D Godot 4",
            ),
        ],
    )


def _sample_weekly_questions(
    _topic: str,
    _summaries: Any,
    _weak_points: Any,
    _num_q: int,
) -> list[QuizQuestion]:
    return [
        QuizQuestion(
            question="Câu tổng hợp 1: Godot 4 dùng từ khóa nào để hiện biến trong Inspector?",
            options=("export", "@export", "[SerializeField]", "public"),
            correct_index=1,
            explanation="Godot 4 sử dụng annotation @export thay cho từ khóa export của Godot 3.",
            concept="@export annotation",
        ),
        QuizQuestion(
            question="Câu tổng hợp 2: Signal trong Godot dùng để làm gì?",
            options=("Vẽ shader", "Giao tiếp lỏng lẻo giữa các Node", "Lưu file", "Tạo collision"),
            correct_index=1,
            explanation="Signal giúp Node phát sự kiện mà không cần phụ thuộc cứng vào Node nhận.",
            concept="Signal pattern",
        ),
    ]


class TestStudyModelsAndMermaid(unittest.TestCase):
    def test_mermaid_url_builder_valid_and_invalid(self) -> None:
        url = build_mermaid_image_url("```mermaid\nflowchart TD\n  A --> B\n```")
        self.assertIsNotNone(url)
        assert url is not None
        self.assertTrue(url.startswith("https://mermaid.ink/img/"))
        self.assertTrue(url.endswith("?type=png&bgColor=FFFFFF"))

        self.assertEqual(clean_mermaid_code("not a valid diagram"), "")
        self.assertIsNone(build_mermaid_image_url(""))
        self.assertIsNone(build_mermaid_image_url("flowchart TD\n" + "A --> B\n" * 400))

    def test_study_state_roundtrip_serialization(self) -> None:
        state = StudyState(
            topic="Godot 4 GDScript 2D",
            created_at="2026-11-29",
            roadmap=_sample_roadmap(),
            current_lesson_index=1,
        )
        state.add_weak_point("Vòng đời _ready()")
        state.add_weak_point("vòng đời _ready()")  # deduplicated case-insensitively
        self.assertEqual(len(state.weak_points), 1)

        raw = serialize_study_state(state)
        self.assertLess(len(raw), 4000)
        restored = deserialize_study_state(raw)
        self.assertIsNotNone(restored)
        assert restored is not None
        self.assertEqual(restored.topic, "Godot 4 GDScript 2D")
        self.assertEqual(len(restored.roadmap), 3)
        self.assertEqual(restored.current_lesson_index, 1)
        self.assertEqual(restored.weak_points, ["vòng đời _ready()"])


class TestStudyGenerator(unittest.TestCase):
    def test_sanitize_telegram_html(self) -> None:
        raw = "<b>Title</b><br><script>bad</script><div>Hello</div><code>x</code>"
        self.assertEqual(sanitize_telegram_html(raw), "<b>Title</b>\nbadHello<code>x</code>")

    def test_generate_roadmap_missing_key_raises(self) -> None:
        with self.assertRaises(StudyGeneratorError):
            generate_roadmap("Godot 4", api_key="")

    def test_fallback_chain_retries_429_and_fails_fast_on_401(self) -> None:
        from bot.config import FALLBACK_GEMINI_MODELS, build_gemini_model_candidates

        candidates = build_gemini_model_candidates("")
        self.assertEqual(tuple(candidates), FALLBACK_GEMINI_MODELS)
        self.assertEqual(candidates[0], "gemini-3.8-flash")
        self.assertEqual(candidates[-1], "gemini-2.5-flash-lite")

        # 429 on newest model falls back to 2nd model (gemini-3.6-flash)
        resp_429 = MagicMock(status_code=429, text="quota exceeded")
        resp_ok = MagicMock(status_code=200)
        resp_ok.json.return_value = {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "text": json.dumps(
                                    {
                                        "lessons": [
                                            {"title": "L1", "focus": "F1"},
                                            {"title": "L2", "focus": "F2"},
                                            {"title": "L3", "focus": "F3"},
                                        ]
                                    }
                                )
                            }
                        ]
                    }
                }
            ]
        }
        session = MagicMock()
        session.post.side_effect = [resp_429, resp_ok]
        roadmap = generate_roadmap("Godot 4", api_key="fake-key", num_lessons=3, session=session)
        self.assertEqual(len(roadmap), 3)
        self.assertEqual(session.post.call_count, 2)
        self.assertIn("gemini-3.8-flash", session.post.call_args_list[0].args[0])
        self.assertIn("gemini-3.6-flash", session.post.call_args_list[1].args[0])

        # 401 auth error stops immediately without trying all 6 fallback models
        session_auth = MagicMock()
        session_auth.post.return_value = MagicMock(status_code=401, text="invalid api key")
        with self.assertRaises(StudyGeneratorError):
            generate_roadmap("Godot 4", api_key="bad-key", num_lessons=3, session=session_auth)
        self.assertEqual(session_auth.post.call_count, 1)

    def test_generate_roadmap_and_daily_and_weekly_with_mock_http(self) -> None:
        def _make_resp(obj: Any) -> MagicMock:
            resp = MagicMock()
            resp.status_code = 200
            resp.json.return_value = {
                "candidates": [{"content": {"parts": [{"text": json.dumps(obj)}]}}]
            }
            return resp

        session = MagicMock()
        session.post.return_value = _make_resp(
            {
                "lessons": [
                    {"title": "Bài 1", "focus": "F1"},
                    {"title": "Bài 2", "focus": "F2"},
                    {"title": "Bài 3", "focus": "F3"},
                ]
            }
        )
        roadmap = generate_roadmap("Godot 4", api_key="fake-key", num_lessons=3, session=session)
        self.assertEqual(len(roadmap), 3)
        self.assertEqual(roadmap[0].title, "Bài 1")

        session.post.return_value = _make_resp(
            {
                "theory_html": "<b>Nội dung</b>",
                "diagram_mermaid": "flowchart LR\n  A --> B",
                "diagram_caption": "Luồng dữ liệu",
                "key_takeaways": ["Ý 1"],
                "afternoon_questions": [
                    {
                        "question": "Q1?",
                        "options": ["O1", "O2", "O3", "O4"],
                        "correct_index": 0,
                        "explanation": "Vì O1 đúng",
                        "concept": "C1",
                    }
                ],
                "evening_questions": [
                    {
                        "question": "Q2?",
                        "options": ["O1", "O2", "O3", "O4"],
                        "correct_index": 2,
                        "explanation": "Vì O3 đúng",
                        "concept": "C2",
                    }
                ],
            }
        )
        pkg = generate_daily_package(
            "Godot 4",
            roadmap[0],
            date_str="2026-11-30",
            api_key="fake-key",
            session=session,
        )
        self.assertEqual(pkg.lesson_title, "Bài 1")
        self.assertTrue(pkg.diagram_mermaid.startswith("flowchart LR"))
        self.assertEqual(len(pkg.afternoon_questions), 1)

        session.post.return_value = _make_resp(
            {
                "questions": [
                    {
                        "question": "WQ1?",
                        "options": ["A", "B", "C", "D"],
                        "correct_index": 1,
                        "explanation": "B đúng",
                        "concept": "W1",
                    }
                ]
            }
        )
        weekly = generate_weekly_quiz(
            "Godot 4",
            [WeeklyLessonSummary(date="2026-11-30", lesson_index=0, title="Bài 1")],
            api_key="fake-key",
            num_questions=1,
            session=session,
        )
        self.assertEqual(len(weekly), 1)
        self.assertEqual(weekly[0].correct_index, 1)


class TestStudyCoachFeatureFlow(unittest.TestCase):
    def _build_feature(
        self,
        now_dt: datetime,
    ) -> tuple[StudyCoachFeature, FakeTelegram, FakeGitHubVars, CommandRouter, list[datetime]]:
        clock = [now_dt]
        telegram = FakeTelegram()
        gh = FakeGitHubVars()
        config = StudyCoachConfig(
            enabled=True,
            morning_time=(8, 0),
            afternoon_time=(15, 0),
            evening_time=(20, 30),
            weekly_day=6,  # Sunday
            weekly_time=(10, 0),
            weekly_questions=6,
            gemini_api_key="test-key",
        )
        feature = StudyCoachFeature(
            telegram=telegram,  # type: ignore[arg-type]
            config=config,
            github_vars=gh,  # type: ignore[arg-type]
            now_provider=lambda _tz: clock[0],
            roadmap_generator=lambda _topic: _sample_roadmap(),
            daily_generator=_sample_daily_package,
            weekly_generator=_sample_weekly_questions,
        )
        router = CommandRouter()
        feature.register_commands(router)
        return feature, telegram, gh, router, clock

    def test_full_daily_and_weekend_schedule_and_inline_quiz_flow(self) -> None:
        tz = ZoneInfo("Asia/Ho_Chi_Minh")
        # Monday 2026-11-30 07:30 (before morning 08:00)
        feature, telegram, gh, router, clock = self._build_feature(
            datetime(2026, 11, 30, 7, 30, tzinfo=tz)
        )

        # 1. Start a new course via /study_start
        res = router.handle_update(
            {"message": {"chat": {"id": "123"}, "text": "/study_start Godot 4 GDScript 2D"}},
            allowed_chat_id="123",
        )
        self.assertIsNotNone(res)
        assert res is not None
        self.assertIn("ĐÃ TẠO LỘ TRÌNH HỌC MỚI", res[1])
        self.assertIn("STUDY_DATA", gh.vars)

        # Before 08:00 -> execute sends nothing
        feature.execute()
        self.assertEqual(len(telegram.messages), 0)
        self.assertEqual(len(telegram.photos), 0)

        # 2. Morning 08:05 -> sends Mermaid PNG photo + theory text
        clock[0] = datetime(2026, 11, 30, 8, 5, tzinfo=tz)
        feature.execute()
        self.assertEqual(len(telegram.photos), 1)
        self.assertIn("mermaid.ink/img/", telegram.photos[0]["photo"])
        self.assertEqual(len(telegram.messages), 1)
        self.assertIn("BÀI 1/3", telegram.messages[0]["text"])

        # Re-running execute at 08:15 does not duplicate morning lesson
        clock[0] = datetime(2026, 11, 30, 8, 15, tzinfo=tz)
        feature.execute()
        self.assertEqual(len(telegram.messages), 1)

        # 3. Afternoon 15:00 -> sends Question 1 with A/B/C/D inline keyboard
        clock[0] = datetime(2026, 11, 30, 15, 0, tzinfo=tz)
        feature.execute()
        self.assertEqual(len(telegram.messages), 2)
        q1_msg = telegram.messages[-1]
        self.assertIn("KIỂM TRA CHIỀU", q1_msg["text"])
        buttons = q1_msg["reply_markup"]["inline_keyboard"][0]
        self.assertEqual([b["text"] for b in buttons], ["A", "B", "C", "D"])

        # Click wrong answer (A = index 0; correct is B = index 1) on Q1
        cb_q1_wrong = buttons[0]["callback_data"]
        router.handle_update(
            {
                "callback_query": {
                    "id": "cb-1",
                    "data": cb_q1_wrong,
                    "message": {"message_id": 101, "chat": {"id": "123"}, "text": q1_msg["text"]},
                }
            },
            allowed_chat_id="123",
        )
        self.assertEqual(len(telegram.callback_acks), 1)
        self.assertIn("Chưa đúng", telegram.callback_acks[0]["text"])
        self.assertEqual(len(telegram.edits), 1)
        self.assertEqual(telegram.edits[0]["reply_markup"], {"inline_keyboard": []})
        # Bot automatically sent Q2
        self.assertEqual(len(telegram.messages), 3)
        q2_msg = telegram.messages[-1]
        self.assertIn("Câu 2/2", q2_msg["text"])

        # Clicking Q1 again is rejected cleanly (anti-double-click)
        router.handle_update(
            {
                "callback_query": {
                    "id": "cb-1-dup",
                    "data": cb_q1_wrong,
                    "message": {"message_id": 101, "chat": {"id": "123"}, "text": q1_msg["text"]},
                }
            },
            allowed_chat_id="123",
        )
        self.assertIn("đã được trả lời", telegram.callback_acks[-1]["text"])

        # Click correct answer (C = index 2) on Q2 -> completes afternoon session
        q2_buttons = q2_msg["reply_markup"]["inline_keyboard"][0]
        router.handle_update(
            {
                "callback_query": {
                    "id": "cb-2",
                    "data": q2_buttons[2]["callback_data"],
                    "message": {"message_id": 102, "chat": {"id": "123"}, "text": q2_msg["text"]},
                }
            },
            allowed_chat_id="123",
        )
        summary_msg = telegram.messages[-1]
        self.assertIn("HOÀN THÀNH PHIÊN TRẮC NGHIỆM", summary_msg["text"])
        self.assertIn("1/2 câu đúng", summary_msg["text"])

        # Weak point from Q1 was recorded
        state = feature.load_state(refresh_from_github=True)
        assert state is not None
        self.assertIn("Node & Scene Tree", state.weak_points)

        # 4. Evening 20:30 -> sends evening reinforcement quiz
        clock[0] = datetime(2026, 11, 30, 20, 30, tzinfo=tz)
        feature.execute()
        self.assertIn("CỦNG CỐ BUỔI TỐI", telegram.messages[-1]["text"])

        # 5. Sunday 2026-12-06 10:00 -> sends weekend comprehensive quiz
        clock[0] = datetime(2026, 12, 6, 10, 0, tzinfo=tz)
        feature.execute()
        weekly_q1 = telegram.messages[-1]
        self.assertIn("TRẮC NGHIỆM TỔNG HỢP CUỐI TUẦN", weekly_q1["text"])

        # Answering both weekly questions records weekly score and clears weekly_summaries
        wq1_buttons = weekly_q1["reply_markup"]["inline_keyboard"][0]
        router.handle_update(
            {
                "callback_query": {
                    "id": "cb-w1",
                    "data": wq1_buttons[1]["callback_data"],
                    "message": {"message_id": 201, "chat": {"id": "123"}, "text": weekly_q1["text"]},
                }
            },
            allowed_chat_id="123",
        )
        weekly_q2 = telegram.messages[-1]
        wq2_buttons = weekly_q2["reply_markup"]["inline_keyboard"][0]
        router.handle_update(
            {
                "callback_query": {
                    "id": "cb-w2",
                    "data": wq2_buttons[1]["callback_data"],
                    "message": {"message_id": 202, "chat": {"id": "123"}, "text": weekly_q2["text"]},
                }
            },
            allowed_chat_id="123",
        )
        final_state = feature.load_state(refresh_from_github=True)
        assert final_state is not None
        self.assertEqual(final_state.stats.weekly_scores, ["2/2"])
        self.assertEqual(final_state.weekly_summaries, [])

    def test_photo_failure_falls_back_gracefully_to_text(self) -> None:
        tz = ZoneInfo("Asia/Ho_Chi_Minh")
        feature, telegram, _gh, router, _clock = self._build_feature(
            datetime(2026, 11, 30, 9, 0, tzinfo=tz)
        )
        telegram.fail_photo = True

        router.handle_update(
            {"message": {"chat": {"id": "123"}, "text": "/study_start Godot 4"}},
            allowed_chat_id="123",
        )
        router.handle_update(
            {"message": {"chat": {"id": "123"}, "text": "/study_now"}},
            allowed_chat_id="123",
        )
        self.assertEqual(len(telegram.photos), 0)
        self.assertEqual(len(telegram.messages), 1)
        self.assertIn("BÀI 1/3", telegram.messages[0]["text"])

    def test_pause_resume_stats_roadmap_and_webhook_callback(self) -> None:
        tz = ZoneInfo("Asia/Ho_Chi_Minh")
        feature, telegram, _gh, router, clock = self._build_feature(
            datetime(2026, 11, 30, 8, 5, tzinfo=tz)
        )
        router.handle_update(
            {"message": {"chat": {"id": "123"}, "text": "/study_start Godot 4"}},
            allowed_chat_id="123",
        )

        # Pause prevents scheduled delivery
        pause_res = router.handle_update(
            {"message": {"chat": {"id": "123"}, "text": "/study_pause"}},
            allowed_chat_id="123",
        )
        self.assertIsNotNone(pause_res)
        feature.execute()
        self.assertEqual(len(telegram.messages), 0)

        # Resume allows scheduled delivery
        router.handle_update(
            {"message": {"chat": {"id": "123"}, "text": "/study_resume"}},
            allowed_chat_id="123",
        )
        feature.execute()
        self.assertEqual(len(telegram.messages), 1)

        # Roadmap and stats commands
        rm_res = router.handle_update(
            {"message": {"chat": {"id": "123"}, "text": "/study_roadmap"}},
            allowed_chat_id="123",
        )
        assert rm_res is not None
        self.assertIn("✅ <b>Bài 1:</b>", rm_res[1])
        self.assertIn("👉 <b>Bài 2:</b>", rm_res[1])

        stats_res = router.handle_update(
            {"message": {"chat": {"id": "123"}, "text": "/study_stats"}},
            allowed_chat_id="123",
        )
        assert stats_res is not None
        self.assertIn("THỐNG KÊ HỌC TẬP", stats_res[1])

        # Unauthorized callback_query is ignored
        clock[0] = datetime(2026, 11, 30, 15, 0, tzinfo=tz)
        feature.execute()
        q1_cb = telegram.messages[-1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        status, payload = process_webhook_request(
            json.dumps(
                {
                    "callback_query": {
                        "id": "unauth-cb",
                        "data": q1_cb,
                        "message": {"message_id": 500, "chat": {"id": "999"}},
                    }
                }
            ).encode("utf-8"),
            {},
            settings=MagicMock(
                telegram_webhook_secret="",
                telegram_chat_id="123",
            ),
            telegram=telegram,  # type: ignore[arg-type]
            router=router,
        )
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(len(telegram.callback_acks), 0)


if __name__ == "__main__":
    unittest.main()
