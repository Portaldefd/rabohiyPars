

import asyncio
import logging
import sqlite3
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta

from telethon import TelegramClient, functions, types
from telethon.tl.functions.users import GetFullUserRequest
from telethon.errors import SessionPasswordNeededError, AuthRestartError
import aiohttp

PAID_DM_CACHE_TTL = 600  # кэш платных ЛС: 10 минут

# ============================================================
# НАСТРОЙКИ
# ============================================================

API_ID = 37393035
API_HASH = "8c5b698aaa5427ba474f82f552f3c93c"
BOT_TOKEN = "8820928111:AAEwtBbe0_UG3B6ywRORT7qKHkpaCpTs7m0"
NOTIFY_CHAT_ID = -1003787466632

ADMIN_IDS = [8236242494, 8082869330]

CONFIG_FILE = "bot_config.json"
BOT_PAUSED = False
CHANNEL_ONLY = False

CREATOR = "@Fanaaatical"


STARS_PER_TON = 130


CHECK_INTERVAL = 120


MIN_PRICE_STARS = 0
MAX_PRICE_STARS = 0


TRACK_GIFTS = []


EXCLUDE_GIFTS = []


MAX_RARITY_PERCENT = 0


ONLY_FREE_DM = True


MAX_SELLER_LEVEL = 2


MAX_SELLER_GIFTS = 15

SESSION_NAME = "gift_parser_session"
DB_PATH = "gift_market.db"


logging.basicConfig(
    level=logging.INFO,
    format='[%(asctime)s] %(levelname)s: %(message)s',
    datefmt='%H:%M:%S'
)
log = logging.getLogger("GiftParser")


ACTIVE_LISTINGS = {}
PARSER_INSTANCE = None

#
BOT_USERNAME = ""

# ============================================================
# БАЗА ДАННЫХ
# ============================================================

def init_db():
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('''
        CREATE TABLE IF NOT EXISTS seen_listings (
            gift_unique_id TEXT PRIMARY KEY,
            gift_name TEXT,
            gift_num INTEGER,
            price_stars INTEGER,
            seller_id INTEGER,
            first_seen TEXT,
            notified INTEGER DEFAULT 0
        )
    ''')
    c.execute('''
        CREATE TABLE IF NOT EXISTS base_gifts (
            gift_id INTEGER PRIMARY KEY,
            star_count INTEGER,
            total_count INTEGER,
            remaining_count INTEGER,
            title TEXT,
            last_updated TEXT
        )
    ''')
    c.execute('''
        CREATE INDEX IF NOT EXISTS idx_seen_gift_name
        ON seen_listings(gift_name)
    ''')
    conn.commit()
    conn.close()
    log.info("БД инициализирована")


def is_listing_seen(gift_unique_id: str) -> bool:
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("SELECT 1 FROM seen_listings WHERE gift_unique_id = ?", (gift_unique_id,))
    result = c.fetchone()
    conn.close()
    return result is not None


def save_listing(gift_unique_id: str, gift_name: str, gift_num: int,
                 price_stars: int, seller_id: int):
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('''
        INSERT OR IGNORE INTO seen_listings 
        (gift_unique_id, gift_name, gift_num, price_stars, seller_id, first_seen, notified)
        VALUES (?, ?, ?, ?, ?, ?, 1)
    ''', (gift_unique_id, gift_name, gift_num, price_stars, seller_id,
          datetime.now().isoformat()))
    conn.commit()
    conn.close()


def save_base_gift(gift_id: int, star_count: int, total_count: int,
                   remaining_count: int, title: str):
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('''
        INSERT OR REPLACE INTO base_gifts 
        (gift_id, star_count, total_count, remaining_count, title, last_updated)
        VALUES (?, ?, ?, ?, ?, ?)
    ''', (gift_id, star_count, total_count, remaining_count, title,
          datetime.now().isoformat()))
    conn.commit()
    conn.close()


def get_base_gifts():
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("SELECT gift_id, star_count, total_count, remaining_count, title FROM base_gifts")
    rows = c.fetchall()
    conn.close()
    return rows


# ============================================================
# КОНФИГ (пауза/канал)
# ============================================================

def load_config():
    global BOT_PAUSED, CHANNEL_ONLY
    try:
        with open(CONFIG_FILE, "r") as f:
            cfg = json.load(f)
            BOT_PAUSED = cfg.get("paused", False)
            CHANNEL_ONLY = cfg.get("channel_only", False)
    except:
        pass

def save_config():
    with open(CONFIG_FILE, "w") as f:
        json.dump({"paused": BOT_PAUSED, "channel_only": CHANNEL_ONLY}, f)

def cleanup_old_listings(days: int = 7):
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    cutoff = (datetime.now() - timedelta(days=days)).isoformat()
    c.execute("DELETE FROM seen_listings WHERE first_seen < ?", (cutoff,))
    deleted = c.rowcount
    conn.commit()
    conn.close()
    if deleted > 0:
        log.info(f"Очищено {deleted} старых записей")


