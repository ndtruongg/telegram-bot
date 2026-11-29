"""Reusable Telegram Bot API client."""

from __future__ import annotations

import logging
from typing import Any

import requests

logger = logging.getLogger(__name__)


class TelegramClient:
    """Thin wrapper around the Telegram Bot HTTP API."""

    BASE_URL = "https://api.telegram.org"

    def __init__(self, token: str, default_chat_id: str, timeout: int = 10) -> None:
        self._token = token
        self._default_chat_id = default_chat_id
        self._timeout = timeout
        self._session = requests.Session()

    def _endpoint(self, method: str) -> str:
        return f"{self.BASE_URL}/bot{self._token}/{method}"

    def send_chat_action(
        self,
        action: str = "typing",
        chat_id: str | None = None,
    ) -> bool:
        """Send a chat action (e.g. 'typing') to show live activity in Telegram."""
        payload = {
            "chat_id": chat_id or self._default_chat_id,
            "action": action,
        }
        try:
            response = self._session.post(
                self._endpoint("sendChatAction"),
                json=payload,
                timeout=min(self._timeout, 5),
            )
            if response.status_code == 200:
                return True
            logger.debug("sendChatAction (%s): %s", response.status_code, response.text)
            return False
        except requests.RequestException as exc:
            logger.debug("Lỗi kết nối khi gọi sendChatAction: %s", exc)
            return False

    @staticmethod
    def split_message(text: str, max_length: int = 4000) -> list[str]:
        """Split a long message into Telegram-safe chunks along paragraph/line boundaries."""
        if len(text) <= max_length:
            return [text]

        chunks: list[str] = []
        remaining = text
        while len(remaining) > max_length:
            window = remaining[:max_length]
            split_idx = window.rfind("\n\n")
            if split_idx < max_length // 3:
                split_idx = window.rfind("\n")
            if split_idx < max_length // 3:
                split_idx = window.rfind(" ")
            if split_idx <= 0:
                split_idx = max_length
            chunk = remaining[:split_idx].rstrip()
            if chunk:
                chunks.append(chunk)
            remaining = remaining[split_idx:].lstrip()
        if remaining:
            chunks.append(remaining)
        return chunks or [text[:max_length]]

    def send_message(
        self,
        text: str,
        chat_id: str | None = None,
        parse_mode: str = "HTML",
        disable_web_page_preview: bool = False,
        reply_markup: dict[str, Any] | None = None,
    ) -> bool:
        """Send a text message (auto-chunking if > 4096 chars and falling back on HTML parse errors)."""
        if len(text) > 4096:
            chunks = self.split_message(text, max_length=4000)
            all_ok = True
            for idx, chunk in enumerate(chunks):
                markup = reply_markup if idx == len(chunks) - 1 else None
                ok = self._send_single_message(
                    chunk,
                    chat_id=chat_id,
                    parse_mode=parse_mode,
                    disable_web_page_preview=disable_web_page_preview,
                    reply_markup=markup,
                )
                all_ok = all_ok and ok
            return all_ok

        return self._send_single_message(
            text,
            chat_id=chat_id,
            parse_mode=parse_mode,
            disable_web_page_preview=disable_web_page_preview,
            reply_markup=reply_markup,
        )

    def _send_single_message(
        self,
        text: str,
        chat_id: str | None = None,
        parse_mode: str | None = "HTML",
        disable_web_page_preview: bool = False,
        reply_markup: dict[str, Any] | None = None,
    ) -> bool:
        """Send a single Telegram text message."""
        payload: dict[str, Any] = {
            "chat_id": chat_id or self._default_chat_id,
            "text": text,
            "disable_web_page_preview": disable_web_page_preview,
        }
        if parse_mode:
            payload["parse_mode"] = parse_mode
        try:
            if reply_markup is not None:
                payload["reply_markup"] = reply_markup
                response = self._session.post(
                    self._endpoint("sendMessage"),
                    json=payload,
                    timeout=self._timeout,
                )
            else:
                response = self._session.post(
                    self._endpoint("sendMessage"),
                    data=payload,
                    timeout=self._timeout,
                )
            if response.status_code == 200:
                logger.info("Đã gửi thông báo Telegram thành công.")
                return True
            if (
                response.status_code == 400
                and parse_mode
                and "can't parse entities" in response.text.lower()
            ):
                logger.warning("Lỗi parse HTML Telegram, gửi lại dạng văn bản thường.")
                return self._send_single_message(
                    text,
                    chat_id=chat_id,
                    parse_mode=None,
                    disable_web_page_preview=disable_web_page_preview,
                    reply_markup=reply_markup,
                )
            logger.error("Lỗi gửi Telegram (%s): %s", response.status_code, response.text)
            return False
        except requests.RequestException as exc:
            logger.error("Lỗi kết nối Telegram: %s", exc)
            return False

    def send_photo(
        self,
        photo: str,
        caption: str | None = None,
        chat_id: str | None = None,
        parse_mode: str = "HTML",
        reply_markup: dict[str, Any] | None = None,
    ) -> bool:
        """Send a photo (by URL or file_id) to a Telegram chat."""
        payload: dict[str, Any] = {
            "chat_id": chat_id or self._default_chat_id,
            "photo": photo,
        }
        if caption:
            payload["caption"] = caption
            payload["parse_mode"] = parse_mode
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        try:
            response = self._session.post(
                self._endpoint("sendPhoto"),
                json=payload,
                timeout=max(self._timeout, 20),
            )
            if response.status_code == 200:
                logger.info("Đã gửi ảnh Telegram thành công.")
                return True
            logger.error("Lỗi gửi ảnh Telegram (%s): %s", response.status_code, response.text)
            return False
        except requests.RequestException as exc:
            logger.error("Lỗi kết nối Telegram khi gửi ảnh: %s", exc)
            return False

    def answer_callback_query(
        self,
        callback_query_id: str,
        text: str | None = None,
        show_alert: bool = False,
    ) -> bool:
        """Acknowledge a Telegram inline keyboard callback query."""
        payload: dict[str, Any] = {
            "callback_query_id": callback_query_id,
            "show_alert": show_alert,
        }
        if text:
            payload["text"] = text
        try:
            response = self._session.post(
                self._endpoint("answerCallbackQuery"),
                json=payload,
                timeout=self._timeout,
            )
            if response.status_code == 200:
                return True
            logger.error(
                "Lỗi answerCallbackQuery (%s): %s",
                response.status_code,
                response.text,
            )
            return False
        except requests.RequestException as exc:
            logger.error("Lỗi kết nối Telegram khi gọi answerCallbackQuery: %s", exc)
            return False

    def edit_message_text(
        self,
        text: str,
        chat_id: str | None = None,
        message_id: int | None = None,
        parse_mode: str = "HTML",
        disable_web_page_preview: bool = True,
        reply_markup: dict[str, Any] | None = None,
    ) -> bool:
        """Edit an existing Telegram message text (and optionally update/remove inline buttons)."""
        if message_id is None:
            return False
        payload: dict[str, Any] = {
            "chat_id": chat_id or self._default_chat_id,
            "message_id": message_id,
            "text": text,
            "parse_mode": parse_mode,
            "disable_web_page_preview": disable_web_page_preview,
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        try:
            response = self._session.post(
                self._endpoint("editMessageText"),
                json=payload,
                timeout=self._timeout,
            )
            if response.status_code == 200:
                return True
            logger.error(
                "Lỗi editMessageText (%s): %s",
                response.status_code,
                response.text,
            )
            return False
        except requests.RequestException as exc:
            logger.error("Lỗi kết nối Telegram khi gọi editMessageText: %s", exc)
            return False

    def get_updates(self, offset: int | None = None, timeout: int = 10) -> list[dict[str, Any]]:
        """Fetch incoming bot updates (useful when adding interactive /commands later)."""
        params: dict[str, Any] = {"timeout": timeout}
        if offset is not None:
            params["offset"] = offset
        try:
            response = self._session.get(
                self._endpoint("getUpdates"),
                params=params,
                timeout=timeout + 5,
            )
            response.raise_for_status()
            data = response.json()
            return data.get("result", []) if data.get("ok") else []
        except requests.RequestException as exc:
            logger.error("Lỗi lấy cập nhật Telegram: %s", exc)
            return []

    def set_my_commands(self, commands: list[dict[str, str]]) -> bool:
        """Register the bot's slash-command menu in Telegram clients."""
        try:
            response = self._session.post(
                self._endpoint("setMyCommands"),
                json={"commands": commands},
                timeout=self._timeout,
            )
            if response.status_code == 200 and response.json().get("ok"):
                logger.info("Đã đồng bộ %d lệnh Telegram thành công.", len(commands))
                return True
            logger.error("Lỗi setMyCommands (%s): %s", response.status_code, response.text)
            return False
        except requests.RequestException as exc:
            logger.error("Lỗi kết nối Telegram khi gọi setMyCommands: %s", exc)
            return False

    def set_webhook(self, url: str, secret_token: str | None = None) -> bool:
        """Configure the Telegram Bot webhook URL (with optional secret token header)."""
        payload: dict[str, Any] = {"url": url}
        if secret_token:
            payload["secret_token"] = secret_token
        try:
            response = self._session.post(
                self._endpoint("setWebhook"),
                json=payload,
                timeout=self._timeout,
            )
            if response.status_code == 200 and response.json().get("ok"):
                logger.info("Đã cài đặt Telegram Webhook: %s", url)
                return True
            logger.error("Lỗi setWebhook (%s): %s", response.status_code, response.text)
            return False
        except requests.RequestException as exc:
            logger.error("Lỗi kết nối Telegram khi gọi setWebhook: %s", exc)
            return False

    def delete_webhook(self) -> bool:
        """Remove the currently configured Telegram Bot webhook."""
        try:
            response = self._session.post(
                self._endpoint("deleteWebhook"),
                timeout=self._timeout,
            )
            if response.status_code == 200 and response.json().get("ok"):
                logger.info("Đã xoá Telegram Webhook.")
                return True
            logger.error("Lỗi deleteWebhook (%s): %s", response.status_code, response.text)
            return False
        except requests.RequestException as exc:
            logger.error("Lỗi kết nối Telegram khi gọi deleteWebhook: %s", exc)
            return False
