"""Pluggable Telegram slash-command router for interactive bot features."""

from __future__ import annotations

import html
import logging
from dataclasses import dataclass
from typing import Any, Callable

logger = logging.getLogger(__name__)

_LEADING_INVISIBLE_CHARS = "\u200b\u200c\u200d\u2060\ufeff"


def _clean_leading(text: str) -> str:
    return text.lstrip(" \t\r\n" + _LEADING_INVISIBLE_CHARS).rstrip()


@dataclass(frozen=True)
class CommandContext:
    """Parsed context passed to a Telegram command handler."""

    chat_id: str
    command: str
    args: str
    raw_text: str


@dataclass(frozen=True)
class CallbackContext:
    """Parsed context passed to a Telegram inline-keyboard callback handler."""

    chat_id: str
    callback_query_id: str
    data: str
    message_id: int | None = None
    message_text: str = ""


@dataclass(frozen=True)
class MessageContext:
    """Parsed context passed to the fallback free-text message handler."""

    chat_id: str
    text: str
    update_id: int | None = None
    user_name: str = ""


CommandHandler = Callable[[CommandContext], str]
CallbackHandler = Callable[[CallbackContext], str | None]
MessageHandler = Callable[[MessageContext], str | None]


@dataclass(frozen=True)
class CommandSpec:
    """Metadata and handler for a registered Telegram bot command."""

    command: str
    description: str
    handler: CommandHandler
    usage: str | None = None


