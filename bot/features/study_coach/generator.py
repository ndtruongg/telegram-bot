"""Gemini AI content generator for study_coach (roadmap, daily bundle + Mermaid, weekly quiz)."""

from __future__ import annotations

import json
import logging
import re
from typing import Any, Sequence

import requests

from bot.config import (
    DEFAULT_GEMINI_MODEL,
    FALLBACK_GEMINI_MODELS,
    RETRYABLE_GEMINI_HTTP_STATUSES,
    build_gemini_model_candidates,
)
from bot.features.study_coach.models import (
    DailyPackage,
    QuizQuestion,
    RoadmapItem,
    WeeklyLessonSummary,
    clean_mermaid_code,
)

logger = logging.getLogger(__name__)

GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta/models"

_CODE_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)
_ALLOWED_HTML_TAGS = {"b", "i", "u", "s", "code", "pre", "blockquote"}
_TAG_RE = re.compile(r"<(/?)([a-zA-Z0-9]+)(?:\s[^>]*)?>")


class StudyGeneratorError(RuntimeError):
    """Raised when Gemini AI fails to generate valid study content."""


def sanitize_telegram_html(text: str) -> str:
    """Keep only Telegram-safe HTML tags and escape stray tags/brackets."""
    if not text:
        return ""

    def _replace_tag(match: re.Match[str]) -> str:
        slash, tag = match.group(1), match.group(2).lower()
        if tag in _ALLOWED_HTML_TAGS:
            return f"<{slash}{tag}>"
        if tag == "br":
            return "\n"
        return ""

    cleaned = _TAG_RE.sub(_replace_tag, text).strip()
    return cleaned


def _candidate_models(preferred: str) -> list[str]:
    return build_gemini_model_candidates(preferred)


def _call_gemini_json(
    prompt: str,
    *,
    api_key: str,
    model: str = DEFAULT_GEMINI_MODEL,
    timeout: int = 30,
    temperature: float = 0.4,
    max_output_tokens: int = 3000,
    session: requests.Session | None = None,
) -> Any:
    """Invoke Gemini REST API with JSON response mode and automatic model fallback."""
    cleaned_key = (api_key or "").strip()
    if not cleaned_key:
        raise StudyGeneratorError(
            "Chưa cấu hình GEMINI_API_KEY nên chưa thể tạo giáo trình và câu hỏi AI."
        )

    http = session or requests.Session()
    last_error: str = "Không nhận được phản hồi hợp lệ từ Gemini API."

    payload: dict[str, Any] = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": temperature,
            "maxOutputTokens": max_output_tokens,
            "responseMimeType": "application/json",
        },
    }

    for candidate_model in _candidate_models(model):
        url = f"{GEMINI_API_BASE}/{candidate_model}:generateContent"
        try:
            response = http.post(
                url,
                params={"key": cleaned_key},
                json=payload,
                timeout=timeout,
            )
            if response.status_code != 200:
                last_error = f"Gemini HTTP {response.status_code}: {response.text[:250]}"
                if response.status_code in (401, 403):
                    logger.error(
                        "Gemini API từ chối xác thực (%s) — dừng thử các model dự phòng.",
                        response.status_code,
                    )
                    break
                if response.status_code in RETRYABLE_GEMINI_HTTP_STATUSES:
                    logger.warning(
                        "Gemini model '%s' trả về lỗi %s, tự động thử model dự phòng kế tiếp.",
                        candidate_model,
                        response.status_code,
                    )
                    continue
                logger.warning(
                    "Gemini model '%s' trả về lỗi %s không thể retry: %s",
                    candidate_model,
                    response.status_code,
                    response.text[:200],
                )
                break

            data = response.json()
            candidates = data.get("candidates") or []
            if not candidates:
                last_error = "Gemini không trả về candidate nào."
                continue

            parts = candidates[0].get("content", {}).get("parts") or []
            raw_text = "".join(
                str(part.get("text", "")) for part in parts if isinstance(part, dict)
            ).strip()
            if not raw_text:
                last_error = "Gemini trả về nội dung rỗng."
                continue

            cleaned_json = _CODE_FENCE_RE.sub("", raw_text).strip()
            try:
                return json.loads(cleaned_json)
            except json.JSONDecodeError as exc:
                last_error = f"JSON không hợp lệ từ Gemini: {exc}"
                logger.warning("Lỗi parse JSON từ model '%s': %s", candidate_model, exc)
                continue
        except requests.RequestException as exc:
            last_error = f"Lỗi kết nối Gemini API: {exc}"
            logger.warning("Lỗi kết nối Gemini model '%s': %s", candidate_model, exc)

    raise StudyGeneratorError(last_error)


