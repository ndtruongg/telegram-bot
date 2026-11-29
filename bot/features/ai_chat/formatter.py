"""Markdown-to-Telegram-HTML conversion and HTML stripping helpers."""

from __future__ import annotations

import html
import re

_FENCED_CODE_RE = re.compile(r"```(?:[a-zA-Z0-9_+-]+)?\n?(.*?)```", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
_LINK_RE = re.compile(r"\[([^\]]+)\]\((https?://[^\s)]+)\)")
_BOLD_RE = re.compile(r"\*\*(.+?)\*\*", re.DOTALL)
_STRIKE_RE = re.compile(r"~~(.+?)~~", re.DOTALL)
_ITALIC_RE = re.compile(r"(?<!\w)\*([^*\n]+?)\*(?!\w)")
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+)$", re.MULTILINE)
_HTML_TAG_RE = re.compile(r"<[^>]+>")


def markdown_to_telegram_html(text: str) -> str:
    """Convert common Markdown constructs from Gemini into Telegram-safe HTML."""
    raw = (text or "").strip()
    if not raw:
        return ""

    placeholders: dict[str, str] = {}

    def _stash(rendered_html: str) -> str:
        token = f"\x00TGPH{len(placeholders)}\x00"
        placeholders[token] = rendered_html
        return token

    # 1. Extract fenced code blocks first so their contents stay untouched
    def _replace_fenced(match: re.Match[str]) -> str:
        code = match.group(1).strip("\n")
        return _stash(f"<pre>{html.escape(code)}</pre>")

    working = _FENCED_CODE_RE.sub(_replace_fenced, raw)

    # 2. Extract inline code spans
    def _replace_inline(match: re.Match[str]) -> str:
        return _stash(f"<code>{html.escape(match.group(1))}</code>")

    working = _INLINE_CODE_RE.sub(_replace_inline, working)

    # 3. Extract Markdown links [label](https://...)
    def _replace_link(match: re.Match[str]) -> str:
        label = html.escape(match.group(1))
        url = html.escape(match.group(2), quote=True)
        return _stash(f'<a href="{url}">{label}</a>')

    working = _LINK_RE.sub(_replace_link, working)

    # 4. Escape all remaining raw HTML characters
    working = html.escape(working)

    # 5. Convert headings, bold, strikethrough, italic
    working = _HEADING_RE.sub(lambda m: f"<b>{m.group(2).strip()}</b>", working)
    working = _BOLD_RE.sub(r"<b>\1</b>", working)
    working = _STRIKE_RE.sub(r"<s>\1</s>", working)
    working = _ITALIC_RE.sub(r"<i>\1</i>", working)

    # 6. Restore stashed HTML fragments
    for token, rendered in placeholders.items():
        working = working.replace(token, rendered)

    return working


def strip_html_tags(text: str, max_chars: int = 3500) -> str:
    """Strip Telegram HTML tags and unescape entities so AI tools read clean text."""
    cleaned = _HTML_TAG_RE.sub("", text or "")
    cleaned = html.unescape(cleaned).strip()
    if len(cleaned) > max_chars:
        cleaned = cleaned[:max_chars].rstrip() + "\n...(đã rút gọn)"
    return cleaned