class CommandRouter:
    """Routes incoming Telegram update payloads to registered slash-command handlers."""

    def __init__(self) -> None:
        self._commands: dict[str, CommandSpec] = {}
        self._callbacks: list[tuple[str, CallbackHandler]] = []
        self._fallback_handler: MessageHandler | None = None
        self.register(
            command="start",
            description="Bắt đầu và xem hướng dẫn sử dụng bot",
            handler=self._handle_help,
        )
        self.register(
            command="help",
            description="Xem danh sách lệnh và hướng dẫn",
            handler=self._handle_help,
        )

    def register_fallback(self, handler: MessageHandler | None) -> None:
        """Register a fallback handler for plain-text messages that are not slash commands."""
        self._fallback_handler = handler

    def invoke_command(self, command: str, args: str = "", chat_id: str = "") -> str | None:
        """Programmatically invoke a registered slash command handler by name."""
        normalized = command.lstrip("/").strip().lower().replace("-", "_")
        spec = self._commands.get(normalized)
        if spec is None:
            return None
        raw = f"/{normalized} {args}".strip() if args else f"/{normalized}"
        ctx = CommandContext(
            chat_id=chat_id,
            command=normalized,
            args=args.strip(),
            raw_text=raw,
        )
        return spec.handler(ctx)

    def register_callback(self, prefix: str, handler: CallbackHandler) -> None:
        """Register a handler for Telegram callback_query payloads matching ``prefix``."""
        normalized = prefix.strip()
        if not normalized:
            return
        self._callbacks = [
            (existing_prefix, existing_handler)
            for existing_prefix, existing_handler in self._callbacks
            if existing_prefix != normalized
        ]
        self._callbacks.append((normalized, handler))

    def register(
        self,
        command: str,
        description: str,
        handler: CommandHandler,
        usage: str | None = None,
    ) -> None:
        """Register a slash command (Telegram valid names use lowercase letters, digits, '_')."""
        normalized = command.lstrip("/").strip().lower().replace("-", "_")
        self._commands[normalized] = CommandSpec(
            command=normalized,
            description=description,
            handler=handler,
            usage=usage,
        )

    def get_telegram_commands(self) -> list[dict[str, str]]:
        """Build payload compatible with Telegram Bot API ``setMyCommands``."""
        return [
            {"command": spec.command, "description": spec.description}
            for spec in self._commands.values()
        ]

    @staticmethod
    def is_command_text(text: str, entities: Any = None) -> bool:
        """Return True if a Telegram message is a slash command (by leading '/' or bot_command entity)."""
        cleaned = _clean_leading(text)
        if cleaned.startswith("/"):
            return True
        if isinstance(entities, list):
            for entity in entities:
                if (
                    isinstance(entity, dict)
                    and entity.get("type") == "bot_command"
                    and entity.get("offset") == 0
                ):
                    return True
        return False

    @staticmethod
    def parse_command(text: str) -> tuple[str, str] | None:
        """Extract ``(normalized_command, args)`` from a slash message, or None if not a command."""
        stripped = _clean_leading(text)
        if not stripped.startswith("/"):
            return None

        parts = stripped.split(maxsplit=1)
        raw_cmd = parts[0][1:]
        if not raw_cmd:
            return None

        # Strip optional @BotUsername suffix and normalize hyphens to underscores
        cmd = raw_cmd.split("@", maxsplit=1)[0].strip().lower().replace("-", "_")
        args = parts[1].strip() if len(parts) > 1 else ""
        return (cmd, args) if cmd else None

    def handle_update(
        self,
        update: dict[str, Any],
        allowed_chat_id: str | None = None,
    ) -> tuple[str, str] | None:
        """Process a Telegram update dict and return ``(chat_id, reply_text)`` if a reply is needed."""
        callback_query = update.get("callback_query")
        if isinstance(callback_query, dict):
            return self._handle_callback_query(callback_query, allowed_chat_id=allowed_chat_id)

        message = update.get("message")
        if not isinstance(message, dict):
            return None

        chat = message.get("chat")
        text = message.get("text")
        if not isinstance(chat, dict) or not isinstance(text, str):
            return None

        chat_id = str(chat.get("id", "")).strip()
        if not chat_id:
            return None

        if allowed_chat_id and chat_id != str(allowed_chat_id).strip():
            logger.warning("Bỏ qua tin nhắn từ chat_id không được phép: %s", chat_id)
            return None

        sender = message.get("from")
        if isinstance(sender, dict) and sender.get("is_bot") is True:
            return None

        entities = message.get("entities")
        parsed = self.parse_command(text)
        if parsed is None:
            # Never fall through to AI chat if the message looks like a slash command
            if self.is_command_text(text, entities=entities):
                return (
                    chat_id,
                    "❓ Cú pháp lệnh chưa đúng. Gõ /help để xem danh sách lệnh hỗ trợ.",
                )
            if self._fallback_handler is None or not _clean_leading(text):
                return None
            raw_update_id = update.get("update_id")
            update_id = raw_update_id if isinstance(raw_update_id, int) else None
            user_name = ""
            if isinstance(sender, dict):
                user_name = str(sender.get("first_name") or sender.get("username") or "").strip()
            msg_ctx = MessageContext(
                chat_id=chat_id,
                text=_clean_leading(text),
                update_id=update_id,
                user_name=user_name,
            )
            try:
                reply = self._fallback_handler(msg_ctx)
            except Exception:
                logger.exception("Lỗi khi xử lý tin nhắn tự do.")
                reply = "⚠️ Mình gặp chút trục trặc khi trả lời tin nhắn này. Bạn thử nhắn lại nhé!"
            return (chat_id, reply) if reply else None

        cmd, args = parsed
        spec = self._commands.get(cmd)
        if spec is None:
            safe_cmd = html.escape(cmd)
            return (
                chat_id,
                f"❓ Lệnh <code>/{safe_cmd}</code> không tồn tại.\n"
                f"Gõ /help để xem danh sách lệnh hỗ trợ.",
            )

        ctx = CommandContext(
            chat_id=chat_id,
            command=cmd,
            args=args,
            raw_text=text,
        )
        try:
            reply = spec.handler(ctx)
        except Exception:
            logger.exception("Lỗi khi xử lý lệnh /%s", cmd)
            safe_cmd = html.escape(cmd)
            reply = f"⚠️ Có lỗi xảy ra khi xử lý lệnh <code>/{safe_cmd}</code>. Vui lòng thử lại sau."

        return (chat_id, reply) if reply else None

    def _handle_callback_query(
        self,
        callback_query: dict[str, Any],
        allowed_chat_id: str | None = None,
    ) -> tuple[str, str] | None:
        callback_query_id = str(callback_query.get("id", "")).strip()
        data = callback_query.get("data")
        if not callback_query_id or not isinstance(data, str):
            return None

        message = callback_query.get("message")
        chat_id = ""
        message_id: int | None = None
        message_text = ""
        if isinstance(message, dict):
            chat = message.get("chat")
            if isinstance(chat, dict):
                chat_id = str(chat.get("id", "")).strip()
            raw_msg_id = message.get("message_id")
            if isinstance(raw_msg_id, int):
                message_id = raw_msg_id
            if isinstance(message.get("text"), str):
                message_text = message["text"]

        if not chat_id:
            sender = callback_query.get("from")
            if isinstance(sender, dict):
                chat_id = str(sender.get("id", "")).strip()

        if not chat_id:
            return None

        if allowed_chat_id and chat_id != str(allowed_chat_id).strip():
            logger.warning("Bỏ qua callback_query từ chat_id không được phép: %s", chat_id)
            return None

        ctx = CallbackContext(
            chat_id=chat_id,
            callback_query_id=callback_query_id,
            data=data,
            message_id=message_id,
            message_text=message_text,
        )
        for prefix, handler in self._callbacks:
            if data.startswith(prefix):
                try:
                    reply = handler(ctx)
                except Exception:
                    logger.exception("Lỗi khi xử lý callback_query '%s'", data)
                    return (chat_id, "⚠️ Có lỗi xảy ra khi xử lý nút bấm. Vui lòng thử lại.")
                return (chat_id, reply) if reply else None

        return None

    def _handle_help(self, _ctx: CommandContext) -> str:
        lines = [
            "🤖 <b>HƯỚNG DẪN SỬ DỤNG BOT</b>",
            "",
            "Danh sách lệnh hiện có:",
        ]
        for spec in self._commands.values():
            label = html.escape(spec.usage or f"/{spec.command}")
            description = html.escape(spec.description)
            lines.append(f"• <code>{label}</code> — {description}")
        return "\n".join(lines)
