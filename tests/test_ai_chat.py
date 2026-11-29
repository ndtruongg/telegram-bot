"""Unit tests for the interactive AI chat feature (memory, formatter, Gemini client, tools)."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch
from zoneinfo import ZoneInfo

from bot.config import AIChatConfig, Settings
from bot.core.commands import CommandContext, CommandRouter
from bot.core.state import StateStore
from bot.core.telegram_client import TelegramClient
from bot.core.webhook import process_webhook_request, reset_webhook_dedup_cache
from bot.features.ai_chat import AIChatFeature
from bot.features.ai_chat.client import GeminiChatClient, GeminiChatError
from bot.features.ai_chat.formatter import markdown_to_telegram_html, strip_html_tags
from bot.features.ai_chat.memory import (
    GITHUB_VAR_CHAT_HISTORY,
    ChatMemoryStore,
    ChatMessage,
    ChatSession,
)
from bot.features.ai_chat.tools import BotToolDispatcher


class _FakeResponse:
    def __init__(self, status_code: int, payload: Any = None, text: str = "") -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = text or (json.dumps(payload, ensure_ascii=False) if payload is not None else "")

    def json(self) -> Any:
        if self._payload is None:
            raise ValueError("No JSON payload")
        return self._payload


class _FakeSession:
    def __init__(self, responses: list[_FakeResponse]) -> None:
        self._responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def post(self, url: str, **kwargs: Any) -> _FakeResponse:
        self.calls.append({"url": url, **kwargs})
        if not self._responses:
            raise AssertionError("Unexpected HTTP POST call")
        return self._responses.pop(0)


class _FakeGitHubVars:
    def __init__(self, initial: dict[str, str] | None = None) -> None:
        self.vars: dict[str, str] = dict(initial or {})

    def get_variable(self, name: str) -> str | None:
        return self.vars.get(name)

    def set_variable(self, name: str, value: str) -> bool:
        self.vars[name] = value
        return True


class _FakeTelegram:
    def __init__(self) -> None:
        self.actions: list[tuple[str, str | None]] = []
        self.messages: list[tuple[str, str | None]] = []

    def send_chat_action(self, action: str = "typing", chat_id: str | None = None) -> bool:
        self.actions.append((action, chat_id))
        return True

    def send_message(self, text: str, chat_id: str | None = None, **_kwargs: Any) -> bool:
        self.messages.append((text, chat_id))
        return True


class TestMarkdownFormatter(unittest.TestCase):
    def test_markdown_to_telegram_html_handles_code_links_and_escaping(self) -> None:
        raw = (
            "### Xin chào <User> & Friends\n"
            "Đây là **chữ đậm**, *in nghiêng*, ~~gạch ngang~~.\n"
            "Code inline: `a < b && c > d`.\n"
            "[Trang chủ](https://example.com/a?x=1&y=2)\n"
            "```python\nif x < 10:\n    print('ok')\n```"
        )
        rendered = markdown_to_telegram_html(raw)
        self.assertIn("<b>Xin chào &lt;User&gt; &amp; Friends</b>", rendered)
        self.assertIn("<b>chữ đậm</b>", rendered)
        self.assertIn("<i>in nghiêng</i>", rendered)
        self.assertIn("<s>gạch ngang</s>", rendered)
        self.assertIn("<code>a &lt; b &amp;&amp; c &gt; d</code>", rendered)
        self.assertIn('<a href="https://example.com/a?x=1&amp;y=2">Trang chủ</a>', rendered)
        self.assertIn("<pre>if x &lt; 10:\n    print(&#x27;ok&#x27;)</pre>", rendered)

    def test_strip_html_tags_and_split_message(self) -> None:
        stripped = strip_html_tags("<b>Thời tiết</b>: 28&deg;C &amp; nắng nhẹ", max_chars=20)
        self.assertTrue(stripped.startswith("Thời tiết: 28°C"))
        self.assertTrue(stripped.endswith("(đã rút gọn)"))

        long_text = "\n\n".join([f"Đoạn số {i} " + ("abc " * 40) for i in range(30)])
        chunks = TelegramClient.split_message(long_text, max_length=1000)
        self.assertGreater(len(chunks), 2)
        self.assertTrue(all(len(c) <= 1000 for c in chunks))


class TestChatMemoryStore(unittest.TestCase):
    def test_trim_respects_max_messages_and_byte_budget(self) -> None:
        session = ChatSession(
            messages=[
                ChatMessage(role="model", text="orphan model msg"),
                ChatMessage(role="user", text="u1"),
                ChatMessage(role="model", text="m1"),
                ChatMessage(role="user", text="u2"),
                ChatMessage(role="model", text="m2"),
                ChatMessage(role="user", text="u3"),
                ChatMessage(role="model", text="m3"),
            ]
        )
        session.trim(max_messages=4)
        self.assertEqual([m.text for m in session.messages], ["u2", "m2", "u3", "m3"])
        self.assertEqual(session.messages[0].role, "user")

        # Byte budget forces dropping oldest turns
        big_session = ChatSession(
            messages=[
                ChatMessage(role="user", text="A" * 500),
                ChatMessage(role="model", text="B" * 500),
                ChatMessage(role="user", text="hi"),
                ChatMessage(role="model", text="hello"),
            ]
        )
        big_session.trim(max_messages=10, max_bytes=200)
        self.assertEqual([m.text for m in big_session.messages], ["hi", "hello"])

    def test_syncs_with_github_vars_and_local_state_store(self) -> None:
        gh = _FakeGitHubVars()
        with tempfile.TemporaryDirectory() as tmp:
            store_file = Path(tmp) / "state.json"
            state_store = StateStore(store_file)
            memory = ChatMemoryStore(
                max_history=6,
                state_store=state_store,
                github_vars=gh,
            )
            session = ChatSession(
                enabled=True,
                last_update_id=42,
                messages=[
                    ChatMessage(role="user", text="Chào bot"),
                    ChatMessage(role="model", text="Chào bạn nha!"),
                ],
            )
            self.assertTrue(memory.save(session))
            self.assertIn(GITHUB_VAR_CHAT_HISTORY, gh.vars)

            reloaded = memory.load()
            self.assertEqual(reloaded.last_update_id, 42)
            self.assertEqual(len(reloaded.messages), 2)
            self.assertEqual(reloaded.messages[1].text, "Chào bạn nha!")


class TestGeminiChatClient(unittest.TestCase):
    def test_function_calling_loop_and_thought_signature_preservation(self) -> None:
        fake_session = _FakeSession(
            [
                _FakeResponse(
                    200,
                    {
                        "candidates": [
                            {
                                "content": {
                                    "role": "model",
                                    "parts": [
                                        {
                                            "functionCall": {
                                                "name": "get_weather",
                                                "args": {"city": "Da Nang"},
                                            },
                                            "thoughtSignature": "sig-123",
                                        }
                                    ],
                                }
                            }
                        ]
                    },
                ),
                _FakeResponse(
                    200,
                    {
                        "candidates": [
                            {
                                "content": {
                                    "role": "model",
                                    "parts": [
                                        {"text": "Đà Nẵng hôm nay nắng đẹp 30°C, không cần áo mưa đâu nha!"}
                                    ],
                                }
                            }
                        ]
                    },
                ),
            ]
        )
        client = GeminiChatClient(api_key="test-key", model="gemini-3.8-flash", session=fake_session)
        executed: list[tuple[str, dict[str, Any]]] = []

        def _exec(name: str, args: dict[str, Any]) -> str:
            executed.append((name, args))
            return "Đà Nẵng: 30°C, trời nắng, mưa 5%."

        res = client.chat(
            user_message="Đà Nẵng nay có mưa không?",
            history=[ChatMessage(role="user", text="Hi"), ChatMessage(role="model", text="Chào bạn!")],
            system_instruction="Be friendly",
            tool_declarations=[{"name": "get_weather", "description": "Weather"}],
            tool_executor=_exec,
        )
        self.assertEqual(executed, [("get_weather", {"city": "Da Nang"})])
        self.assertEqual(res.used_tools, ("get_weather",))
        self.assertIn("30°C", res.text)
        # Second request preserves thoughtSignature in model turn and sends functionResponse
        second_contents = fake_session.calls[1]["json"]["contents"]
        self.assertEqual(second_contents[-2]["parts"][0]["thoughtSignature"], "sig-123")
        self.assertEqual(
            second_contents[-1]["parts"][0]["functionResponse"]["name"],
            "get_weather",
        )

    def test_retries_429_and_fails_fast_on_401(self) -> None:
        session_429 = _FakeSession(
            [
                _FakeResponse(429, text="quota"),
                _FakeResponse(
                    200,
                    {"candidates": [{"content": {"parts": [{"text": "OK fallback"}]}}]},
                ),
            ]
        )
        client = GeminiChatClient(api_key="k", model="gemini-3.8-flash", session=session_429)
        res = client.chat(user_message="alo", history=[], system_instruction="sys")
        self.assertEqual(res.text, "OK fallback")
        self.assertNotEqual(res.model, "gemini-3.8-flash")

        session_401 = _FakeSession([_FakeResponse(401, text="invalid key")])
        bad_client = GeminiChatClient(api_key="bad", model="gemini-3.8-flash", session=session_401)
        with self.assertRaises(GeminiChatError):
            bad_client.chat(user_message="alo", history=[], system_instruction="sys")
        self.assertEqual(len(session_401.calls), 1)


class TestAIChatFeatureAndRouter(unittest.TestCase):
    def _build_router_with_chat(
        self,
        *,
        api_key: str = "test-key",
        responses: list[_FakeResponse] | None = None,
    ) -> tuple[CommandRouter, _FakeTelegram, _FakeGitHubVars, list[tuple[str, str]]]:
        telegram = _FakeTelegram()
        gh = _FakeGitHubVars()
        router = CommandRouter()
        invoked: list[tuple[str, str]] = []

        def _fake_weather(ctx: CommandContext) -> str:
            invoked.append(("weather", ctx.args))
            return "<b>Thời tiết HCM</b>: 31°C, chiều có mưa rào 80%."

        def _fake_remind_add(ctx: CommandContext) -> str:
            invoked.append(("remind_add", ctx.args))
            return f"✅ Đã thêm nhắc việc: {ctx.args}"

        router.register("weather", "Xem thời tiết", _fake_weather)
        router.register("remind_add", "Thêm nhắc việc", _fake_remind_add)

        fake_http = _FakeSession(responses or [])
        client = GeminiChatClient(api_key=api_key, model="gemini-3.8-flash", session=fake_http)
        feature = AIChatFeature(
            telegram=telegram,  # type: ignore[arg-type]
            config=AIChatConfig(enabled=True, max_history=10, gemini_api_key=api_key),
            github_vars=gh,  # type: ignore[arg-type]
            chat_client=client,
            now_provider=lambda: datetime(2026, 11, 29, 15, 30, tzinfo=ZoneInfo("Asia/Ho_Chi_Minh")),
        )
        feature.register_commands(router)
        return router, telegram, gh, invoked

    def test_free_text_chat_with_tool_call_dedup_and_commands(self) -> None:
        router, telegram, gh, invoked = self._build_router_with_chat(
            responses=[
                _FakeResponse(
                    200,
                    {
                        "candidates": [
                            {
                                "content": {
                                    "parts": [
                                        {
                                            "functionCall": {
                                                "name": "add_reminder",
                                                "args": {
                                                    "date_expr": "04/12/2026",
                                                    "time_expr": "09:00",
                                                    "title": "Đi khám răng",
                                                },
                                            }
                                        }
                                    ]
                                }
                            }
                        ]
                    },
                ),
                _FakeResponse(
                    200,
                    {
                        "candidates": [
                            {
                                "content": {
                                    "parts": [
                                        {"text": "Okela, mình đã đặt nhắc **Đi khám răng** lúc 09:00 ngày 04/12/2026 rồi nha!"}
                                    ]
                                }
                            }
                        ]
                    },
                ),
            ]
        )

        # Unauthorized chat is ignored
        unauth = router.handle_update(
            {"update_id": 100, "message": {"chat": {"id": 999}, "text": "hello"}},
            allowed_chat_id="111",
        )
        self.assertIsNone(unauth)

        # Authorized plain-text message triggers typing + tool call + HTML reply
        update = {
            "update_id": 101,
            "message": {
                "chat": {"id": 111},
                "from": {"first_name": "Truong"},
                "text": "Nhắc mình thứ 6 tuần sau 9h đi khám răng nhé",
            },
        }
        result = router.handle_update(update, allowed_chat_id="111")
        self.assertIsNotNone(result)
        assert result is not None
        chat_id, reply = result
        self.assertEqual(chat_id, "111")
        self.assertIn("<b>Đi khám răng</b>", reply)
        self.assertEqual(telegram.actions, [("typing", "111")])
        self.assertEqual(invoked, [("remind_add", "04/12/2026 09:00 Đi khám răng")])

        # Duplicate update_id (Telegram retry) is skipped cleanly
        dup = router.handle_update(update, allowed_chat_id="111")
        self.assertIsNone(dup)

        # /chat_status reflects 2 stored messages
        status = router.handle_update(
            {"update_id": 102, "message": {"chat": {"id": 111}, "text": "/chat_status"}},
            allowed_chat_id="111",
        )
        assert status is not None
        self.assertIn("2/10", status[1])

        # /chat_toggle turns off free-text replies
        toggled_off = router.handle_update(
            {"update_id": 103, "message": {"chat": {"id": 111}, "text": "/chat_toggle"}},
            allowed_chat_id="111",
        )
        assert toggled_off is not None
        self.assertIn("TẮT", toggled_off[1])

        ignored_when_off = router.handle_update(
            {"update_id": 104, "message": {"chat": {"id": 111}, "text": "Có ai ở đây không?"}},
            allowed_chat_id="111",
        )
        self.assertIsNone(ignored_when_off)

        # /chat_reset clears history
        reset_res = router.handle_update(
            {"update_id": 105, "message": {"chat": {"id": 111}, "text": "/chat_reset"}},
            allowed_chat_id="111",
        )
        assert reset_res is not None
        self.assertIn("Đã xoá <b>2</b>", reset_res[1])
        saved = json.loads(gh.vars[GITHUB_VAR_CHAT_HISTORY])
        self.assertEqual(saved["messages"], [])

    def test_missing_api_key_returns_friendly_message(self) -> None:
        router, _, _, _ = self._build_router_with_chat(api_key="")
        res = router.handle_update(
            {"update_id": 200, "message": {"chat": {"id": 111}, "text": "Chào bạn"}},
            allowed_chat_id="111",
        )
        assert res is not None
        self.assertIn("GEMINI_API_KEY", res[1])

    def test_slash_commands_never_trigger_ai_and_webhook_dedups_update_id(self) -> None:
        # No Gemini responses configured: any accidental AI call would raise AssertionError
        router, telegram, _, invoked = self._build_router_with_chat(responses=[])

        for idx, text in enumerate(("/weather", "/weather@MyBot", "\u200b/weather Hà Nội"), start=300):
            res = router.handle_update(
                {
                    "update_id": idx,
                    "message": {
                        "chat": {"id": 111},
                        "text": text,
                        "entities": [{"type": "bot_command", "offset": 0, "length": 8}],
                    },
                },
                allowed_chat_id="111",
            )
            self.assertIsNotNone(res)
            assert res is not None
            self.assertIn("Thời tiết HCM", res[1])
        self.assertEqual(telegram.actions, [])
        self.assertEqual(len(invoked), 3)

        # Malformed slash command must not fall through to AI
        bad_slash = router.handle_update(
            {"update_id": 310, "message": {"chat": {"id": 111}, "text": "/ weather"}},
            allowed_chat_id="111",
        )
        assert bad_slash is not None
        self.assertIn("Cú pháp lệnh chưa đúng", bad_slash[1])
        self.assertEqual(telegram.actions, [])

        # Bot-authored messages are ignored
        bot_msg = router.handle_update(
            {
                "update_id": 311,
                "message": {
                    "chat": {"id": 111},
                    "from": {"is_bot": True},
                    "text": "xin chào",
                },
            },
            allowed_chat_id="111",
        )
        self.assertIsNone(bot_msg)

        # Webhook deduplicates repeated update_id for slash commands
        reset_webhook_dedup_cache()
        with patch.dict(
            os.environ,
            {"TELEGRAM_TOKEN": "tok", "TELEGRAM_CHAT_ID": "111"},
            clear=True,
        ):
            settings = Settings.load(env_file="nonexistent.env")
        body = json.dumps(
            {"update_id": 9999, "message": {"chat": {"id": 111}, "text": "/weather"}}
        ).encode("utf-8")
        status1, payload1 = process_webhook_request(
            body, {}, settings=settings, telegram=telegram, router=router  # type: ignore[arg-type]
        )
        status2, payload2 = process_webhook_request(
            body, {}, settings=settings, telegram=telegram, router=router  # type: ignore[arg-type]
        )
        self.assertEqual((status1, payload1), (200, {"ok": True}))
        self.assertEqual((status2, payload2), (200, {"ok": True, "duplicate": True}))
        self.assertEqual(len(telegram.messages), 1)

    def test_dispatcher_unknown_tool_and_settings_load(self) -> None:
        router = CommandRouter()
        dispatcher = BotToolDispatcher(router, chat_id="111")
        self.assertIn("Không hỗ trợ", dispatcher.execute("nonexistent", {}))
        self.assertIn("chưa được kích hoạt", dispatcher.execute("get_gold_price", {}))

        env = {
            "TELEGRAM_TOKEN": "tok",
            "TELEGRAM_CHAT_ID": "111",
            "CHAT_ENABLED": "true",
            "CHAT_MAX_HISTORY": "20",
            "CHAT_SYSTEM_PROMPT": "Custom persona",
        }
        with patch.dict(os.environ, env, clear=True):
            settings = Settings.load(env_file="nonexistent.env")
            self.assertTrue(settings.ai_chat.enabled)
            self.assertEqual(settings.ai_chat.max_history, 20)
            self.assertEqual(settings.ai_chat.system_prompt, "Custom persona")


if __name__ == "__main__":
    unittest.main()
