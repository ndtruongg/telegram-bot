"""AI Study Coach feature: morning theory + Mermaid diagram, afternoon/evening recall quizzes, weekend review."""

from __future__ import annotations

import html
import logging
import uuid
from datetime import datetime, timedelta
from typing import Any, Callable, Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from bot.config import StudyCoachConfig
from bot.core.commands import CallbackContext, CommandContext, CommandRouter
from bot.core.feature import BaseFeature
from bot.core.github_vars import GitHubVariablesClient
from bot.core.state import StateStore
from bot.core.telegram_client import TelegramClient
from bot.features.study_coach.generator import (
    StudyGeneratorError,
    generate_daily_package,
    generate_roadmap,
    generate_weekly_quiz,
)
from bot.features.study_coach.models import (
    ActiveQuizSession,
    DailyPackage,
    QuizQuestion,
    RoadmapItem,
    StudyState,
    WeeklyLessonSummary,
    build_mermaid_image_url,
    deserialize_study_state,
    serialize_study_state,
)

logger = logging.getLogger(__name__)

_OPTION_LABELS = ("A", "B", "C", "D")
_TELEGRAM_MAX_LEN = 4096
_TELEGRAM_CAPTION_MAX_LEN = 1024
_CALLBACK_PREFIX = "study:"

_WEEKDAY_LABELS_VI = {
    0: "Thứ 2",
    1: "Thứ 3",
    2: "Thứ 4",
    3: "Thứ 5",
    4: "Thứ 6",
    5: "Thứ 7",
    6: "Chủ nhật",
}

_KIND_HEADERS = {
    "afternoon": "🧠 <b>KIỂM TRA CHIỀU</b>",
    "evening": "🌙 <b>CỦNG CỐ BUỔI TỐI</b>",
    "weekly": "🏆 <b>TRẮC NGHIỆM TỔNG HỢP CUỐI TUẦN</b>",
}

RoadmapGeneratorFn = Callable[[str], list[RoadmapItem]]
DailyGeneratorFn = Callable[[str, RoadmapItem, str, Sequence[str]], DailyPackage]
WeeklyGeneratorFn = Callable[[str, Sequence[WeeklyLessonSummary], Sequence[str], int], list[QuizQuestion]]


def _truncate_text(text: str, limit: int = _TELEGRAM_MAX_LEN) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 20].rstrip() + "\n\n<i>...(rút gọn)</i>"


