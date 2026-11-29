#!/usr/bin/env python3
"""One-time interactive login helper to generate TELETHON_SESSION and list Telegram group IDs.

Usage:
    python scripts/telethon_login.py
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from bot.config import _load_dotenv


async def _run_login() -> None:
    try:
        from telethon import TelegramClient
        from telethon.sessions import StringSession
    except ImportError:
        print("Lỗi: Chưa cài thư viện 'telethon'. Hãy chạy: pip install -r requirements.txt")
        sys.exit(1)

    _load_dotenv(ROOT_DIR / ".env")

    raw_api_id = os.getenv("TELETHON_API_ID", "").strip()
    if not raw_api_id:
        raw_api_id = input("Nhập TELETHON_API_ID (lấy tại https://my.telegram.org): ").strip()
    try:
        api_id = int(raw_api_id)
    except ValueError:
        print("Lỗi: TELETHON_API_ID phải là số nguyên.")
        sys.exit(1)

    api_hash = os.getenv("TELETHON_API_HASH", "").strip()
    if not api_hash:
        api_hash = input("Nhập TELETHON_API_HASH: ").strip()
    if not api_hash:
        print("Lỗi: Thiếu TELETHON_API_HASH.")
        sys.exit(1)

    print("\nĐang kết nối Telegram để đăng nhập (chỉ đọc, tạo StringSession)...")
    async with TelegramClient(StringSession(), api_id, api_hash) as client:
        session_str = client.session.save()
        me = await client.get_me()
        me_name = f"{getattr(me, 'first_name', '') or ''} (@{getattr(me, 'username', '') or ''})".strip()

        print("\n" + "=" * 72)
        print(f"ĐĂNG NHẬP THÀNH CÔNG: {me_name}")
        print("=" * 72)
        print("\nCopy 3 dòng dưới đây vào file .env hoặc GitHub Secrets (GIỮ BÍ MẬT TUYỆT ĐỐI):\n")
        print(f"TELETHON_API_ID={api_id}")
        print(f"TELETHON_API_HASH={api_hash}")
        print(f"TELETHON_SESSION={session_str}")

        print("\n" + "=" * 72)
        print("DANH SÁCH NHÓM / KÊNH BẠN ĐANG THAM GIA:")
        print("=" * 72)
        count = 0
        async for dialog in client.iter_dialogs():
            if not (dialog.is_group or dialog.is_channel):
                continue
            kind = "Kênh" if (dialog.is_channel and not dialog.is_group) else "Nhóm"
            print(f"  {dialog.id:>16}  |  [{kind}] {dialog.name}")
            count += 1
        if count == 0:
            print("  (Không tìm thấy nhóm hoặc kênh nào)")
        print("\nGợi ý: Copy các ID nhóm công việc bạn muốn theo dõi vào WORK_GROUP_IDS (cách nhau bởi dấu phẩy).")
        print("Ví dụ: WORK_GROUP_IDS=-1001234567890,-1009876543210\n")


def main() -> None:
    try:
        asyncio.run(_run_login())
    except KeyboardInterrupt:
        print("\nĐã huỷ.")
        sys.exit(130)


if __name__ == "__main__":
    main()
