"""Gemini REST API multi-turn chat client with native Function Calling support."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Callable

import requests

from bot.config import (
    DEFAULT_GEMINI_MODEL,
    RETRYABLE_GEMINI_HTTP_STATUSES,
    build_gemini_model_candidates,
)
from bot.features.ai_chat.memory import ChatMessage

logger = logging.getLogger(__name__)

GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta/models"
ToolExecutor = Callable[[str, dict[str, Any]], str]


class GeminiChatError(RuntimeError):
    """Raised when Gemini chat generation fails across all candidate models."""


@dataclass(frozen=True)
class ChatResult:
    """Result returned from a completed Gemini chat turn."""

    text: str
    model: str
    used_tools: tuple[str, ...] = ()


def _extract_text_parts(parts: list[dict[str, Any]]) -> str:
    chunks = [
        part["text"]
        for part in parts
        if isinstance(part, dict)
        and isinstance(part.get("text"), str)
        and not part.get("thought")
    ]
    return "\n".join(chunks).strip()


def _extract_function_calls(parts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    for part in parts:
        if not isinstance(part, dict):
            continue
        fc = part.get("functionCall")
        if isinstance(fc, dict) and isinstance(fc.get("name"), str):
            calls.append(fc)
    return calls


class GeminiChatClient:
    """Calls Gemini generateContent with multi-turn history and tool execution."""

    def __init__(
        self,
        *,
        api_key: str,
        model: str = DEFAULT_GEMINI_MODEL,
        timeout: int = 20,
        session: requests.Session | None = None,
    ) -> None:
        self._api_key = (api_key or "").strip()
        self._model = (model or DEFAULT_GEMINI_MODEL).strip()
        self._timeout = timeout
        self._session = session or requests.Session()

    @property
    def has_api_key(self) -> bool:
        return bool(self._api_key)

    def chat(
        self,
        *,
        user_message: str,
        history: list[ChatMessage],
        system_instruction: str,
        tool_declarations: list[dict[str, Any]] | None = None,
        tool_executor: ToolExecutor | None = None,
        max_tool_rounds: int = 2,
    ) -> ChatResult:
        """Run a multi-turn Gemini chat request, executing requested tool calls if any."""
        if not self._api_key:
            raise GeminiChatError("Chưa cấu hình GEMINI_API_KEY.")

        contents: list[dict[str, Any]] = [
            {"role": msg.role, "parts": [{"text": msg.text}]}
            for msg in history
            if msg.role in {"user", "model"} and msg.text
        ]
        contents.append({"role": "user", "parts": [{"text": user_message}]})

        used_tools: list[str] = []
        active_model = self._model

        for round_idx in range(max_tool_rounds + 1):
            allow_tools = bool(tool_declarations and tool_executor and round_idx < max_tool_rounds)
            payload: dict[str, Any] = {
                "contents": contents,
                "generationConfig": {
                    "temperature": 0.75,
                    "maxOutputTokens": 1500,
                },
            }
            if system_instruction:
                payload["systemInstruction"] = {"parts": [{"text": system_instruction}]}
            if allow_tools and tool_declarations:
                payload["tools"] = [{"functionDeclarations": tool_declarations}]

            data, active_model = self._post_with_fallback(payload, preferred_model=active_model)

            candidates = data.get("candidates")
            if not isinstance(candidates, list) or not candidates:
                raise GeminiChatError("Gemini không trả về phản hồi hợp lệ.")

            model_content = candidates[0].get("content")
            if not isinstance(model_content, dict):
                raise GeminiChatError("Phản hồi Gemini thiếu nội dung.")

            parts = model_content.get("parts")
            if not isinstance(parts, list):
                parts = []

            function_calls = _extract_function_calls(parts)
            if function_calls and tool_executor is not None and round_idx < max_tool_rounds:
                # Preserve exact model turn (including any thoughtSignature)
                contents.append({"role": "model", "parts": parts})
                response_parts: list[dict[str, Any]] = []
                for fc in function_calls:
                    fn_name = str(fc["name"])
                    raw_args = fc.get("args")
                    fn_args = raw_args if isinstance(raw_args, dict) else {}
                    used_tools.append(fn_name)
                    try:
                        tool_output = tool_executor(fn_name, fn_args)
                    except Exception as exc:
                        logger.exception("Lỗi khi chạy tool '%s'", fn_name)
                        tool_output = f"Lỗi khi thực thi công cụ {fn_name}: {exc}"
                    response_parts.append(
                        {
                            "functionResponse": {
                                "name": fn_name,
                                "response": {"result": tool_output},
                            }
                        }
                    )
                contents.append({"role": "user", "parts": response_parts})
                continue

            reply_text = _extract_text_parts(parts)
            if not reply_text:
                raise GeminiChatError("Gemini trả về nội dung rỗng.")

            return ChatResult(
                text=reply_text,
                model=active_model,
                used_tools=tuple(used_tools),
            )

        raise GeminiChatError("Đã vượt quá số vòng gọi công cụ cho phép.")

    def _post_with_fallback(
        self,
        payload: dict[str, Any],
        *,
        preferred_model: str,
    ) -> tuple[dict[str, Any], str]:
        candidates = build_gemini_model_candidates(preferred_model)
        last_error = "Không thể kết nối Gemini API."

        for model_name in candidates:
            url = f"{GEMINI_API_BASE}/{model_name}:generateContent"
            try:
                response = self._session.post(
                    url,
                    params={"key": self._api_key},
                    json=payload,
                    timeout=self._timeout,
                )
            except requests.RequestException as exc:
                last_error = f"Lỗi kết nối Gemini ({model_name}): {exc}"
                logger.warning("%s", last_error)
                continue

            if response.status_code == 200:
                try:
                    return response.json(), model_name
                except ValueError as exc:
                    last_error = f"Gemini trả về JSON không hợp lệ ({model_name}): {exc}"
                    logger.warning("%s", last_error)
                    continue

            if response.status_code in {401, 403}:
                logger.error("Gemini API từ chối xác thực (%s).", response.status_code)
                raise GeminiChatError("GEMINI_API_KEY không hợp lệ hoặc không có quyền truy cập.")

            if response.status_code in RETRYABLE_GEMINI_HTTP_STATUSES:
                logger.warning(
                    "Gemini model '%s' trả về lỗi %s, thử model dự phòng kế tiếp.",
                    model_name,
                    response.status_code,
                )
                last_error = f"HTTP {response.status_code} ({model_name})"
                continue

            last_error = f"HTTP {response.status_code}: {response.text[:200]}"
            logger.error("Lỗi Gemini API (%s): %s", model_name, last_error)
            break

        raise GeminiChatError(last_error)