def generate_roadmap(
    topic: str,
    *,
    api_key: str,
    model: str = DEFAULT_GEMINI_MODEL,
    num_lessons: int = 20,
    timeout: int = 30,
    session: requests.Session | None = None,
) -> list[RoadmapItem]:
    """Generate a structured beginner-to-practical lesson roadmap for the requested topic."""
    safe_topic = topic.strip()
    if not safe_topic:
        raise StudyGeneratorError("Chủ đề học tập không được để trống.")

    prompt = (
        f"Bạn là chuyên gia sư phạm công nghệ và thiết kế giáo trình micro-learning.\n"
        f"Hãy tạo một lộ trình học ngắn gọn gồm đúng {num_lessons} bài cho chủ đề: \"{safe_topic}\".\n"
        f"Yêu cầu:\n"
        f"- Đi từ nền tảng cốt lõi đến thực hành ứng dụng, mỗi bài vừa đủ học trong 2-3 phút buổi sáng.\n"
        f"- Nếu chủ đề có ghi phiên bản cụ thể (ví dụ Godot 4, Python 3.12, React 19...), bám chính xác phiên bản đó.\n"
        f"- Viết hoàn toàn bằng tiếng Việt tự nhiên, giữ nguyên thuật ngữ kỹ thuật tiếng Anh phổ biến.\n"
        f"- Trả về JSON với cấu trúc:\n"
        f'{{"lessons": [{{"title": "Tên bài ngắn gọn (<= 60 ký tự)", "focus": "1 câu mô tả trọng tâm cần nắm"}}]}}\n'
    )

    data = _call_gemini_json(
        prompt,
        api_key=api_key,
        model=model,
        timeout=timeout,
        temperature=0.35,
        max_output_tokens=2000,
        session=session,
    )
    raw_lessons = data.get("lessons") if isinstance(data, dict) else data
    if not isinstance(raw_lessons, list):
        raise StudyGeneratorError("Gemini không trả về danh sách bài học hợp lệ.")

    roadmap: list[RoadmapItem] = []
    for idx, item in enumerate(raw_lessons):
        parsed = RoadmapItem.from_dict(item, fallback_index=idx)
        if parsed is not None:
            roadmap.append(RoadmapItem(index=len(roadmap), title=parsed.title, focus=parsed.focus))

    if len(roadmap) < 3:
        raise StudyGeneratorError("Lộ trình AI tạo ra quá ngắn, vui lòng thử lại.")

    return roadmap


