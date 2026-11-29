"""Interactive conversational AI chat feature powered by Gemini with tool calling."""

from __future__ import annotations

import html
import logging
from datetime import datetime
from typing import Callable
from zoneinfo import ZoneInfo

from bot.config import AIChatConfig
from bot.core.commands import CommandContext, CommandRouter, MessageContext
from bot.core.feature import BaseFeature
from bot.core.github_vars import GitHubVariablesClient
from bot.core.state import StateStore
from bot.core.telegram_client import TelegramClient
from bot.features.ai_chat.client import GeminiChatClient, GeminiChatError
from bot.features.ai_chat.formatter import markdown_to_telegram_html
from bot.features.ai_chat.memory import ChatMemoryStore, ChatMessage
from bot.features.ai_chat.tools import TOOL_DECLARATIONS, BotToolDispatcher

logger = logging.getLogger(__name__)

_WEEKDAY_VI = (
    "Thứ Hai",
    "Thứ Ba",
    "Thứ Tư",
    "Thứ Năm",
    "Thứ Sáu",
    "Thứ Bảy",
    "Chủ Nhật",
)

DEFAULT_PERSONA_PROMPT = (
    "Bạn là một người bạn kiêm trợ lý cá nhân thân thiết trên Telegram.\n"
    "Phong cách giao tiếp:\n"
    "- Nhắn tin tự nhiên, gần gũi, dí dỏm vừa phải như người thật trò chuyện trên chat "
    "(xưng 'mình' - 'bạn', tránh giọng văn máy móc hoặc mở bài/kết bài dài dòng kiểu AI).\n"
    "- Trả lời súc tích, đúng trọng tâm, dễ đọc trên điện thoại; dùng emoji vừa phải.\n"
    "- Khi người dùng hỏi thông tin thực tế thuộc các công cụ bạn có (thời tiết, giá vàng, "
    "lịch âm/ngày lễ, nhắc việc, tin tức, từ vựng, tiến độ học tập), HÃY gọi công cụ tương ứng "
    "rồi diễn đạt lại kết quả thật tự nhiên, không bịa số liệu.\n"
    "- Khi gọi `add_reminder`, hãy tự tính ra ngày cụ thể theo định dạng DD/MM/YYYY dựa trên ngày hôm nay.\n"
    "- Luôn trả lời bằng tiếng Việt trừ khi người dùng chủ động nhắn bằng ngôn ngữ khác."
)