# ============================================================
# КАСТОМНЫЕ TELEGRAM-ЭМОДЗИ (tg-emoji для текста сообщений)
# ============================================================
_E = {
    "star":         '<tg-emoji emoji-id="5924870095925942277">⭐️</tg-emoji>',
    "gift":         '<tg-emoji emoji-id="6037175527846975726">🎁</tg-emoji>',
    "person":       '<tg-emoji emoji-id="6032693626394382504">👤</tg-emoji>',
    "globe":        '<tg-emoji emoji-id="5776233299424843260">🌐</tg-emoji>',
    "diamond":      '<tg-emoji emoji-id="5427168083074628963">💎</tg-emoji>',
    "sparkle":      '<tg-emoji emoji-id="5325547803936572038">✨</tg-emoji>',
    "tag":          '<tg-emoji emoji-id="5888620056551625531">🏷</tg-emoji>',
    "target":       '<tg-emoji emoji-id="5310278924616356636">🎯</tg-emoji>',
    "coin2":        '<tg-emoji emoji-id="6039802097916974085">🪙</tg-emoji>',
    "search":       '<tg-emoji emoji-id="5893382531037794941">🔎</tg-emoji>',
    "shield":       '<tg-emoji emoji-id="5893365724830765382">🛡</tg-emoji>',
    "bell":         '<tg-emoji emoji-id="5458603043203327669">🔔</tg-emoji>',
    "check":        '<tg-emoji emoji-id="5902002809573740949">✅</tg-emoji>',
    "cross":        '<tg-emoji emoji-id="5210952531676504517">❌</tg-emoji>',
    "confetti":     '<tg-emoji emoji-id="5193018401810822951">🎉</tg-emoji>',
    "link":         '<tg-emoji emoji-id="5902449142575141204">🔗</tg-emoji>',
    "cart":         '<tg-emoji emoji-id="5312361253610475399">🛒</tg-emoji>',
    "eyes":         '<tg-emoji emoji-id="5210956306952758910">👀</tg-emoji>',
    "lightning":    '<tg-emoji emoji-id="5456140674028019486">⚡️</tg-emoji>',
    "trending":     '<tg-emoji emoji-id="5244837092042750681">📈</tg-emoji>',
    "crown":        '<tg-emoji emoji-id="5217822164362739968">👑</tg-emoji>',
    "hammer":       '<tg-emoji emoji-id="5836997023554870252">🔨</tg-emoji>',
    "chart":        '<tg-emoji emoji-id="5190806721286657692">📊</tg-emoji>',
    "megaphone":    '<tg-emoji emoji-id="5424818078833715060">📣</tg-emoji>',
    "money":        '💲',
    "clipboard":    '📋',
    "arrow":        '➡️',
    "clock":        '🕐',
    "lock":         '<tg-emoji emoji-id="5296369303661067030">🔒</tg-emoji>',
}

e = _E  # короткий алиас


def strip_custom_emoji(text: str) -> str:
    """Убирает теги <tg-emoji ...>X</tg-emoji>, оставляя обычный эмодзи X.
    Используется как фоллбэк, если Telegram отклонил кастомные эмодзи."""
    return re.sub(r'<tg-emoji[^>]*>(.*?)</tg-emoji>', r'\1', text, flags=re.DOTALL)


# ============================================================
# TELEGRAM BOT API (отправка / редактирование / ответы на callback)
# ============================================================

async def _bot_request(method: str, payload: dict, timeout: int = 30):
    """Низкоуровневый вызов Bot API. Возвращает dict ответа или None."""
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/{method}"
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(url, json=payload, timeout=timeout) as resp:
                data = await resp.json()
                if not data.get("ok"):
                    log.error(f"{method} -> {resp.status}: {data.get('description')}")
                return data
    except Exception as ex:
        log.error(f"{method} ошибка запроса: {ex}")
        return None