def generate_daily_package(
    topic: str,
    lesson: RoadmapItem,
    *,
    date_str: str,
    weak_points: Sequence[str] = (),
    api_key: str,
    model: str = DEFAULT_GEMINI_MODEL,
    timeout: int = 35,
    session: requests.Session | None = None,
) -> DailyPackage:
    """Generate morning theory + optional Mermaid diagram + afternoon & evening quizzes in 1 call."""
    weak_hint = ""
    if weak_points:
        joined = "; ".join(weak_points[-5:])
        weak_hint = (
            f"Các điểm người học từng nhầm gần đây (nếu liên quan thì khéo léo nhắc lại): {joined}.\n"
        )

    prompt = (
        f"Bạn là gia sư AI dạy micro-learning qua Telegram cho môn: \"{topic}\".\n"
        f"Hôm nay là Bài {lesson.index + 1}: \"{lesson.title}\" (Trọng tâm: {lesson.focus}).\n"
        f"{weak_hint}\n"
        f"Hãy tạo trọn gói nội dung cho hôm nay bằng tiếng Việt (giữ thuật ngữ kỹ thuật tiếng Anh), trả về JSON đúng schema:\n"
        f"{{\n"
        f'  "theory_html": "Bài lý thuyết ngắn gọn đọc trong 2-3 phút (tối đa ~1800 ký tự). '
        f"Chỉ dùng các thẻ HTML hỗ trợ bởi Telegram: <b>, <i>, <code>, <pre>. "
        f"Gồm 3 phần rõ ràng: (1) Khái niệm cốt lõi, (2) Ví dụ thực tế/code ngắn trong <pre><code>...</code></pre> (escape &lt; &gt; trong code), "
        f'(3) 1 lỗi người mới hay gặp.",\n'
        f'  "diagram_mermaid": "Mã sơ đồ Mermaid ngắn gọn (dùng flowchart TD/LR, sequenceDiagram hoặc stateDiagram-v2, tối đa 10 node, nhãn ngắn không chứa ký tự đặc biệt gây lỗi cú pháp) minh họa cấu trúc/luồng của bài hôm nay. Nếu bài không cần sơ đồ thì để chuỗi rỗng.",\n'
        f'  "diagram_caption": "Chú thích 1 câu ngắn cho sơ đồ (để rỗng nếu không có sơ đồ).",\n'
        f'  "key_takeaways": ["3 ý chính cực ngắn để dùng tổng hợp cuối tuần"],\n'
        f'  "afternoon_questions": [\n'
        f"    {{\n"
        f'      "question": "Câu hỏi trắc nghiệm kiểm tra hiểu bài buổi sáng (2 câu)",\n'
        f'      "options": ["Đáp án A", "Đáp án B", "Đáp án C", "Đáp án D"],\n'
        f'      "correct_index": 0,\n'
        f'      "explanation": "Giải thích ngắn gọn 1-2 câu vì sao đáp án này đúng",\n'
        f'      "concept": "Tên khái niệm ngắn (<= 40 ký tự)"\n'
        f"    }}\n"
        f"  ],\n"
        f'  "evening_questions": [\n'
        f"    {{\n"
        f'      "question": "Câu hỏi ứng dụng/tình huống hoặc đọc đoạn code ngắn đoán kết quả (2 câu, khác câu buổi chiều)",\n'
        f'      "options": ["Đáp án A", "Đáp án B", "Đáp án C", "Đáp án D"],\n'
        f'      "correct_index": 1,\n'
        f'      "explanation": "Giải thích ngắn gọn 1-2 câu",\n'
        f'      "concept": "Tên khái niệm ngắn (<= 40 ký tự)"\n'
        f"    }}\n"
        f"  ]\n"
        f"}}\n"
        f"Lưu ý quan trọng: Mỗi đáp án trong options KHÔNG tự thêm tiền tố 'A.', 'B.' vì bot sẽ tự gắn nhãn A/B/C/D. "
        f"Đảm bảo correct_index nằm trong 0..3 và đúng sự thật kỹ thuật 100%."
    )

    data = _call_gemini_json(
        prompt,
        api_key=api_key,
        model=model,
        timeout=timeout,
        temperature=0.4,
        max_output_tokens=3200,
        session=session,
    )
    if not isinstance(data, dict):
        raise StudyGeneratorError("Gemini trả về định dạng bài học ngày không hợp lệ.")

    theory_html = sanitize_telegram_html(str(data.get("theory_html", "")))
    if not theory_html:
        raise StudyGeneratorError("Gemini không tạo được nội dung lý thuyết cho bài hôm nay.")

    afternoon_qs = [
        parsed
        for item in (data.get("afternoon_questions") or [])
        if (parsed := QuizQuestion.from_dict(item)) is not None
    ][:3]
    evening_qs = [
        parsed
        for item in (data.get("evening_questions") or [])
        if (parsed := QuizQuestion.from_dict(item)) is not None
    ][:3]

    if not afternoon_qs or not evening_qs:
        raise StudyGeneratorError("Gemini không tạo đủ câu hỏi trắc nghiệm chiều/tối.")

    raw_takeaways = data.get("key_takeaways")
    takeaways = (
        [str(t).strip() for t in raw_takeaways if str(t).strip()][:5]
        if isinstance(raw_takeaways, list)
        else []
    )
    diagram_mermaid = clean_mermaid_code(data.get("diagram_mermaid", ""))
    diagram_caption = str(data.get("diagram_caption", "")).strip() if diagram_mermaid else ""

    return DailyPackage(
        date=date_str,
        lesson_index=lesson.index,
        lesson_title=lesson.title,
        theory_html=theory_html,
        diagram_mermaid=diagram_mermaid,
        diagram_caption=diagram_caption,
        key_takeaways=takeaways,
        afternoon_questions=afternoon_qs,
        evening_questions=evening_qs,
    )


