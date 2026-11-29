"""Gemini Function Calling declarations and dispatcher bridging to existing bot commands."""

from __future__ import annotations

import logging
from typing import Any

from bot.core.commands import CommandRouter
from bot.features.ai_chat.formatter import strip_html_tags

logger = logging.getLogger(__name__)

TOOL_DECLARATIONS: list[dict[str, Any]] = [
    {
        "name": "get_weather",
        "description": "Xem dự báo thời tiết hiện tại, mưa, nhiệt độ, UV, AQI và tư vấn mang áo mưa.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "city": {
                    "type": "STRING",
                    "description": "Tên thành phố muốn xem (bỏ trống để dùng thành phố mặc định của người dùng).",
                },
            },
        },
    },
    {
        "name": "get_gold_price",
        "description": "Kiểm tra giá vàng SJC mua vào / bán ra hiện tại và so với mục tiêu.",
        "parameters": {
            "type": "OBJECT",
            "properties": {},
        },
    },
    {
        "name": "get_lunar_date",
        "description": "Tra cứu lịch âm dương Việt Nam, ngày tốt/xấu Hoàng Đạo, Rằm, Mùng 1 và ngày lễ sắp tới.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "mode": {
                    "type": "STRING",
                    "description": "Chế độ: 'date' (xem/đổi 1 ngày cụ thể), 'upcoming' (xem Rằm/Mùng 1/ngày lễ sắp tới), 'good' (xem ngày Hoàng Đạo sắp tới).",
                    "enum": ["date", "upcoming", "good"],
                },
                "date_expr": {
                    "type": "STRING",
                    "description": "Ngày cần tra cứu khi mode='date', ví dụ '25/12/2026' hoặc '15/08 am' (bỏ trống để xem hôm nay).",
                },
                "days": {
                    "type": "INTEGER",
                    "description": "Số ngày nhìn tới khi mode là 'upcoming' hoặc 'good' (ví dụ 14 hoặc 30).",
                },
            },
        },
    },
    {
        "name": "list_reminders",
        "description": "Xem danh sách nhắc việc, lịch hẹn hoặc đếm ngược các sự kiện sắp tới của người dùng.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "mode": {
                    "type": "STRING",
                    "description": "'all' để xem tất cả nhắc việc, 'countdown' để xem đếm ngược sự kiện sắp tới.",
                    "enum": ["all", "countdown"],
                },
            },
        },
    },
    {
        "name": "add_reminder",
        "description": "Tạo một nhắc việc hoặc sự kiện đếm ngược mới cho người dùng.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "date_expr": {
                    "type": "STRING",
                    "description": "Ngày nhắc việc theo định dạng DD/MM/YYYY hoặc DD/MM (ví dụ '25/12/2026', '01/05').",
                },
                "time_expr": {
                    "type": "STRING",
                    "description": "Giờ nhắc (tuỳ chọn) theo định dạng HH:MM, ví dụ '09:00' hoặc '14:30'.",
                },
                "title": {
                    "type": "STRING",
                    "description": "Nội dung ngắn gọn của nhắc việc.",
                },
                "repeat": {
                    "type": "STRING",
                    "description": "Chu kỳ lặp lại (tuỳ chọn).",
                    "enum": ["none", "daily", "weekly", "monthly", "yearly"],
                },
            },
            "required": ["date_expr", "title"],
        },
    },
    {
        "name": "delete_reminder",
        "description": "Xoá một nhắc việc theo ID số hoặc xoá tất cả mục đã quá hạn ('expired').",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "target": {
                    "type": "STRING",
                    "description": "ID số của nhắc việc (ví dụ '3') hoặc 'expired'.",
                },
            },
            "required": ["target"],
        },
    },
    {
        "name": "get_morning_news",
        "description": "Lấy và tóm tắt các tin tức nổi bật mới nhất từ báo chí Việt Nam.",
        "parameters": {
            "type": "OBJECT",
            "properties": {},
        },
    },
    {
        "name": "get_daily_vocab",
        "description": "Lấy một bộ từ vựng tiếng Anh mới kèm nghĩa và ví dụ.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "topic": {
                    "type": "STRING",
                    "description": "Chủ đề từ vựng: 'it', 'communication', 'ielts', hoặc 'mixed'.",
                    "enum": ["it", "communication", "ielts", "mixed"],
                },
                "count": {
                    "type": "INTEGER",
                    "description": "Số lượng từ muốn học (1 đến 5).",
                },
            },
        },
    },
    {
        "name": "get_study_status",
        "description": "Xem tiến độ học tập, thống kê hoặc lộ trình các bài học của người dùng.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "view": {
                    "type": "STRING",
                    "description": "'stats' (thống kê điểm & chuỗi ngày), 'roadmap' (lộ trình bài học), 'status' (trạng thái chung).",
                    "enum": ["stats", "roadmap", "status"],
                },
            },
        },
    },
    {
        "name": "get_morning_briefing",
        "description": "Lấy bản tin tổng hợp nhanh (thời tiết + giá vàng + nhắc việc + tin tức).",
        "parameters": {
            "type": "OBJECT",
            "properties": {},
        },
    },
    {
        "name": "get_work_digest",
        "description": "Tổng hợp công việc, tin nhắn được tag, deadline và điểm quan trọng từ các nhóm Telegram công việc đang theo dõi.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "hours": {
                    "type": "INTEGER",
                    "description": "Số giờ nhìn lại gần nhất (tuỳ chọn, ví dụ 12, 24, 48). Bỏ trống để dùng mặc định.",
                },
                "group": {
                    "type": "STRING",
                    "description": "Tên hoặc ID một nhóm cụ thể cần lọc (tuỳ chọn, bỏ trống để tổng hợp tất cả nhóm đang theo dõi).",
                },
            },
        },
    },
    {
        "name": "list_work_groups",
        "description": "Xem danh sách các nhóm Telegram mà tài khoản người dùng đang tham gia và trạng thái đang theo dõi tổng hợp công việc.",
        "parameters": {
            "type": "OBJECT",
            "properties": {},
        },
    },
    {
        "name": "search_work_messages",
        "description": "Tìm kiếm tin nhắn theo từ khóa (mã ticket, tên tính năng, người, chủ đề...) xuyên suốt lịch sử các nhóm Telegram công việc đang theo dõi.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "query": {
                    "type": "STRING",
                    "description": "Từ khóa cần tìm (ví dụ 'TS-6535', 'golive', 'grooming', 'Redis').",
                },
                "days": {
                    "type": "INTEGER",
                    "description": "Giới hạn số ngày gần nhất (tuỳ chọn; bỏ trống để tìm trong toàn bộ lịch sử).",
                },
            },
            "required": ["query"],
        },
    },
]