class StudyCoachFeature(BaseFeature):
    """Micro-learning AI assistant with structured roadmap, Mermaid diagrams, and A/B/C/D inline quizzes."""

    _GITHUB_VAR_DATA = "STUDY_DATA"
    _STATE_KEY_DATA = "study_state"

    def __init__(
        self,
        telegram: TelegramClient,
        config: StudyCoachConfig,
        state_store: StateStore | None = None,
        github_vars: GitHubVariablesClient | None = None,
        now_provider: Callable[[ZoneInfo], datetime] | None = None,
        roadmap_generator: RoadmapGeneratorFn | None = None,
        daily_generator: DailyGeneratorFn | None = None,
        weekly_generator: WeeklyGeneratorFn | None = None,
    ) -> None:
        super().__init__(telegram)
        self._config = config
        self._state_store = state_store
        self._github_vars = github_vars
        self._now_provider = now_provider or (lambda tz: datetime.now(tz))

        self._roadmap_generator: RoadmapGeneratorFn = roadmap_generator or (
            lambda topic: generate_roadmap(
                topic,
                api_key=self._config.gemini_api_key,
                model=self._config.gemini_model,
                num_lessons=self._config.roadmap_lessons,
            )
        )
        self._daily_generator: DailyGeneratorFn = daily_generator or (
            lambda topic, lesson, date_str, weak_points: generate_daily_package(
                topic,
                lesson,
                date_str=date_str,
                weak_points=weak_points,
                api_key=self._config.gemini_api_key,
                model=self._config.gemini_model,
            )
        )
        self._weekly_generator: WeeklyGeneratorFn = weekly_generator or (
            lambda topic, summaries, weak_points, num_q: generate_weekly_quiz(
                topic,
                summaries,
                weak_points=weak_points,
                num_questions=num_q,
                api_key=self._config.gemini_api_key,
                model=self._config.gemini_model,
            )
        )

        self._cached_state: StudyState | None = self._load_initial_state()

    @property
    def name(self) -> str:
        return "study_coach"

    @property
    def interval_seconds(self) -> int:
        return self._config.check_interval

    def _get_timezone(self) -> ZoneInfo:
        try:
            return ZoneInfo(self._config.timezone)
        except ZoneInfoNotFoundError:
            logger.warning(
                "Múi giờ '%s' không hợp lệ, dùng mặc định Asia/Ho_Chi_Minh.",
                self._config.timezone,
            )
            return ZoneInfo("Asia/Ho_Chi_Minh")

    def _load_initial_state(self) -> StudyState | None:
        if self._state_store is not None:
            saved = self._state_store.get(self.name, self._STATE_KEY_DATA)
            parsed = deserialize_study_state(saved)
            if parsed is not None:
                return parsed
        return deserialize_study_state(self._config.study_data_json)

    def load_state(self, *, refresh_from_github: bool = False) -> StudyState | None:
        """Return active StudyState, optionally refreshing from GitHub Variable STUDY_DATA."""
        if refresh_from_github and self._github_vars is not None:
            raw_val = self._github_vars.get_variable(self._GITHUB_VAR_DATA)
            if raw_val is not None:
                parsed = deserialize_study_state(raw_val)
                if parsed is not None:
                    self._cached_state = parsed
                    if self._state_store is not None:
                        self._state_store.set(self.name, self._STATE_KEY_DATA, parsed.to_dict())
                    return parsed
        return self._cached_state

    def save_state(self, state: StudyState) -> tuple[bool, str]:
        """Persist StudyState to local StateStore and GitHub Variable STUDY_DATA."""
        self._cached_state = state
        if self._state_store is not None:
            self._state_store.set(self.name, self._STATE_KEY_DATA, state.to_dict())

        if self._github_vars is not None:
            serialized = serialize_study_state(state)
            ok = self._github_vars.set_variable(self._GITHUB_VAR_DATA, serialized)
            if not ok:
                return (
                    False,
                    "⚠️ Đã xử lý nhưng không thể đồng bộ lên GitHub Variable <code>STUDY_DATA</code>.",
                )
            return True, f"GitHub Variable (<code>{html.escape(self._github_vars.repository)}</code>)"

        return True, "cục bộ (chưa cấu hình GitHub Variable)"

    @staticmethod
    def _to_minutes(hour: int, minute: int) -> int:
        return hour * 60 + minute

    @staticmethod
    def _iso_week_key(now: datetime) -> str:
        iso = now.isocalendar()
        return f"{iso.year}-W{iso.week:02d}"

    # ------------------------------------------------------------------
    # Scheduled execution
    # ------------------------------------------------------------------

    def execute(self) -> None:
        """Run scheduled study_coach check (morning theory, afternoon/evening quiz, weekend review)."""
        tz = self._get_timezone()
        now = self._now_provider(tz)
        state = self.load_state(refresh_from_github=True)
        if state is None or state.paused:
            return

        now_minutes = self._to_minutes(now.hour, now.minute)
        today_str = now.strftime("%Y-%m-%d")
        weekday = now.weekday()

        # 1. Weekend comprehensive review quiz (default Sunday 10:00)
        if weekday == self._config.weekly_day:
            weekly_minutes = self._to_minutes(*self._config.weekly_time)
            week_key = self._iso_week_key(now)
            if (
                now_minutes >= weekly_minutes
                and state.stats.last_weekly_quiz_week != week_key
                and state.weekly_summaries
            ):
                self._start_and_send_weekly_quiz(state, week_key=week_key)
            return

        # 2. Morning theory (Mon-Sat, default 08:00)
        morning_minutes = self._to_minutes(*self._config.morning_time)
        if now_minutes >= morning_minutes:
            has_today_morning = (
                state.today_package is not None
                and state.today_package.date == today_str
                and state.today_package.morning_sent
            )
            if not has_today_morning:
                if state.current_lesson_index < len(state.roadmap):
                    self._deliver_morning_lesson(state, today_str=today_str)
                return

        # 3. Afternoon recall quiz (default 15:00)
        afternoon_minutes = self._to_minutes(*self._config.afternoon_time)
        if (
            now_minutes >= afternoon_minutes
            and state.today_package is not None
            and state.today_package.date == today_str
            and not state.today_package.afternoon_sent
            and state.today_package.afternoon_questions
        ):
            self._start_and_send_daily_quiz(state, kind="afternoon")
            return

        # 4. Evening reinforcement quiz (default 20:30)
        evening_minutes = self._to_minutes(*self._config.evening_time)
        if (
            now_minutes >= evening_minutes
            and state.today_package is not None
            and state.today_package.date == today_str
            and not state.today_package.evening_sent
            and state.today_package.evening_questions
        ):
            self._start_and_send_daily_quiz(state, kind="evening")

    # ------------------------------------------------------------------
    # Lesson & Quiz delivery helpers
    # ------------------------------------------------------------------

    def _deliver_morning_lesson(
        self,
        state: StudyState,
        *,
        today_str: str,
        chat_id: str | None = None,
    ) -> tuple[bool, str]:
        if state.current_lesson_index >= len(state.roadmap):
            return False, "🎉 Bạn đã hoàn thành toàn bộ lộ trình hiện tại! Gõ /study_start để học môn mới."

        lesson = state.roadmap[state.current_lesson_index]
        try:
            package = self._daily_generator(
                state.topic,
                lesson,
                today_str,
                tuple(state.weak_points),
            )
        except StudyGeneratorError as exc:
            logger.error("Không tạo được bài học ngày '%s': %s", lesson.title, exc)
            return False, f"⚠️ Không thể tạo bài học hôm nay: {html.escape(str(exc))}"

        package.morning_sent = True
        state.today_package = package
        state.record_weekly_summary(
            WeeklyLessonSummary(
                date=today_str,
                lesson_index=lesson.index,
                title=lesson.title,
                key_takeaways=tuple(package.key_takeaways),
            )
        )
        state.current_lesson_index += 1
        self.save_state(state)

        # Optional Mermaid diagram PNG (graceful fallback if rendering fails)
        if package.diagram_mermaid:
            img_url = build_mermaid_image_url(package.diagram_mermaid)
            if img_url:
                caption = (
                    f"🗺️ <b>Sơ đồ minh họa — Bài {lesson.index + 1}: {html.escape(lesson.title)}</b>"
                )
                if package.diagram_caption:
                    caption += f"\n<i>{html.escape(package.diagram_caption)}</i>"
                sent_photo = self.telegram.send_photo(
                    img_url,
                    caption=_truncate_text(caption, _TELEGRAM_CAPTION_MAX_LEN),
                    chat_id=chat_id,
                )
                if not sent_photo:
                    logger.warning(
                        "Không gửi được ảnh sơ đồ Mermaid cho bài '%s', tiếp tục gửi lý thuyết text.",
                        lesson.title,
                    )

        total_lessons = len(state.roadmap)
        afternoon_label = f"{self._config.afternoon_time[0]:02d}:{self._config.afternoon_time[1]:02d}"
        evening_label = f"{self._config.evening_time[0]:02d}:{self._config.evening_time[1]:02d}"
        header = (
            f"📚 <b>BÀI {lesson.index + 1}/{total_lessons}: {html.escape(lesson.title)}</b>\n"
            f"<i>Môn: {html.escape(state.topic)}</i>\n\n"
        )
        footer = (
            f"\n\n⏰ <i>Hẹn gặp lại lúc {afternoon_label} (kiểm tra nhanh) &amp; {evening_label} (củng cố). "
            f"Muốn làm ngay gõ /study_now.</i>"
        )
        full_text = _truncate_text(header + package.theory_html + footer)
        self.telegram.send_message(full_text, chat_id=chat_id, disable_web_page_preview=True)
        return True, ""

    def _start_and_send_daily_quiz(
        self,
        state: StudyState,
        *,
        kind: str,
        chat_id: str | None = None,
    ) -> bool:
        package = state.today_package
        if package is None:
            return False

        questions = (
            package.afternoon_questions if kind == "afternoon" else package.evening_questions
        )
        if not questions:
            return False

        session = ActiveQuizSession(
            session_id=uuid.uuid4().hex[:8],
            kind=kind,
            title=f"Bài {package.lesson_index + 1}: {package.lesson_title}",
            questions=list(questions),
        )
        state.active_quiz = session
        if kind == "afternoon":
            package.afternoon_sent = True
        else:
            package.evening_sent = True
        self.save_state(state)

        self._send_quiz_question(session, question_index=0, chat_id=chat_id)
        return True

    def _start_and_send_weekly_quiz(
        self,
        state: StudyState,
        *,
        week_key: str | None = None,
        chat_id: str | None = None,
    ) -> tuple[bool, str]:
        if not state.weekly_summaries:
            return False, "📭 Tuần này chưa có bài học nào để tổng hợp. Hãy học ít nhất 1 bài bằng /study_now nhé."

        try:
            questions = self._weekly_generator(
                state.topic,
                tuple(state.weekly_summaries),
                tuple(state.weak_points),
                self._config.weekly_questions,
            )
        except StudyGeneratorError as exc:
            logger.error("Không tạo được đề trắc nghiệm cuối tuần: %s", exc)
            return False, f"⚠️ Không thể tạo đề cuối tuần: {html.escape(str(exc))}"

        session = ActiveQuizSession(
            session_id=uuid.uuid4().hex[:8],
            kind="weekly",
            title=f"Tổng hợp tuần ({len(state.weekly_summaries)} bài) — {state.topic}",
            questions=list(questions),
        )
        state.active_quiz = session
        if week_key:
            state.stats.last_weekly_quiz_week = week_key
        self.save_state(state)

        self._send_quiz_question(session, question_index=0, chat_id=chat_id)
        return True, ""

    @staticmethod
    def _format_quiz_question_html(session: ActiveQuizSession, question_index: int) -> str:
        q = session.questions[question_index]
        total = len(session.questions)
        header = _KIND_HEADERS.get(session.kind, "📝 <b>TRẮC NGHIỆM</b>")
        lines = [
            f"{header} — <b>Câu {question_index + 1}/{total}</b>",
            f"<i>{html.escape(session.title)}</i>",
            "",
            html.escape(q.question),
            "",
        ]
        for idx, opt in enumerate(q.options):
            label = _OPTION_LABELS[idx] if idx < len(_OPTION_LABELS) else str(idx + 1)
            lines.append(f"<b>{label}.</b> {html.escape(opt)}")
        return "\n".join(lines)

    @staticmethod
    def _build_quiz_keyboard(session: ActiveQuizSession, question_index: int) -> dict[str, Any]:
        q = session.questions[question_index]
        buttons = []
        for idx in range(len(q.options)):
            label = _OPTION_LABELS[idx] if idx < len(_OPTION_LABELS) else str(idx + 1)
            buttons.append(
                {
                    "text": label,
                    "callback_data": f"{_CALLBACK_PREFIX}a:{session.session_id}:{question_index}:{idx}",
                }
            )
        return {"inline_keyboard": [buttons]}

    def _send_quiz_question(
        self,
        session: ActiveQuizSession,
        question_index: int,
        chat_id: str | None = None,
    ) -> bool:
        text = self._format_quiz_question_html(session, question_index)
        markup = self._build_quiz_keyboard(session, question_index)
        return self.telegram.send_message(
            text,
            chat_id=chat_id,
            disable_web_page_preview=True,
            reply_markup=markup,
        )

    def _update_streak(self, state: StudyState, today_str: str) -> None:
        last_date = state.stats.last_active_date
        if last_date == today_str:
            return
        if last_date:
            try:
                prev_dt = datetime.strptime(last_date, "%Y-%m-%d").date()
                curr_dt = datetime.strptime(today_str, "%Y-%m-%d").date()
                if curr_dt == prev_dt + timedelta(days=1):
                    state.stats.streak_days += 1
                else:
                    state.stats.streak_days = 1
            except ValueError:
                state.stats.streak_days = 1
        else:
            state.stats.streak_days = 1
        state.stats.last_active_date = today_str

    # ------------------------------------------------------------------
    # Telegram Commands & Callback registration
    # ------------------------------------------------------------------

    def register_commands(self, router: CommandRouter) -> None:
        router.register(
            command="study_start",
            usage="/study_start <chủ đề>",
            description="Tạo lộ trình học mới (VD: /study_start Godot 4 GDScript 2D)",
            handler=self._cmd_start,
        )
        router.register(
            command="study_roadmap",
            description="Xem lộ trình các bài học và tiến độ hiện tại",
            handler=self._cmd_roadmap,
        )
        router.register(
            command="study_now",
            description="Nhận ngay bài lý thuyết hoặc câu hỏi tiếp theo hôm nay",
            handler=self._cmd_now,
        )
        router.register(
            command="study_quiz",
            description="Làm ngay bài trắc nghiệm tổng hợp các bài đã học trong tuần",
            handler=self._cmd_quiz,
        )
        router.register(
            command="study_next",
            description="Chuyển sang và học ngay bài tiếp theo trong lộ trình",
            handler=self._cmd_next,
        )
        router.register(
            command="study_stats",
            description="Xem tiến độ học, tỷ lệ đúng, chuỗi ngày và điểm cần ôn",
            handler=self._cmd_stats,
        )
        router.register(
            command="study_pause",
            description="Tạm dừng lịch nhắc học tự động",
            handler=self._cmd_pause,
        )
        router.register(
            command="study_resume",
            description="Tiếp tục lịch nhắc học tự động",
            handler=self._cmd_resume,
        )
        router.register(
            command="study_status",
            description="Xem lịch gửi và trạng thái tính năng trợ lý học tập",
            handler=self._cmd_status,
        )
        router.register_callback(_CALLBACK_PREFIX, self._handle_callback)

    def _cmd_start(self, ctx: CommandContext) -> str:
        topic = ctx.args.strip()
        if not topic:
            return (
                "📘 <b>Bắt đầu môn học mới</b>\n"
                "Cú pháp: <code>/study_start &lt;chủ đề muốn học&gt;</code>\n\n"
                "Ví dụ:\n"
                "• <code>/study_start Godot 4 GDScript làm game 2D cơ bản</code>\n"
                "• <code>/study_start Docker và Kubernetes cho backend dev</code>"
            )

        try:
            roadmap = self._roadmap_generator(topic)
        except StudyGeneratorError as exc:
            return f"⚠️ Không thể tạo lộ trình cho <b>{html.escape(topic)}</b>:\n{html.escape(str(exc))}"

        tz = self._get_timezone()
        today_str = self._now_provider(tz).strftime("%Y-%m-%d")
        new_state = StudyState(
            topic=topic,
            created_at=today_str,
            roadmap=roadmap,
            current_lesson_index=0,
            paused=False,
        )
        ok, sync_note = self.save_state(new_state)

        preview_lines = [
            f"  {item.index + 1}. {html.escape(item.title)}" for item in roadmap[:6]
        ]
        if len(roadmap) > 6:
            preview_lines.append(f"  <i>... và {len(roadmap) - 6} bài nữa (xem đủ bằng /study_roadmap)</i>")

        morning = f"{self._config.morning_time[0]:02d}:{self._config.morning_time[1]:02d}"
        afternoon = f"{self._config.afternoon_time[0]:02d}:{self._config.afternoon_time[1]:02d}"
        evening = f"{self._config.evening_time[0]:02d}:{self._config.evening_time[1]:02d}"
        weekly_day = _WEEKDAY_LABELS_VI.get(self._config.weekly_day, "Chủ nhật")
        weekly_time = f"{self._config.weekly_time[0]:02d}:{self._config.weekly_time[1]:02d}"

        sync_line = f"💾 Đồng bộ: {sync_note}" if ok else sync_note
        return (
            f"🎓 <b>ĐÃ TẠO LỘ TRÌNH HỌC MỚI!</b>\n"
            f"• <b>Môn học:</b> {html.escape(topic)}\n"
            f"• <b>Tổng số bài:</b> {len(roadmap)} bài\n\n"
            f"🗺️ <b>Xem trước lộ trình:</b>\n"
            + "\n".join(preview_lines)
            + f"\n\n⏰ <b>Lịch học tự động:</b>\n"
            f"• Sáng {morning}: Lý thuyết ngắn + sơ đồ minh họa\n"
            f"• Chiều {afternoon}: Trắc nghiệm nhanh (2 câu)\n"
            f"• Tối {evening}: Củng cố tình huống (2 câu)\n"
            f"• {weekly_day} {weekly_time}: Tổng hợp cuối tuần ({self._config.weekly_questions} câu)\n\n"
            f"👉 Gõ /study_now để học luôn <b>Bài 1</b> ngay bây giờ!\n"
            f"{sync_line}"
        )

    def _cmd_roadmap(self, _ctx: CommandContext) -> str:
        state = self.load_state(refresh_from_github=True)
        if state is None:
            return "📭 Bạn chưa khởi tạo môn học nào. Gõ <code>/study_start &lt;chủ đề&gt;</code> để bắt đầu!"

        lines = [
            f"🗺️ <b>LỘ TRÌNH HỌC: {html.escape(state.topic)}</b>",
            f"Tiến độ: <b>{min(state.current_lesson_index, len(state.roadmap))}/{len(state.roadmap)}</b> bài",
            "",
        ]
        for item in state.roadmap:
            if item.index < state.current_lesson_index:
                icon = "✅"
            elif item.index == state.current_lesson_index:
                icon = "👉"
            else:
                icon = "⬜"
            lines.append(f"{icon} <b>Bài {item.index + 1}:</b> {html.escape(item.title)}")

        return _truncate_text("\n".join(lines))

    def _cmd_now(self, ctx: CommandContext) -> str:
        state = self.load_state(refresh_from_github=True)
        if state is None:
            return "📭 Bạn chưa khởi tạo môn học nào. Gõ <code>/study_start &lt;chủ đề&gt;</code> để bắt đầu!"

        tz = self._get_timezone()
        today_str = self._now_provider(tz).strftime("%Y-%m-%d")

        # 1. If today's morning lesson hasn't been delivered yet -> deliver it
        has_today = state.today_package is not None and state.today_package.date == today_str
        if not has_today or not state.today_package.morning_sent:  # type: ignore[union-attr]
            ok, err = self._deliver_morning_lesson(state, today_str=today_str, chat_id=ctx.chat_id)
            return "" if ok else err

        # 2. If afternoon quiz hasn't been sent -> send it
        pkg = state.today_package
        assert pkg is not None
        if not pkg.afternoon_sent and pkg.afternoon_questions:
            self._start_and_send_daily_quiz(state, kind="afternoon", chat_id=ctx.chat_id)
            return ""

        # 3. If evening quiz hasn't been sent -> send it
        if not pkg.evening_sent and pkg.evening_questions:
            self._start_and_send_daily_quiz(state, kind="evening", chat_id=ctx.chat_id)
            return ""

        return (
            f"✅ Bạn đã hoàn thành đủ cả 3 phiên (Sáng / Chiều / Tối) của <b>Bài {pkg.lesson_index + 1}</b> hôm nay!\n"
            f"• Muốn học trước bài tiếp theo: gõ /study_next\n"
            f"• Muốn làm đề tổng hợp tuần: gõ /study_quiz"
        )

    def _cmd_next(self, ctx: CommandContext) -> str:
        state = self.load_state(refresh_from_github=True)
        if state is None:
            return "📭 Bạn chưa khởi tạo môn học nào. Gõ <code>/study_start &lt;chủ đề&gt;</code> để bắt đầu!"

        tz = self._get_timezone()
        today_str = self._now_provider(tz).strftime("%Y-%m-%d")
        ok, err = self._deliver_morning_lesson(state, today_str=today_str, chat_id=ctx.chat_id)
        return "" if ok else err

    def _cmd_quiz(self, ctx: CommandContext) -> str:
        state = self.load_state(refresh_from_github=True)
        if state is None:
            return "📭 Bạn chưa khởi tạo môn học nào. Gõ <code>/study_start &lt;chủ đề&gt;</code> để bắt đầu!"

        ok, err = self._start_and_send_weekly_quiz(state, chat_id=ctx.chat_id)
        return "" if ok else err

    def _cmd_stats(self, _ctx: CommandContext) -> str:
        state = self.load_state(refresh_from_github=True)
        if state is None:
            return "📭 Bạn chưa khởi tạo môn học nào. Gõ <code>/study_start &lt;chủ đề&gt;</code> để bắt đầu!"

        st = state.stats
        accuracy = (st.total_correct / st.total_answered * 100.0) if st.total_answered > 0 else 0.0
        done_lessons = min(state.current_lesson_index, len(state.roadmap))
        status_label = "⏸️ Đang tạm dừng" if state.paused else "▶️ Đang học"

        lines = [
            f"📊 <b>THỐNG KÊ HỌC TẬP</b>",
            f"• <b>Môn học:</b> {html.escape(state.topic)}",
            f"• <b>Trạng thái:</b> {status_label}",
            f"• <b>Tiến độ lộ trình:</b> {done_lessons}/{len(state.roadmap)} bài",
            f"• <b>Số bài chờ tổng hợp tuần này:</b> {len(state.weekly_summaries)} bài",
            f"• <b>Trắc nghiệm:</b> {st.total_correct}/{st.total_answered} câu đúng ({accuracy:.0f}%)",
            f"• <b>Chuỗi ngày học:</b> 🔥 {st.streak_days} ngày",
        ]
        if st.weekly_scores:
            lines.append(f"• <b>Điểm tổng hợp gần đây:</b> {', '.join(st.weekly_scores[-4:])}")
        if state.weak_points:
            lines.append("")
            lines.append("⚠️ <b>Các điểm cần ôn lại:</b>")
            for wp in state.weak_points[-5:]:
                lines.append(f"  • {html.escape(wp)}")

        return "\n".join(lines)

    def _cmd_pause(self, _ctx: CommandContext) -> str:
        state = self.load_state(refresh_from_github=True)
        if state is None:
            return "📭 Hiện chưa có khóa học nào để tạm dừng."
        state.paused = True
        self.save_state(state)
        return f"⏸️ Đã tạm dừng lịch nhắc học môn <b>{html.escape(state.topic)}</b>.\nGõ /study_resume bất cứ lúc nào để học tiếp."

    def _cmd_resume(self, _ctx: CommandContext) -> str:
        state = self.load_state(refresh_from_github=True)
        if state is None:
            return "📭 Hiện chưa có khóa học nào. Gõ <code>/study_start &lt;chủ đề&gt;</code> để bắt đầu."
        state.paused = False
        self.save_state(state)
        return f"▶️ Đã bật lại lịch nhắc học môn <b>{html.escape(state.topic)}</b>!"

    def _cmd_status(self, _ctx: CommandContext) -> str:
        state = self.load_state(refresh_from_github=True)
        morning = f"{self._config.morning_time[0]:02d}:{self._config.morning_time[1]:02d}"
        afternoon = f"{self._config.afternoon_time[0]:02d}:{self._config.afternoon_time[1]:02d}"
        evening = f"{self._config.evening_time[0]:02d}:{self._config.evening_time[1]:02d}"
        weekly_day = _WEEKDAY_LABELS_VI.get(self._config.weekly_day, "Chủ nhật")
        weekly_time = f"{self._config.weekly_time[0]:02d}:{self._config.weekly_time[1]:02d}"
        ai_status = f"Gemini ({self._config.gemini_model})" if self._config.gemini_api_key else "❌ Chưa có GEMINI_API_KEY"
        course_line = (
            f"{html.escape(state.topic)} ({'Tạm dừng' if state.paused else 'Đang học'})"
            if state
            else "Chưa khởi tạo (/study_start)"
        )
        return (
            f"🎓 <b>TRẠNG THÁI TRỢ LÝ HỌC TẬP AI</b>\n"
            f"• <b>Tính năng:</b> {'✅ Đang bật' if self._config.enabled else '⏸️ Đang tắt'}\n"
            f"• <b>Môn học hiện tại:</b> {course_line}\n"
            f"• <b>AI Engine:</b> {html.escape(ai_status)}\n"
            f"• <b>Sơ đồ minh họa:</b> Mermaid → PNG (mermaid.ink)\n"
            f"• <b>Lịch hằng ngày (T2–T7):</b> Sáng {morning} | Chiều {afternoon} | Tối {evening}\n"
            f"• <b>Tổng hợp cuối tuần:</b> {weekly_day} lúc {weekly_time} ({self._config.weekly_questions} câu)\n"
            f"• <b>Múi giờ:</b> {html.escape(self._config.timezone)}"
        )

    # ------------------------------------------------------------------
    # Inline Keyboard Callback handler
    # ------------------------------------------------------------------

    def _handle_callback(self, ctx: CallbackContext) -> str | None:
        # Expected format: study:a:<session_id>:<q_idx>:<opt_idx>
        parts = ctx.data.split(":")
        if len(parts) != 5 or parts[0] != "study" or parts[1] != "a":
            self.telegram.answer_callback_query(ctx.callback_query_id, text="Dữ liệu nút bấm không hợp lệ.")
            return None

        _, _, session_id, raw_q_idx, raw_opt_idx = parts
        try:
            q_idx = int(raw_q_idx)
            opt_idx = int(raw_opt_idx)
        except ValueError:
            self.telegram.answer_callback_query(ctx.callback_query_id, text="Dữ liệu câu hỏi không hợp lệ.")
            return None

        state = self.load_state(refresh_from_github=True)
        if state is None or state.active_quiz is None:
            self.telegram.answer_callback_query(
                ctx.callback_query_id,
                text="Phiên trắc nghiệm này đã kết thúc hoặc hết hạn.",
            )
            return None

        session = state.active_quiz
        if session.session_id != session_id or session.completed or q_idx != session.current_index:
            self.telegram.answer_callback_query(
                ctx.callback_query_id,
                text="Câu hỏi này đã được trả lời rồi!",
            )
            return None

        if q_idx < 0 or q_idx >= len(session.questions):
            self.telegram.answer_callback_query(ctx.callback_query_id, text="Chỉ số câu hỏi không hợp lệ.")
            return None

        question = session.questions[q_idx]
        if opt_idx < 0 or opt_idx >= len(question.options):
            self.telegram.answer_callback_query(ctx.callback_query_id, text="Đáp án không hợp lệ.")
            return None

        is_correct = opt_idx == question.correct_index
        chosen_label = _OPTION_LABELS[opt_idx]
        correct_label = _OPTION_LABELS[question.correct_index]

        # Update session & stats
        state.stats.total_answered += 1
        if is_correct:
            session.correct_count += 1
            state.stats.total_correct += 1
        elif question.concept:
            state.add_weak_point(question.concept)

        tz = self._get_timezone()
        today_str = self._now_provider(tz).strftime("%Y-%m-%d")
        self._update_streak(state, today_str)

        session.current_index += 1
        just_completed = session.current_index >= len(session.questions)
        if just_completed:
            session.completed = True
            if session.kind == "weekly":
                score_str = f"{session.correct_count}/{len(session.questions)}"
                state.stats.weekly_scores.append(score_str)
                # Reset weekly summaries after completing the weekly review
                state.weekly_summaries = []

        self.save_state(state)

        # 1. Acknowledge callback immediately
        self.telegram.answer_callback_query(
            ctx.callback_query_id,
            text="✅ Chính xác!" if is_correct else f"❌ Chưa đúng! Đáp án: {correct_label}",
        )

        # 2. Edit answered message to show result + explanation and remove buttons
        base_html = self._format_quiz_question_html(session, q_idx)
        if is_correct:
            verdict = f"\n\n✅ <b>Bạn chọn {chosen_label} — Chính xác!</b>"
        else:
            verdict = f"\n\n❌ <b>Bạn chọn {chosen_label} — Đáp án đúng là {correct_label}.</b>"
        explain = (
            f"\n💡 <i>{html.escape(question.explanation)}</i>"
            if question.explanation
            else ""
        )
        if ctx.message_id is not None:
            self.telegram.edit_message_text(
                text=_truncate_text(base_html + verdict + explain),
                chat_id=ctx.chat_id,
                message_id=ctx.message_id,
                reply_markup={"inline_keyboard": []},
            )

        # 3. Advance to next question or send summary
        if not just_completed:
            self._send_quiz_question(session, session.current_index, chat_id=ctx.chat_id)
        else:
            total = len(session.questions)
            pct = (session.correct_count / total * 100.0) if total else 0.0
            if pct >= 80:
                cheer = "🔥 Rất chắc kiến thức!"
            elif pct >= 50:
                cheer = "👍 Khá tốt, ôn nhẹ lại các câu nhầm nhé!"
            else:
                cheer = "💪 Không sao, bot đã ghi nhớ các ý sai để ôn lại cho bạn!"

            summary_lines = [
                f"🎯 <b>HOÀN THÀNH PHIÊN TRẮC NGHIỆM</b>",
                f"• <b>Kết quả:</b> {session.correct_count}/{total} câu đúng ({pct:.0f}%)",
                f"• <b>Chuỗi ngày học:</b> 🔥 {state.stats.streak_days} ngày",
                f"• {cheer}",
            ]
            if session.kind == "weekly" and state.weak_points:
                summary_lines.append("")
                summary_lines.append("📌 <b>Điểm cần lưu ý tuần tới:</b>")
                for wp in state.weak_points[-4:]:
                    summary_lines.append(f"  • {html.escape(wp)}")

            self.telegram.send_message(
                "\n".join(summary_lines),
                chat_id=ctx.chat_id,
                disable_web_page_preview=True,
            )

        return None