def generate_weekly_quiz(
    topic: str,
    weekly_summaries: Sequence[WeeklyLessonSummary],
    *,
    weak_points: Sequence[str] = (),
    num_questions: int = 6,
    api_key: str,
    model: str = DEFAULT_GEMINI_MODEL,
    timeout: int = 35,
    session: requests.Session | None = None,
) -> list[QuizQuestion]:
    """Generate a comprehensive weekend multiple-choice quiz from the week's lessons & weak points."""
    if not weekly_summaries:
        raise StudyGeneratorError("Tuần này chưa có bài học nào để tạo đề tổng hợp.")

    lesson_lines = []
    for item in weekly_summaries:
        keys = f" — Ý chính: {'; '.join(item.key_takeaways)}" if item.key_takeaways else ""
        lesson_lines.append(f"- Bài {item.lesson_index + 1}: {item.title}{keys}")
    lessons_block = "\n".join(lesson_lines)

    weak_block = ""
    if weak_points:
        weak_block = (
            "\nƯu tiên ra ít nhất 2 câu xoáy vào các điểm người học từng làm sai:\n"
            + "\n".join(f"- {wp}" for wp in weak_points[-8:])
            + "\n"
        )

    prompt = (
        f"Bạn là gia sư AI môn \"{topic}\".\n"
        f"Hãy tạo bài trắc nghiệm tổng hợp cuối tuần gồm đúng {num_questions} câu hỏi bám sát các bài đã học trong tuần:\n"
        f"{lessons_block}\n"
        f"{weak_block}\n"
        f"Yêu cầu:\n"
        f"- Kết hợp câu hỏi hiểu khái niệm, tình huống thực tế và đọc code ngắn (nếu phù hợp).\n"
        f"- Viết bằng tiếng Việt tự nhiên, giữ thuật ngữ chuyên ngành tiếng Anh.\n"
        f"- Không tự thêm tiền tố 'A.', 'B.' vào các lựa chọn trong options.\n"
        f"- Trả về JSON đúng schema:\n"
        f'{{"questions": [{{"question": "...", "options": ["...", "...", "...", "..."], '
        f'"correct_index": 0, "explanation": "Giải thích ngắn gọn 1-2 câu", "concept": "Khái niệm ngắn"}}]}}\n'
    )

    data = _call_gemini_json(
        prompt,
        api_key=api_key,
        model=model,
        timeout=timeout,
        temperature=0.4,
        max_output_tokens=2800,
        session=session,
    )
    raw_questions = data.get("questions") if isinstance(data, dict) else data
    if not isinstance(raw_questions, list):
        raise StudyGeneratorError("Gemini không trả về danh sách câu hỏi cuối tuần hợp lệ.")

    questions = [
        parsed
        for item in raw_questions
        if (parsed := QuizQuestion.from_dict(item)) is not None
    ][: max(1, num_questions)]

    if not questions:
        raise StudyGeneratorError("Không tạo được câu hỏi hợp lệ cho bài trắc nghiệm cuối tuần.")

    return questions