class BotToolDispatcher:
    """Executes Gemini function calls by delegating to registered CommandRouter commands."""

    def __init__(self, router: CommandRouter, chat_id: str) -> None:
        self._router = router
        self._chat_id = chat_id

    def execute(self, name: str, args: dict[str, Any]) -> str:
        """Dispatch a tool call and return plain-text result for Gemini to synthesize."""
        logger.info("AI Chat gọi tool '%s' với args=%s", name, args)

        if name == "get_weather":
            city = str(args.get("city") or "").strip()
            return self._invoke("weather", city)

        if name == "get_gold_price":
            return self._invoke("gold_check")

        if name == "get_lunar_date":
            mode = str(args.get("mode") or "date").strip().lower()
            if mode == "upcoming":
                days = args.get("days")
                return self._invoke("lunar_upcoming", str(int(days)) if days else "")
            if mode == "good":
                days = args.get("days")
                return self._invoke("lunar_good", str(int(days)) if days else "")
            date_expr = str(args.get("date_expr") or "").strip()
            return self._invoke("lunar", date_expr)

        if name == "list_reminders":
            mode = str(args.get("mode") or "all").strip().lower()
            cmd = "countdown" if mode == "countdown" else "remind_list"
            return self._invoke(cmd)

        if name == "add_reminder":
            date_expr = str(args.get("date_expr") or "").strip()
            time_expr = str(args.get("time_expr") or "").strip()
            title = str(args.get("title") or "").strip()
            repeat = str(args.get("repeat") or "").strip().lower()
            if not date_expr or not title:
                return "Thiếu ngày hoặc nội dung nhắc việc."
            parts = [date_expr]
            if time_expr:
                parts.append(time_expr)
            parts.append(title)
            if repeat in {"daily", "weekly", "monthly", "yearly"}:
                parts.append(f"#{repeat}")
            return self._invoke("remind_add", " ".join(parts))

        if name == "delete_reminder":
            target = str(args.get("target") or "").strip()
            if not target:
                return "Thiếu ID nhắc việc cần xoá."
            return self._invoke("remind_del", target)

        if name == "get_morning_news":
            return self._invoke("news_now")

        if name == "get_daily_vocab":
            topic = str(args.get("topic") or "").strip().lower()
            count = args.get("count")
            parts: list[str] = []
            if topic:
                parts.append(topic)
            if count:
                try:
                    n = max(1, min(5, int(count)))
                    parts.append(str(n))
                except (TypeError, ValueError):
                    pass
            return self._invoke("vocab_now", " ".join(parts))

        if name == "get_study_status":
            view = str(args.get("view") or "stats").strip().lower()
            cmd_map = {
                "stats": "study_stats",
                "roadmap": "study_roadmap",
                "status": "study_status",
            }
            return self._invoke(cmd_map.get(view, "study_stats"))

        if name == "get_morning_briefing":
            return self._invoke("briefing")

        if name == "get_work_digest":
            parts: list[str] = []
            hours = args.get("hours")
            if hours is not None:
                try:
                    h = max(1, min(168, int(hours)))
                    parts.append(f"{h}h")
                except (TypeError, ValueError):
                    pass
            group = str(args.get("group") or "").strip()
            if group:
                parts.append(group)
            return self._invoke("work", " ".join(parts))

        if name == "list_work_groups":
            return self._invoke("work_groups")

        if name == "search_work_messages":
            query = str(args.get("query") or "").strip()
            if not query:
                return "Thiếu từ khóa cần tìm."
            days = args.get("days")
            prefix = ""
            if days is not None:
                try:
                    d = max(1, min(365, int(days)))
                    prefix = f"{d}d "
                except (TypeError, ValueError):
                    pass
            return self._invoke("work_search", f"{prefix}{query}".strip())

        return f"Không hỗ trợ công cụ '{name}'."

    def _invoke(self, command: str, args: str = "") -> str:
        result = self._router.invoke_command(command, args=args, chat_id=self._chat_id)
        if result is None:
            return f"Tính năng '/{command}' hiện chưa được kích hoạt."
        return strip_html_tags(result)
