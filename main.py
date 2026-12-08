import asyncio
import hashlib
import json
import logging
import os
import sys
import time
from pathlib import Path

from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

BASE_DIR = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).parent
STATE_DIR = Path(os.getenv("RAILWAY_VOLUME_MOUNT_PATH") or BASE_DIR)
STATE_FILE = STATE_DIR / "state.json"
logger = logging.getLogger(__name__)
bot = Bot(os.environ["TOKEN"])
dp = Dispatcher()
state_lock = asyncio.Lock()
current_user_id = None
current_user_name = None
entered_at = None
status_message = None
status_dirty = False
retry_at = 0
reminder_task = None
enter_keyboard = InlineKeyboardMarkup(inline_keyboard=[[
    InlineKeyboardButton(text="🟢 Увійти в банк", callback_data="enter")
]])
exit_keyboard = InlineKeyboardMarkup(inline_keyboard=[[
    InlineKeyboardButton(text="🔴 Вийти з банку", callback_data="exit")
]])


def save_state():
    data = {
        "current_user_id": current_user_id,
        "current_user_name": current_user_name,
        "entered_at": entered_at,
        "status_message": status_message,
    }
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    temporary = STATE_FILE.with_suffix(".tmp")
    with temporary.open("w", encoding="utf-8") as file:
        json.dump(data, file, ensure_ascii=False)
        file.flush()
        os.fsync(file.fileno())
    temporary.replace(STATE_FILE)


def load_state():
    global current_user_id, current_user_name, entered_at, status_message, status_dirty
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        legacy_file = BASE_DIR / "state.json"
        if legacy_file == STATE_FILE or not legacy_file.exists():
            save_state()
            logger.info("Initialized bank state at %s", STATE_FILE)
            return
        data = json.loads(legacy_file.read_text(encoding="utf-8"))
    current_user_id = data.get("current_user_id")
    current_user_name = data.get("current_user_name")
    entered_at = data.get("entered_at")
    status_message = data.get("status_message")
    status_dirty = status_message is not None
    save_state()
    fingerprint = hashlib.sha256(STATE_FILE.read_bytes()).hexdigest()[:16]
    logger.info("Loaded bank state from %s (sha256=%s)", STATE_FILE, fingerprint)


def status_content():
    if current_user_id is None:
        return "🟢 Банк вільний", enter_keyboard
    if entered_at is not None and time.time() - entered_at >= 15 * 60:
        return f"⏰ У банку понад 15 хвилин: {current_user_name}", exit_keyboard
    return f"🔴 У банку: {current_user_name}", exit_keyboard


async def sync_status():
    """Called with state_lock held, including during background retries."""
    global status_dirty, retry_at
    if status_message is None or time.time() < retry_at:
        return
    text, keyboard = status_content()
    try:
        await bot.edit_message_text(
            chat_id=status_message[0], message_id=status_message[1],
            text=text, reply_markup=keyboard,
        )
    except TelegramRetryAfter as error:
        status_dirty = True
        retry_at = time.time() + error.retry_after
        logger.warning("Status update rate limited; will retry")
        return
    except (TelegramNetworkError, TelegramServerError):
        status_dirty = True
        retry_at = time.time() + 5
        logger.warning("Status update failed; will retry", exc_info=True)
        return
    except TelegramBadRequest as error:
        # A timed-out request may already have updated the Telegram message.
        if "message is not modified" not in error.message.lower():
            raise
    status_dirty = False
    retry_at = 0


async def reconcile_status():
    while True:
        await asyncio.sleep(5)
        async with state_lock:
            if status_dirty:
                try:
                    await sync_status()
                except Exception:
                    logger.exception("Could not reconcile bank status")


async def bank_reminder(user_id, started_at):
    global status_dirty
    await asyncio.sleep(max(0, started_at + 15 * 60 - time.time()))
    async with state_lock:
        status_dirty = True
    await asyncio.sleep(max(0, started_at + 30 * 60 - time.time()))
    while current_user_id == user_id:
        try:
            await bot.send_message(
                user_id,
                "⏰ Ти знаходишся в банку вже понад 30 хвилин.\n"
                "Не забудь перевірити, чи не потрібно вийти з банку.",
            )
        except Exception:
            logger.exception("Could not send personal bank reminder")
        await asyncio.sleep(30 * 60)


def stop_reminder():
    global reminder_task
    if reminder_task is not None:
        reminder_task.cancel()
        reminder_task = None


@dp.message(Command("start"))
async def start(message: Message):
    async with state_lock:
        text, keyboard = status_content()
        await message.answer(text, reply_markup=keyboard)


@dp.callback_query(F.data.in_({"enter", "exit"}))
async def change_status(callback: CallbackQuery):
    global current_user_id, current_user_name, entered_at
    global status_message, status_dirty, reminder_task
    async with state_lock:
        # Also learns the existing pinned message for state files from older versions.
        status_message = [callback.message.chat.id, callback.message.message_id]
        status_dirty = True
        alert = None
        if callback.data == "enter":
            if current_user_id is None:
                current_user_id = callback.from_user.id
                current_user_name = callback.from_user.full_name
                entered_at = time.time()
                stop_reminder()
                reminder_task = asyncio.create_task(bank_reminder(current_user_id, entered_at))
            else:
                alert = f"🔴 Банк вже зайнятий. Зараз у банку: {current_user_name}"
        elif callback.from_user.id == current_user_id:
            current_user_id = None
            current_user_name = None
            entered_at = None
            stop_reminder()
        elif current_user_id is not None:
            alert = "❌ Ви не можете вийти з банку замість іншого користувача."
        save_state()
        await sync_status()
        await callback.answer(text=alert, show_alert=alert is not None)


@dp.message(Command("reset"))
async def reset(message: Message):
    global current_user_id, current_user_name, entered_at, status_dirty
    async with state_lock:
        stop_reminder()
        current_user_id = None
        current_user_name = None
        entered_at = None
        status_dirty = True
        save_state()
        await sync_status()
        await message.answer("🟢 Банк вільний", reply_markup=enter_keyboard)


async def main():
    global reminder_task
    load_state()
    if current_user_id is not None:
        reminder_task = asyncio.create_task(bank_reminder(current_user_id, entered_at or time.time()))
    reconciliation_task = asyncio.create_task(reconcile_status())
    try:
        await dp.start_polling(bot)
    finally:
        reconciliation_task.cancel()
        tasks = [reconciliation_task]
        if reminder_task is not None:
            tasks.append(reminder_task)
        stop_reminder()
        await asyncio.gather(*tasks, return_exceptions=True)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