async def send_notification(text: str, buttons: list = None):
    """Отправка сообщения через Bot API. Возвращает message_id или None.
    При ошибке кастомных эмодзи повторяет отправку без них."""
    payload = {
        "chat_id": NOTIFY_CHAT_ID,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if buttons:
        payload["reply_markup"] = {"inline_keyboard": buttons}

    data = await _bot_request("sendMessage", payload)

    # Фоллбэк: если упало из-за кастомных эмодзи — шлём без них
    if data and not data.get("ok"):
        desc = (data.get("description") or "").lower()
        if "emoji" in desc or "entity" in desc:
            payload["text"] = strip_custom_emoji(text)
            data = await _bot_request("sendMessage", payload)

    if data and data.get("ok"):
        log.info("Уведомление отправлено")
        return data["result"]["message_id"]
    return None


async def edit_message(message_id: int, text: str, buttons: list = None):
    payload = {
        "chat_id": NOTIFY_CHAT_ID,
        "message_id": message_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if buttons is not None:
        payload["reply_markup"] = {"inline_keyboard": buttons}

    data = await _bot_request("editMessageText", payload)
    if data and not data.get("ok"):
        desc = (data.get("description") or "").lower()
        if "emoji" in desc or "entity" in desc:
            payload["text"] = strip_custom_emoji(text)
            await _bot_request("editMessageText", payload)


async def answer_callback(callback_id: str, text: str = "", alert: bool = False):
    await _bot_request("answerCallbackQuery", {
        "callback_query_id": callback_id,
        "text": text,
        "show_alert": alert,
    })


async def send_dm(user_id: int, text: str) -> bool:
    """Личное сообщение пользователю. True — успех, False — бот не может писать первым.
    При CHANNEL_ONLY=True — отправляет в канал вместо ЛС."""
    if CHANNEL_ONLY:
        data = await _bot_request("sendMessage", {
            "chat_id": NOTIFY_CHAT_ID,
            "text": f"📨 <b>ЛС (заменено каналом):</b>\n\n{text}",
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        })
        return bool(data and data.get("ok"))
    data = await _bot_request("sendMessage", {
        "chat_id": user_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    })
    if data and not data.get("ok"):
        desc = (data.get("description") or "").lower()
        if "emoji" in desc or "entity" in desc:
            data = await _bot_request("sendMessage", {
                "chat_id": user_id,
                "text": strip_custom_emoji(text),
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            })
    return bool(data and data.get("ok"))


# ============================================================
# ФОРМАТ УВЕДОМЛЕНИЯ (дизайн как на скринах)
# ============================================================

def build_buttons(token: str, gift_link: str, seller_url: str) -> list:
    return [
        [{"text": "✓ Занять", "callback_data": f"claim:{token}"}],
        [
            {"text": "🎁 Открыть лот", "url": gift_link},
            {"text": "👤 Продавец", "url": seller_url},
        ],
    ]


def format_notification(listing: dict) -> tuple:
    """Возвращает (текст, кнопки) для нового листинга."""
    title = listing.get("title") or listing.get("gift_name") or "Unknown"
    slug = listing.get("slug") or ""
    gift_num = listing.get("gift_num", 0)
    stars = listing.get("price", 0)
    ton = listing.get("price_ton", 0)
    model = listing.get("model", "")
    level = listing.get("seller_level", 0)
    premium = listing.get("seller_premium", False)
    is_paid_dm = listing.get("seller_paid_dm", False)
    paid_stars = listing.get("seller_paid_stars", 0)
    seller_username = listing.get("seller_username", "")
    seller_id = listing.get("seller_id", 0)
    token = listing.get("unique_id", "")

    if not slug:
        slug = f"{title.replace(' ', '')}-{gift_num}"
    gift_link = f"https://t.me/nft/{slug}"

    if seller_username:
        seller_disp = f"@{seller_username} ({seller_id})"
        seller_url = f"https://t.me/{seller_username}"
    else:
        seller_disp = f"{listing.get('seller_name') or 'скрыт'} ({seller_id})"
        seller_url = f"tg://user?id={seller_id}"

    msg_status = "бесплатно" if not is_paid_dm else f"платно ({paid_stars} ⭐)"
    prem_status = "Premium" if premium else "Обычный"
    date_str = datetime.now().strftime("%d.%m.%Y %H:%M:%S")

    text = f"{e['confetti']} <b>НОВЫЙ ЛИСТИНГ</b>\n\n"
    text += f"{e['gift']} <b>Гифт:</b> {title}\n"
    text += f"{e['money']} <b>Цена:</b> {stars} {e['star']} / {ton} TON\n"
    if model:
        text += f"{e['clipboard']} <b>Модель:</b> {model}\n"
    text += f"{e['person']} <b>Продавец:</b> {seller_disp}\n"
    text += f"{e['chart']} <b>Level:</b> {level}\n"
    text += f"{e['megaphone']} <b>Сообщения:</b> {msg_status}\n"
    text += f"{e['star']} <b>Статус:</b> {prem_status}\n"
    text += f"{e['arrow']} <a href=\"{gift_link}\">{slug}</a>\n"
    text += f"{e['clock']} {date_str}"

    buttons = build_buttons(token, gift_link, seller_url)
    return text, buttons


def format_claimed(listing: dict, claimer_display: str) -> tuple:
    """Текст и кнопки для занятого лота."""
    base_text, _ = format_notification(listing)
    text = base_text + f"\n\n{e['lock']} <b>Данный лог занят</b>\n"
    text += f"{e['person']} Взято: {claimer_display}"
    token = listing.get("unique_id", "")
    buttons = [[{"text": "✗ Отменить", "callback_data": f"cancel:{token}"}]]
    return text, buttons


def format_claim_dm(listing: dict) -> str:
    """Сообщение в ЛС тому, кто занял лот."""
    title = listing.get("title") or listing.get("gift_name") or "Unknown"
    slug = listing.get("slug") or ""
    gift_num = listing.get("gift_num", 0)
    stars = listing.get("price", 0)
    ton = listing.get("price_ton", 0)
    seller_username = listing.get("seller_username", "")
    seller_id = listing.get("seller_id", 0)
    if not slug:
        slug = f"{title.replace(' ', '')}-{gift_num}"
    gift_link = f"https://t.me/nft/{slug}"
    seller_disp = f"@{seller_username}" if seller_username else f"ID {seller_id}"

    text = f"{e['check']} <b>Вы заняли лот!</b>\n\n"
    text += f"{e['gift']} <b>Гифт:</b> {title}\n"
    text += f"{e['money']} <b>Цена:</b> {stars} {e['star']} / {ton} TON\n"
    text += f"{e['person']} <b>Продавец:</b> {seller_disp} ({seller_id})\n"
    text += f"{e['arrow']} <a href=\"{gift_link}\">{slug}</a>\n\n"
    text += f"{e['bell']} Свяжитесь с продавцом для завершения сделки."
    return text


# ============================================================
# ОБРАБОТКА НАЖАТИЙ КНОПОК (Bot API long polling)
# ============================================================

def _claimer_display(from_user: dict) -> str:
    username = from_user.get("username")
    if username:
        return f"@{username}"
    name = from_user.get("first_name", "")
    if from_user.get("last_name"):
        name += f" {from_user['last_name']}"
    return name or f"ID {from_user.get('id')}"


async def handle_callback(cq: dict):
    data = cq.get("data", "")
    callback_id = cq["id"]
    from_user = cq.get("from", {})
    message = cq.get("message", {})
    message_id = message.get("message_id")

    if ":" not in data:
        await answer_callback(callback_id)
        return

    action, token = data.split(":", 1)
    entry = ACTIVE_LISTINGS.get(token)

    if not entry:
        await answer_callback(callback_id, "Лот не найден или устарел.", alert=True)
        return

    listing = entry["listing"]

    if action == "claim":
        if entry.get("claimed_by"):
            who = entry.get("claimed_by_display", "кто-то")
            await answer_callback(callback_id, f"Лот уже занят: {who}", alert=True)
            return

        claimer_id = from_user.get("id")
        claimer_display = _claimer_display(from_user)
        entry["claimed_by"] = claimer_id
        entry["claimed_by_display"] = claimer_display

        # Помечаем лот занятым (кнопка «Занять» пропадает)
        text, buttons = format_claimed(listing, claimer_display)
        await edit_message(message_id, text, buttons)

        # Пишем в ЛС занявшему
        dm_ok = await send_dm(claimer_id, format_claim_dm(listing))
        await asyncio.sleep(1.5)
        if dm_ok:
            await answer_callback(callback_id, "Вы заняли лот ✅ Детали — в личке у бота.")
        else:
            hint = f"@{BOT_USERNAME}" if BOT_USERNAME else "бота"
            await answer_callback(
                callback_id,
                f"Лот занят за вами ✅\nЧтобы получать детали в ЛС — откройте {hint} и нажмите Start.",
                alert=True,
            )

    elif action == "cancel":
        # Отменить может только тот, кто занял
        if entry.get("claimed_by") and from_user.get("id") != entry["claimed_by"]:
            await answer_callback(callback_id, "Отменить может только тот, кто занял лот.", alert=True)
            return

        entry["claimed_by"] = None
        entry["claimed_by_display"] = None
        text, buttons = format_notification(listing)
        await edit_message(message_id, text, buttons)
        await answer_callback(callback_id, "Лот снова свободен.")
    else:
        await answer_callback(callback_id)


async def handle_command(msg: dict):
    global BOT_PAUSED, CHANNEL_ONLY
    text = (msg.get("text") or "").strip()
    user_id = msg.get("from", {}).get("id")
    chat_id = msg.get("chat", {}).get("id")
    if not text or not user_id:
        return

    if text == "/start":
        role = "админ" if user_id in ADMIN_IDS else "пользователь"
        lines = [
            f"👋 Привет! Tы {role}.",
            f"⏸ Пауза: {'да' if BOT_PAUSED else 'нет'}",
            f"📢 Только канал: {'да' if CHANNEL_ONLY else 'нет'}",
        ]
        if user_id in ADMIN_IDS:
            lines.append("")
            lines.append("Команды:")
            lines.append("/startmon — запустить мониторинг")
            lines.append("/stopmon — остановить мониторинг")
            lines.append("/stop — пауза")
            lines.append("/resume — запустить")
            lines.append("/canne — только канал")
            lines.append("/status — статус")
        await _bot_request("sendMessage", {
            "chat_id": chat_id, "text": "\n".join(lines)
        })

    elif text == "/stop":
        if user_id not in ADMIN_IDS:
            await _bot_request("sendMessage", {"chat_id": chat_id, "text": "⛔ Нет доступа."})
            return
        BOT_PAUSED = True
        save_config()
        await send_notification("⏸ <b>Бот приостановлен</b>\nАдмин остановил парсинг.")
        await _bot_request("sendMessage", {"chat_id": chat_id, "text": "✅ Бот остановлен. /resume — запустить."})
        log.info("Бот остановлен админом")

    elif text == "/resume":
        if user_id not in ADMIN_IDS:
            await _bot_request("sendMessage", {"chat_id": chat_id, "text": "⛔ Нет доступа."})
            return
        BOT_PAUSED = False
        save_config()
        await send_notification("▶️ <b>Бот возобновлён</b>\nАдмин запустил парсинг.")
        await _bot_request("sendMessage", {"chat_id": chat_id, "text": "✅ Бот запущен."})
        log.info("Бот запущен админом")

    elif text == "/canne":
        if user_id not in ADMIN_IDS:
            await _bot_request("sendMessage", {"chat_id": chat_id, "text": "⛔ Нет доступа."})
            return
        CHANNEL_ONLY = not CHANNEL_ONLY
        save_config()
        status = "включён ✅" if CHANNEL_ONLY else "выключен ❌"
        await send_notification(f"📢 <b>Режим «только канал»</b> {status}")
        await _bot_request("sendMessage", {"chat_id": chat_id, "text": f"✅ Режим канала {status}"})
        log.info(f"CHANNEL_ONLY = {CHANNEL_ONLY}")

    elif text == "/status":
        status_lines = [
            f"⏸ Пауза: {'да' if BOT_PAUSED else 'нет'}",
            f"📢 Только канал: {'да' if CHANNEL_ONLY else 'нет'}",
            f"🔔 Канал: {NOTIFY_CHAT_ID}",
            f"📡 Мониторинг: {'активен' if PARSER_INSTANCE and PARSER_INSTANCE.monitor_task and not PARSER_INSTANCE.monitor_task.done() else 'выкл'}",
        ]
        await _bot_request("sendMessage", {"chat_id": chat_id, "text": "\n".join(status_lines)})

    elif text == "/startmon":
        if user_id not in ADMIN_IDS:
            await _bot_request("sendMessage", {"chat_id": chat_id, "text": "⛔ Нет доступа."})
            return
        if not PARSER_INSTANCE or not PARSER_INSTANCE.telethon_ok:
            await _bot_request("sendMessage", {"chat_id": chat_id, "text": "⛔ Telethon не подключён. Запустите скрипт локально для авторизации."})
            return
        started = await PARSER_INSTANCE.start_monitor()
        if started:
            await _bot_request("sendMessage", {"chat_id": chat_id, "text": "▶️ Мониторинг запущен."})
        else:
            await _bot_request("sendMessage", {"chat_id": chat_id, "text": "⚠️ Мониторинг уже запущен."})

    elif text == "/stopmon":
        if user_id not in ADMIN_IDS:
            await _bot_request("sendMessage", {"chat_id": chat_id, "text": "⛔ Нет доступа."})
            return
        if PARSER_INSTANCE:
            await PARSER_INSTANCE.stop_monitor()
        await _bot_request("sendMessage", {"chat_id": chat_id, "text": "⏸ Мониторинг остановлен."})


async def bot_callback_loop():
    """Long polling getUpdates — принимает нажатия inline-кнопок и команды."""
    log.info("Запущен обработчик кнопок и команд (getUpdates)")
    offset = 0
    while True:
        try:
            data = await _bot_request("getUpdates", {
                "offset": offset,
                "timeout": 25,
                "allowed_updates": ["callback_query", "message"],
            }, timeout=35)

            if not data or not data.get("ok"):
                await asyncio.sleep(3)
                continue

            for upd in data["result"]:
                offset = upd["update_id"] + 1
                if "callback_query" in upd:
                    try:
                        await handle_callback(upd["callback_query"])
                    except Exception as ex:
                        log.error(f"Ошибка обработки callback: {ex}")
                elif "message" in upd:
                    try:
                        await handle_command(upd["message"])
                    except Exception as ex:
                        log.error(f"Ошибка обработки команды: {ex}")
        except Exception as ex:
            log.error(f"Ошибка getUpdates: {ex}")
            await asyncio.sleep(3)


# ============================================================
# ПАРСЕР АТРИБУТОВ ГИФТА
# ============================================================

def extract_gift_attributes(gift) -> dict:
    """Извлекает атрибуты коллекционного гифта (модель, бэкдроп, паттерн) + emoji ID"""
    attrs = {
        "model": "",
        "model_rarity": "",
        "model_emoji_id": "",
        "backdrop": "",
        "backdrop_rarity": "",
        "pattern": "",
        "pattern_rarity": "",
        "pattern_emoji_id": "",
    }

    if not hasattr(gift, 'attributes'):
        return attrs

    for attr in gift.attributes:
        attr_type = type(attr).__name__

        if 'Model' in attr_type and 'Id' not in attr_type:
            if hasattr(attr, 'name'):
                attrs["model"] = attr.name
            if hasattr(attr, 'document') and attr.document:
                attrs["model_emoji_id"] = str(attr.document.id)
            if hasattr(attr, 'rarity') and attr.rarity:
                rarity_obj = attr.rarity
                if hasattr(rarity_obj, 'permille'):
                    attrs["model_rarity"] = str(round(rarity_obj.permille / 10, 1))

        if 'Backdrop' in attr_type and 'Id' not in attr_type:
            if hasattr(attr, 'name'):
                attrs["backdrop"] = attr.name
            if hasattr(attr, 'rarity') and attr.rarity:
                rarity_obj = attr.rarity
                if hasattr(rarity_obj, 'permille'):
                    attrs["backdrop_rarity"] = str(round(rarity_obj.permille / 10, 1))

        if 'Pattern' in attr_type and 'Id' not in attr_type:
            if hasattr(attr, 'name'):
                attrs["pattern"] = attr.name
            if hasattr(attr, 'document') and attr.document:
                attrs["pattern_emoji_id"] = str(attr.document.id)
            if hasattr(attr, 'rarity') and attr.rarity:
                rarity_obj = attr.rarity
                if hasattr(rarity_obj, 'permille'):
                    attrs["pattern_rarity"] = str(round(rarity_obj.permille / 10, 1))

        if 'Original' in attr_type:
            if hasattr(attr, 'name') and not attrs["model"]:
                attrs["model"] = attr.name

    return attrs


def extract_resell_price(gift) -> tuple:
    """Возвращает (цена_в_звёздах, цена_в_TON). TON берётся из маркета,
    иначе считается по курсу STARS_PER_TON."""
    stars = 0
    ton = 0.0
    if hasattr(gift, 'resell_amount') and gift.resell_amount:
        for sa in gift.resell_amount:
            sa_type = type(sa).__name__
            amount = getattr(sa, 'amount', 0) or 0
            nanos = getattr(sa, 'nanos', 0) or 0
            if 'Ton' in sa_type:
                # amount в нанотонах (1 TON = 1e9)
                ton = round(amount / 1_000_000_000, 2)
            else:
                stars = int(amount + nanos / 1_000_000_000)

    if stars == 0:
        if getattr(gift, 'resale_stars', 0):
            stars = gift.resale_stars
        elif getattr(gift, 'convert_stars', 0):
            stars = gift.convert_stars

    if ton == 0 and stars and STARS_PER_TON > 0:
        ton = round(stars / STARS_PER_TON, 2)

    return stars, ton


# ============================================================
# ОСНОВНОЙ ПАРСЕР
# ============================================================

class GiftMarketParser:
    def __init__(self):
        self.client: TelegramClient = None
        self.running = False
        self.telethon_ok = False
        self.monitor_task = None
        self.base_gift_ids = {}
        self.paid_dm_cache = {}  # {user_id: (info, timestamp)}
        self._cmd_task = None
        self.stats = {
            "checks": 0,
            "new_listings": 0,
            "notifications_sent": 0,
            "skipped_paid_dm": 0,
            "errors": 0,
            "started_at": None
        }

    async def start(self):
        global BOT_USERNAME
        log.info("=" * 50)
        log.info("  GIFT MARKET PARSER v2.2 - ЗАПУСК")
        log.info("=" * 50)

        init_db()
        load_config()

        me_data = await _bot_request("getMe", {})
        if me_data and me_data.get("ok"):
            BOT_USERNAME = me_data["result"].get("username", "")
            log.info(f"Бот: @{BOT_USERNAME}")

        self.running = True
        self.stats["started_at"] = datetime.now()
        self._cmd_task = asyncio.create_task(bot_callback_loop())

        # Telethon: тихое подключение (без ввода) — для хостинга нужен session файл
        try:
            self.client = TelegramClient(SESSION_NAME, API_ID, API_HASH)
            await self.client.connect()
            if await self.client.is_user_authorized():
                me = await self.client.get_me()
                log.info(f"Авторизован как: {me.first_name} (ID: {me.id})")
                self.telethon_ok = True
            else:
                log.warning("Сессия не авторизована. Запустите локально для входа.")
                await self.client.disconnect()
                self.client = None
        except Exception as ex:
            log.error(f"Telethon не подключился: {ex}")
            self.client = None

        if self.telethon_ok:
            await self.load_base_gifts()
            await send_notification(
                f"{e['confetti']} <b>Parser запущен!</b>\n\n"
                f"Ведите /startmon для запуска мониторинга."
            )
        else:
            await send_notification(
                f"⚠️ <b>Telethon не подключился</b>\n\n"
                f"Команды /stop, /resume работают.\n"
                f"Парсинг гифтов недоступен без сессии.\n\n"
                f"Запустите скрипт локально для авторизации."
            )

        await asyncio.Future()

    async def start_monitor(self):
        if not self.telethon_ok:
            return False
        if self.monitor_task and not self.monitor_task.done():
            return False
        self.monitor_task = asyncio.create_task(self._monitor_wrapper())
        return True

    async def _monitor_wrapper(self):
        try:
            await self.monitor_loop()
        except asyncio.CancelledError:
            pass

    async def stop_monitor(self):
        if self.monitor_task and not self.monitor_task.done():
            self.monitor_task.cancel()
            try:
                await self.monitor_task
            except asyncio.CancelledError:
                pass
        self.monitor_task = None

    async def stop(self):
        self.running = False
        await self.stop_monitor()
        if self.client:
            await self.client.disconnect()
        if self._cmd_task:
            self._cmd_task.cancel()

        uptime = ""
        if self.stats["started_at"]:
            delta = datetime.now() - self.stats["started_at"]
            hours, remainder = divmod(int(delta.total_seconds()), 3600)
            minutes, seconds = divmod(remainder, 60)
            uptime = f"{hours}ч {minutes}м {seconds}с"

        await send_notification(
            f"{e['cross']} <b>Parser остановлен</b>\n\n"
            f"{e['clock']} Аптайм: {uptime}\n"
            f"{e['search']} Проверок: {self.stats['checks']}\n"
            f"{e['bell']} Новых: {self.stats['new_listings']}\n"
            f"{e['megaphone']} Уведомлений: {self.stats['notifications_sent']}\n"
            f"🚫 Пропущено (платный ЛС): {self.stats['skipped_paid_dm']}\n"
            f"{e['cross']} Ошибок: {self.stats['errors']}"
        )
        log.info("Парсер остановлен")

    async def load_base_gifts(self):
        log.info("Загрузка базовых гифтов...")
        await asyncio.sleep(1.0)
        try:
            result = await self.client(functions.payments.GetStarGiftsRequest(hash=0))

            if hasattr(result, 'gifts'):
                for gift in result.gifts:
                    gift_id = gift.id
                    star_count = getattr(gift, 'stars', 0) or getattr(gift, 'star_count', 0)
                    total = getattr(gift, 'availability_total', 0) or getattr(gift, 'total_count', 0)
                    remaining = getattr(gift, 'availability_remains', 0) or getattr(gift, 'remaining_count', 0)

                    title = ""
                    if hasattr(gift, 'title') and gift.title:
                        title = gift.title
                    elif hasattr(gift, 'slug') and gift.slug:
                        title = gift.slug

                    if not title and hasattr(gift, 'sticker') and gift.sticker:
                        for attr in gift.sticker.attributes:
                            if hasattr(attr, 'alt'):
                                title = attr.alt
                                break

                    self.base_gift_ids[gift_id] = title or f"Gift_{gift_id}"
                    save_base_gift(gift_id, star_count, total, remaining, title)

                log.info(f"Загружено {len(self.base_gift_ids)} базовых гифтов")
            else:
                self._load_from_cache()

        except Exception as ex:
            log.error(f"Ошибка загрузки базовых гифтов: {ex}")
            self._load_from_cache()

    def _load_from_cache(self):
        cached = get_base_gifts()
        for row in cached:
            self.base_gift_ids[row[0]] = row[4] or f"Gift_{row[0]}"
        log.info(f"Загружено {len(self.base_gift_ids)} гифтов из кэша")

    async def get_seller_info(self, seller_id: int) -> dict:
        """Платный ЛС, уровень, кол-во гифтов. Кэш на PAID_DM_CACHE_TTL сек."""
        now = time.time()

        if seller_id in self.paid_dm_cache:
            info, cached_at = self.paid_dm_cache[seller_id]
            if now - cached_at < PAID_DM_CACHE_TTL:
                return info

        info = {"is_paid_dm": False, "paid_stars": 0, "level": 0, "gifts_count": 0}

        try:
            await asyncio.sleep(0.3)
            full = await self.client(GetFullUserRequest(id=seller_id))
            full_user = full.full_user

            stars = getattr(full_user, 'send_paid_messages_stars', None)
            info["is_paid_dm"] = stars is not None and stars > 0
            info["paid_stars"] = stars or 0

            gifts_count = getattr(full_user, 'stargifts_count', None)
            if gifts_count:
                info["gifts_count"] = gifts_count

            rating = getattr(full_user, 'stars_rating', None)
            if rating:
                level = getattr(rating, 'level', 0)
                if level:
                    info["level"] = level

            self.paid_dm_cache[seller_id] = (info, now)
        except Exception as ex:
            log.warning(f"Не удалось проверить пользователя {seller_id}: {ex}")
            self.paid_dm_cache[seller_id] = (info, now)

        return info

    async def check_resale_gifts(self, gift_id: int, gift_title: str):
        await asyncio.sleep(0.5)
        new_listings = []

        try:
            result = await self.client(functions.payments.GetResaleStarGiftsRequest(
                gift_id=gift_id,
                offset='',
                limit=50,
                sort_by_price=True
            ))

            if not hasattr(result, 'gifts'):
                return new_listings

            users_map = {}
            if hasattr(result, 'users'):
                for user in result.users:
                    users_map[user.id] = user

            for gift in result.gifts:
                unique_id = str(getattr(gift, 'id', 0))
                gift_num = 0
                seller_id = 0
                slug = ""

                price, price_ton = extract_resell_price(gift)

                if hasattr(gift, 'num'):
                    gift_num = gift.num

                if hasattr(gift, 'owner_id'):
                    owner = gift.owner_id
                    if hasattr(owner, 'user_id'):
                        seller_id = owner.user_id
                    elif isinstance(owner, int):
                        seller_id = owner

                seller_name = ""
                seller_username = ""
                seller_premium = False
                if seller_id and seller_id in users_map:
                    user = users_map[seller_id]
                    seller_name = user.first_name or ""
                    if hasattr(user, 'last_name') and user.last_name:
                        seller_name += f" {user.last_name}"
                    seller_username = user.username or ""
                    seller_premium = bool(getattr(user, 'premium', False))

                if hasattr(gift, 'slug') and gift.slug:
                    slug = gift.slug

                # Имя гифта для фильтра исключений (по slug)
                filter_name = slug or gift_title
                if EXCLUDE_GIFTS:
                    if any(x.lower() in filter_name.lower() for x in EXCLUDE_GIFTS):
                        continue

                attrs = extract_gift_attributes(gift)

                if MIN_PRICE_STARS > 0 and price < MIN_PRICE_STARS:
                    continue
                if MAX_PRICE_STARS > 0 and price > MAX_PRICE_STARS:
                    continue

                if MAX_RARITY_PERCENT > 0 and attrs["model_rarity"]:
                    try:
                        rarity = float(attrs["model_rarity"])
                        if rarity > MAX_RARITY_PERCENT:
                            continue
                    except ValueError:
                        pass

                # Информация о продавце (нужна и для фильтров, и для дизайна)
                seller_info = {"is_paid_dm": False, "paid_stars": 0, "level": 0, "gifts_count": 0}
                if seller_id:
                    seller_info = await self.get_seller_info(seller_id)

                    if ONLY_FREE_DM and seller_info["is_paid_dm"]:
                        self.stats["skipped_paid_dm"] += 1
                        log.debug(f"Пропущен {filter_name} #{gift_num} — платный ЛС")
                        continue

                    if MAX_SELLER_LEVEL > 0 and seller_info["level"] > MAX_SELLER_LEVEL:
                        self.stats.setdefault("skipped_high_level", 0)
                        self.stats["skipped_high_level"] += 1
                        continue

                    if MAX_SELLER_GIFTS > 0 and seller_info["gifts_count"] > MAX_SELLER_GIFTS:
                        self.stats.setdefault("skipped_many_gifts", 0)
                        self.stats["skipped_many_gifts"] += 1
                        continue

                listing_key = f"{gift_id}_{unique_id}_{gift_num}"
                if not is_listing_seen(listing_key):
                    save_listing(listing_key, gift_title, gift_num, price, seller_id)
                    new_listings.append({
                        "title": gift_title,
                        "gift_name": gift_title,
                        "slug": slug,
                        "gift_num": gift_num,
                        "price": price,
                        "price_ton": price_ton,
                        "seller_id": seller_id,
                        "seller_name": seller_name,
                        "seller_username": seller_username,
                        "seller_premium": seller_premium,
                        "seller_level": seller_info["level"],
                        "seller_paid_dm": seller_info["is_paid_dm"],
                        "seller_paid_stars": seller_info["paid_stars"],
                        "unique_id": unique_id,
                        "model": attrs["model"],
                        "model_rarity": attrs["model_rarity"],
                    })

        except Exception as ex:
            err_str = str(ex)
            if "STARGIFT_INVALID" not in err_str:
                log.error(f"Ошибка проверки {gift_title} (ID:{gift_id}): {ex}")
                self.stats["errors"] += 1

        return new_listings

    async def send_listing(self, listing: dict):
        """Форматирует, отправляет лот и сохраняет его как активный (для кнопки «Занять»)."""
        text, buttons = format_notification(listing)
        message_id = await send_notification(text, buttons)
        await asyncio.sleep(2.0)
        if message_id:
            ACTIVE_LISTINGS[listing["unique_id"]] = {
                "listing": listing,
                "message_id": message_id,
                "claimed_by": None,
                "claimed_by_display": None,
            }
            self.stats["notifications_sent"] += 1

    async def monitor_loop(self):
        log.info(f"Мониторинг запущен (интервал: {CHECK_INTERVAL}с)")

        cleanup_counter = 0

        while self.running:
            while BOT_PAUSED and self.running:
                log.info("Бот на паузе, жду...")
                await asyncio.sleep(30)

            try:
                self.stats["checks"] += 1
                total_new = 0

                for gift_id, gift_title in list(self.base_gift_ids.items()):
                    while BOT_PAUSED and self.running:
                        await asyncio.sleep(30)

                    if EXCLUDE_GIFTS:
                        if any(x.lower() in gift_title.lower() for x in EXCLUDE_GIFTS):
                            continue

                    if TRACK_GIFTS:
                        if not any(t.lower() in gift_title.lower() for t in TRACK_GIFTS):
                            continue

                    new_listings = await self.check_resale_gifts(gift_id, gift_title)

                    for listing in new_listings:
                        total_new += 1
                        self.stats["new_listings"] += 1
                        await self.send_listing(listing)
                        await asyncio.sleep(1.5)

                    await asyncio.sleep(2.0)

                if total_new > 0:
                    log.info(f"Найдено {total_new} новых листингов")

                cleanup_counter += 1
                if cleanup_counter >= 100:
                    cleanup_old_listings()
                    cleanup_counter = 0

                if self.stats["checks"] % 50 == 0:
                    await self.load_base_gifts()

                check_num = self.stats["checks"]
                if check_num % 10 == 0:
                    log.info(
                        f"Проверка #{check_num} | "
                        f"Новых: {self.stats['new_listings']} | "
                        f"Ошибок: {self.stats['errors']}"
                    )

            except Exception as ex:
                log.error(f"Ошибка в цикле мониторинга: {ex}")
                self.stats["errors"] += 1
                await asyncio.sleep(5)

            await asyncio.sleep(CHECK_INTERVAL)


# ============================================================
# ЗАПУСК
# ============================================================

async def main():
    global PARSER_INSTANCE
    PARSER_INSTANCE = GiftMarketParser()
    await PARSER_INSTANCE.start()


if __name__ == "__main__":
    log.info("=== TELEGRAM GIFT MARKET PARSER v2.2 ===")
    log.info("Запуск...")

    asyncio.run(main())