class AIChatFeature(BaseFeature):
    """Handles natural free-text Telegram conversations with memory and tool calling."""

    name = "ai_chat"
    interval_seconds = 3600

    def __init__(
        self,
        telegram: TelegramClient,
        config: AIChatConfig,
        *,
        state_store: StateStore | None = None,
        github_vars: GitHubVariablesClient | None = None,
        chat_client: GeminiChatClient | None = None,
        memory_store: ChatMemoryStore | None = None,
        now_provider: Callable[[], datetime] | None = None,
    ) -> None:
        self._telegram = telegram
        self._config = config
        self._tz = ZoneInfo(config.timezone)
        self._now_provider = now_provider or (lambda: datetime.now(self._tz))
        self._client = chat_client or GeminiChatClient(
            api_key=config.gemini_api_key,
            model=config.gemini_model,
        )
        self._memory = memory_store or ChatMemoryStore(
            max_history=config.max_history,
            state_store=state_store,
            github_vars=github_vars,
            initial_json=config.history_json,
            default_enabled=config.enabled,
        )
        self._router: CommandRouter | None = None

    def execute(self) -> None:
        """No-op for scheduled cron runs; AI chat only responds interactively via webhook."""
        return None

    def register_commands(self, router: CommandRouter) -> None:
        """Register /chat_* management commands and the free-text fallback handler."""
        self._router = router
        router.register(
            command="chat_reset",
            description="Xoá lịch sử trò chuyện để bắt đầu cuộc hội thoại mới",
            handler=self._cmd_reset,
        )
        router.register(
            command="chat_toggle",
            description="Bật/tắt chế độ trò chuyện tự nhiên không cần lệnh /",
            handler=self._cmd_toggle,
        )
        router.register(
            command="chat_status",
            description="Xem trạng thái chế độ trò chuyện AI và số lượt đang nhớ",
            handler=self._cmd_status,
        )
        router.register_fallback(self._handle_free_text)

    def _build_system_prompt(self, now: datetime, user_name: str = "") -> str:
        weekday = _WEEKDAY_VI[now.weekday()]
        time_line = (
            f"Thời gian hiện tại: {weekday}, {now.strftime('%d/%m/%Y %H:%M')} "
            f"(múi giờ {self._config.timezone})."
        )
        persona = self._config.system_prompt or DEFAULT_PERSONA_PROMPT
        parts = [persona, "", time_line]
        if user_name:
            parts.append(f"Tên hiển thị của người dùng: {user_name}.")
        return "\n".join(parts)

    def _handle_free_text(self, ctx: MessageContext) -> str | None:
        if CommandRouter.is_command_text(ctx.text):
            return None

        session = self._memory.load()
        if not session.enabled:
            return None

        if ctx.update_id is not None and ctx.update_id <= session.last_update_id:
            logger.info("Bỏ qua tin nhắn trùng update_id=%s.", ctx.update_id)
            return None

        if not self._client.has_api_key:
            return (
                "💬 Để trò chuyện tự nhiên với mình, bạn cần cấu hình <code>GEMINI_API_KEY</code> nhé.\n"
                "Trong lúc đó các lệnh <code>/help</code>, <code>/weather</code>, <code>/gold_check</code>... vẫn dùng bình thường!"
            )

        self._telegram.send_chat_action("typing", chat_id=ctx.chat_id)

        now = self._now_provider()
        if now.tzinfo is None:
            now = now.replace(tzinfo=self._tz)
        else:
            now = now.astimezone(self._tz)

        system_prompt = self._build_system_prompt(now, user_name=ctx.user_name)
        dispatcher = (
            BotToolDispatcher(self._router, chat_id=ctx.chat_id)
            if self._router is not None
            else None
        )

        try:
            result = self._client.chat(
                user_message=ctx.text,
                history=session.messages,
                system_instruction=system_prompt,
                tool_declarations=TOOL_DECLARATIONS if dispatcher is not None else None,
                tool_executor=dispatcher.execute if dispatcher is not None else None,
            )
        except GeminiChatError as exc:
            logger.error("AI Chat thất bại: %s", exc)
            return (
                "😅 Mình đang hơi quá tải hoặc gặp lỗi kết nối AI một chút. "
                "Bạn thử nhắn lại sau giây lát, hoặc dùng lệnh /help nhé!"
            )

        timestamp = now.isoformat(timespec="seconds")
        session.messages.append(ChatMessage(role="user", text=ctx.text, ts=timestamp))
        session.messages.append(ChatMessage(role="model", text=result.text, ts=timestamp))
        if ctx.update_id is not None:
            session.last_update_id = ctx.update_id
        self._memory.save(session)

        return markdown_to_telegram_html(result.text)

    def _cmd_reset(self, _ctx: CommandContext) -> str:
        session = self._memory.load()
        cleared = len(session.messages)
        session.messages = []
        self._memory.save(session)
        return (
            f"🧹 Đã xoá <b>{cleared}</b> tin nhắn trong trí nhớ hội thoại.\n"
            "Bắt đầu câu chuyện mới thôi — bạn muốn nói chuyện gì nào?"
        )

    def _cmd_toggle(self, _ctx: CommandContext) -> str:
        session = self._memory.load()
        session.enabled = not session.enabled
        self._memory.save(session)
        if session.enabled:
            return "💬 Đã <b>BẬT</b> chế độ trò chuyện tự nhiên. Bạn cứ nhắn tin bình thường với mình nhé!"
        return (
            "🔕 Đã <b>TẮT</b> chế độ trò chuyện tự nhiên.\n"
            "Mình sẽ chỉ phản hồi các lệnh bắt đầu bằng <code>/</code>. Gõ /chat_toggle để bật lại bất cứ lúc nào."
        )

    def _cmd_status(self, _ctx: CommandContext) -> str:
        session = self._memory.load()
        status_label = "🟢 Đang bật" if session.enabled else "🔴 Đang tắt"
        api_label = "✅ Đã cấu hình" if self._client.has_api_key else "❌ Chưa có GEMINI_API_KEY"
        model_name = html.escape(self._config.gemini_model)
        return (
            "💬 <b>TRẠNG THÁI TRÒ CHUYỆN AI</b>\n"
            f"• Chế độ chat tự do: {status_label}\n"
            f"• Trí nhớ hiện tại: <b>{len(session.messages)}/{self._config.max_history}</b> tin nhắn\n"
            f"• Model mặc định: <code>{model_name}</code>\n"
            f"• Gemini API: {api_label}\n"
            "• Công cụ tích hợp: thời tiết, giá vàng, lịch âm, nhắc việc, tin tức, từ vựng, học tập\n\n"
            "Dùng /chat_reset để làm mới ngữ cảnh hoặc /chat_toggle để bật/tắt."
        )
