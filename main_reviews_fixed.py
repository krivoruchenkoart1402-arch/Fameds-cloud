import asyncio
import aiohttp
import html
import json
import logging
import math
import unicodedata
import os
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from aiogram import Bot, Dispatcher, F, BaseMiddleware
from aiogram.filters import Command, CommandStart
from aiogram.exceptions import (
    TelegramForbiddenError,
    TelegramRetryAfter,
    TelegramAPIError,
    TelegramBadRequest,
    TelegramConflictError,
)
from aiogram.types import (
    ErrorEvent,
    MessageEntity,
    Message,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LabeledPrice,
    PreCheckoutQuery,
    FSInputFile
)
from aiogram.utils.keyboard import InlineKeyboardBuilder


# =========================
# НАСТРОЙКИ
# =========================

BASE_DIR = Path(__file__).resolve().parent

TOKEN = os.getenv("BOT_TOKEN", "").strip()
DB_PATH = os.getenv("DB_PATH") or "/data/gold_store.db"
BANNER_PATH = BASE_DIR / "banner.jpg"

CHANNEL_LINK = "https://t.me/goldesstore"
CHAT_LINK = "https://t.me/goldstorchat"

CHANNEL_ID = "@goldesstore"
CHAT_ID = "@goldstorchat"

try:
    ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
except ValueError:
    ADMIN_ID = 0

if not TOKEN:
    raise RuntimeError("Не задан BOT_TOKEN в переменных Railway")



class RedactSecretsFilter(logging.Filter):
    """Убирает BOT_TOKEN из любых логов, включая traceback."""

    def filter(self, record):
        try:
            text = record.getMessage()
        except Exception:
            return True

        if TOKEN and TOKEN in text:
            record.msg = text.replace(TOKEN, "***")
            record.args = ()

        if record.exc_info and TOKEN:
            import traceback

            tb = "".join(traceback.format_exception(*record.exc_info))
            record.exc_text = tb.replace(TOKEN, "***")

        return True


def setup_logging():
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)s %(name)s: %(message)s"
    ))
    handler.addFilter(RedactSecretsFilter())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(logging.INFO)


setup_logging()
log = logging.getLogger("goldstore")

bot = Bot(TOKEN)
dp = Dispatcher()

PRODUCT = "product"
DOCUMENT = "document"
PRODUCT_EDIT = "product_edit"
RESTOCK = "restock"
ITEMS = "items"
EDIT_FIELDS = {
    "title": "название",
    "description": "описание",
    "price": "цену (целое число)",
    "stock": "количество (целое число)",
    "category": "категорию",
}
PRODUCT_STEPS = ("category", "title", "description", "price", "stock")
STEP_PROMPTS = {
    "category": "Шаг 1/5. Отправь категорию товара.",
    "title": "Шаг 2/5.\n\nОтправь название товара:",
    "description": "Шаг 3/5.\n\nОтправь описание товара:",
    "price": "Шаг 4/5.\n\nОтправь цену товара в рублях:",
    "stock": "Шаг 5/5.\n\nОтправь количество товара:",
}
RESTART_HINT = "Начни заново: /admin → «➕ Добавить товар»."


# =========================
# ENTITIES (Telegram Premium Emoji и форматирование)
# Offset/length в Telegram считаются в UTF-16 code units.
# =========================

def u16(text):
    return len(text.encode("utf-16-le")) // 2


def entities_to_list(entities):
    return [
        e.model_dump(mode="json", exclude_none=True)
        for e in (entities or [])
    ]


def entity_types(entities):
    return [e.type for e in (entities or [])]


# Типы RichText (Bot API 9.x+), которые переносим в обычные entities.
_RICH_SIMPLE = {
    "bold": "bold", "italic": "italic", "underline": "underline",
    "strikethrough": "strikethrough", "spoiler": "spoiler", "code": "code",
}


def _rich_text_to_plain(node, out, ents, pos):
    """Разворачивает RichText (str | list | dict) в текст и entities.

    out — список строк, pos — [текущий offset в UTF-16]."""
    if node is None:
        return

    if isinstance(node, str):
        out.append(node)
        pos[0] += u16(node)
        return

    if isinstance(node, list):
        for item in node:
            _rich_text_to_plain(item, out, ents, pos)
        return

    if not isinstance(node, dict):
        return

    kind = node.get("type")

    if kind == "custom_emoji":
        alt = node.get("alternative_text") or "\u2b50"
        ents.append({
            "type": "custom_emoji", "offset": pos[0], "length": u16(alt),
            "custom_emoji_id": node.get("custom_emoji_id"),
        })
        out.append(alt)
        pos[0] += u16(alt)
        return

    start = pos[0]
    _rich_text_to_plain(node.get("text"), out, ents, pos)

    if pos[0] > start:
        if kind in _RICH_SIMPLE:
            ents.append({"type": _RICH_SIMPLE[kind], "offset": start,
                         "length": pos[0] - start})
        elif kind == "url" and node.get("url"):
            ents.append({"type": "text_link", "offset": start,
                         "length": pos[0] - start, "url": node["url"]})


def _rich_blocks_to_plain(blocks, out, ents, pos):
    for block in blocks or []:
        if not isinstance(block, dict):
            continue

        if out:
            out.append("\n\n")
            pos[0] += 2

        if block.get("type") == "list":
            for n, item in enumerate(block.get("items") or []):
                if n:
                    out.append("\n")
                    pos[0] += 1
                label = (item.get("label") or "\u2022") + " "
                out.append(label)
                pos[0] += u16(label)
                _rich_blocks_to_plain(item.get("blocks"), out, ents, pos)
        elif "text" in block:
            _rich_text_to_plain(block.get("text"), out, ents, pos)
        elif block.get("blocks"):
            _rich_blocks_to_plain(block["blocks"], out, ents, pos)


def extract_message_text(message):
    """Возвращает (text, entities, source).

    Текст может прийти не только в message.text: подпись (caption) или
    «rich message» — длинное форматированное сообщение, которое старые
    версии aiogram не разбирают (content_type=UNKNOWN, text=None)."""
    if message.text:
        return message.text, entities_to_list(message.entities), "text"

    if message.caption:
        return (message.caption,
                entities_to_list(message.caption_entities), "caption")

    rich = getattr(message, "rich_message", None)

    if rich is None:
        rich = (message.model_extra or {}).get("rich_message")

    if rich is not None:
        if not isinstance(rich, dict):
            rich = rich.model_dump(mode="json", exclude_none=True)

        out, ents, pos = [], [], [0]
        _rich_blocks_to_plain(rich.get("blocks"), out, ents, pos)
        return "".join(out), ents, "rich_message"

    return "", [], "none"


def log_rejected_message(message, reason):
    """Пишет причину отказа. Текст сообщения не логируется."""
    log.warning(
        "message rejected: reason=%s user=%s content_type=%s "
        "text_is_none=%s caption_is_none=%s entities=%s "
        "caption_entities=%s extra_fields=%s",
        reason,
        message.from_user.id if message.from_user else None,
        message.content_type,
        message.text is None,
        message.caption is None,
        entity_types(message.entities),
        entity_types(message.caption_entities),
        sorted((message.model_extra or {}).keys()),
    )


def slice_with_entities(text, entities, start, end):
    """Срез текста по UTF-16 индексам вместе с entities (list of dict)."""
    raw = text.encode("utf-16-le")
    part = raw[start * 2:end * 2].decode("utf-16-le", errors="ignore")
    result = []

    for e in entities or []:
        e_start = e["offset"]
        e_end = e_start + e["length"]
        new_start = max(e_start, start)
        new_end = min(e_end, end)

        if new_end > new_start:
            item = dict(e)
            item["offset"] = new_start - start
            item["length"] = new_end - new_start
            result.append(item)

    return part, result


def strip_with_entities(text, entities):
    total = u16(text)
    lead = total - u16(text.lstrip())
    trail = total - u16(text.rstrip())
    return slice_with_entities(text, entities, lead, max(lead, total - trail))


def compose(*pieces):
    """Склеивает строки и (текст, entities) в один текст с общими offset."""
    text = ""
    result = []

    for piece in pieces:
        if isinstance(piece, str):
            text += piece
            continue

        part, ents = piece
        base = u16(text)

        for e in ents or []:
            item = dict(e)
            item["offset"] = e["offset"] + base
            result.append(item)

        text += part

    return text, result


MAX_ENTITIES = 100
MAX_MESSAGE_UNITS = 4096


def split_with_entities(text, entities, limit=MAX_MESSAGE_UNITS,
                       max_entities=MAX_ENTITIES):
    """Делит длинный текст на части, которые принимает Telegram:
    не больше limit (UTF-16) и max_entities entities в части.
    Режет по переносам строк, не разрывая суррогатные пары;
    entities переносятся в каждую часть."""
    total = u16(text)
    entities = entities or []

    if total <= limit and len(entities) <= max_entities:
        return [(text, entities)]

    raw = text.encode("utf-16-le")
    chunks = []
    start = 0

    while start < total:
        end = min(start + limit, total)

        inside = sorted(
            (e for e in entities
             if e["offset"] < end and e["offset"] + e["length"] > start),
            key=lambda e: e["offset"]
        )

        if len(inside) > max_entities:
            boundary = inside[max_entities]["offset"]

            if boundary > start:
                end = min(end, boundary)

        if end < total:
            window = raw[start * 2:end * 2].decode(
                "utf-16-le", errors="ignore"
            )
            cut = window.rfind("\n")

            if cut > 0:
                end = start + u16(window[:cut + 1])
            else:
                unit = int.from_bytes(raw[(end - 1) * 2:end * 2], "little")

                if 0xD800 <= unit <= 0xDBFF and end - 1 > start:
                    end -= 1

        chunks.append(slice_with_entities(text, entities, start, end))
        start = end

    return chunks


def describe_telegram_error(error):
    if isinstance(error, TelegramAPIError):
        return f"Telegram отклонил сообщение: {error.message}"

    return f"Внутренняя ошибка ({type(error).__name__}), подробности в логах."


def to_message_entities(entities, text=None):
    """Восстанавливает entities; отбрасывает выходящие за текст."""
    out = []
    limit = u16(text) if text is not None else None

    for e in entities or []:
        try:
            if (
                e["offset"] < 0
                or e["length"] <= 0
                or (limit is not None and e["offset"] + e["length"] > limit)
            ):
                log.warning("Пропущена entity вне текста: %s", e.get("type"))
                continue

            out.append(MessageEntity.model_validate(e))
        except Exception:
            log.exception("Не удалось восстановить entity: %s", e.get("type"))

    return out[:MAX_ENTITIES] or None


def parse_entities(raw):
    if not raw:
        return []

    try:
        data = json.loads(raw)
        return data if isinstance(data, list) else []
    except (ValueError, TypeError):
        log.exception("Повреждены сохранённые entities")
        return []


# =========================
# БАЗА ДАННЫХ
# =========================

def db():
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    return con


def migrate_db(con):
    columns = [row["name"] for row in con.execute("PRAGMA table_info(products)")]
    if "sold" not in columns:
        con.execute(
            "ALTER TABLE products ADD COLUMN sold INTEGER NOT NULL DEFAULT 0"
        )
    if "title_entities" not in columns:
        con.execute("ALTER TABLE products ADD COLUMN title_entities TEXT")
    if "description_entities" not in columns:
        con.execute(
            "ALTER TABLE products ADD COLUMN description_entities TEXT"
        )
    if "icon_custom_emoji_id" not in columns:
        con.execute(
            "ALTER TABLE products ADD COLUMN icon_custom_emoji_id TEXT"
        )

    con.execute("""
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            created_at TEXT NOT NULL
        )
    """)
    # Покупатели, которые уже делали заказы, получают рассылки сразу.
    con.execute("""
        INSERT OR IGNORE INTO users (user_id, username, created_at)
        SELECT user_id, MAX(username), MIN(created_at)
        FROM orders GROUP BY user_id
    """)

    ucols = [row["name"] for row in con.execute("PRAGMA table_info(users)")]
    if "balance" not in ucols:
        con.execute(
            "ALTER TABLE users ADD COLUMN balance INTEGER NOT NULL DEFAULT 0"
        )
    if "referred_by" not in ucols:
        con.execute("ALTER TABLE users ADD COLUMN referred_by INTEGER")
    if "active_promo" not in ucols:
        con.execute("ALTER TABLE users ADD COLUMN active_promo TEXT")
    con.execute("""CREATE TABLE IF NOT EXISTS promo_codes (
        code TEXT PRIMARY KEY, percent INTEGER NOT NULL,
        max_uses INTEGER NOT NULL DEFAULT 0, uses INTEGER NOT NULL DEFAULT 0,
        active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL)""")
    con.execute("""CREATE TABLE IF NOT EXISTS referral_rewards (
        order_id INTEGER PRIMARY KEY, referrer_id INTEGER NOT NULL,
        buyer_id INTEGER NOT NULL, amount INTEGER NOT NULL,
        created_at TEXT NOT NULL)""")

    con.execute("""
        CREATE TABLE IF NOT EXISTS topups (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            tx_id TEXT NOT NULL,
            amount INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            created_at TEXT NOT NULL
        )
    """)

    tcols = [r["name"] for r in con.execute("PRAGMA table_info(topups)")]
    if "kind" not in tcols:
        con.execute(
            "ALTER TABLE topups ADD COLUMN kind TEXT NOT NULL DEFAULT 'topup'"
        )
        con.execute("ALTER TABLE topups ADD COLUMN product_id INTEGER")
    if "order_no" not in [
        r["name"] for r in con.execute("PRAGMA table_info(topups)")
    ]:
        con.execute("ALTER TABLE topups ADD COLUMN order_no INTEGER")

    pcols = [r["name"] for r in con.execute("PRAGMA table_info(products)")]
    if "zeto_id" not in pcols:
        con.execute("ALTER TABLE products ADD COLUMN zeto_id INTEGER")
    if "own_items" not in pcols:
        con.execute(
            "ALTER TABLE products ADD COLUMN own_items INTEGER NOT NULL "
            "DEFAULT 0"
        )
    if "zeto_stock" not in pcols:
        con.execute(
            "ALTER TABLE products ADD COLUMN zeto_stock INTEGER NOT NULL "
            "DEFAULT 0"
        )
    if "zeto_seen" not in pcols:
        con.execute(
            "ALTER TABLE products ADD COLUMN zeto_seen INTEGER NOT NULL "
            "DEFAULT 0"
        )
    if "bols_id" not in pcols:
        con.execute("ALTER TABLE products ADD COLUMN bols_id TEXT")
    if "bols_stock" not in pcols:
        con.execute("ALTER TABLE products ADD COLUMN bols_stock INTEGER NOT NULL DEFAULT 0")
    if "bols_seen" not in pcols:
        con.execute("ALTER TABLE products ADD COLUMN bols_seen INTEGER NOT NULL DEFAULT 0")
    if "delivery_note" not in pcols:
        con.execute("ALTER TABLE products ADD COLUMN delivery_note TEXT")
    con.execute("""
        CREATE TABLE IF NOT EXISTS product_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            product_id INTEGER NOT NULL,
            data TEXT NOT NULL,
            sold_order_id INTEGER,
            created_at TEXT NOT NULL
        )
    """)
    ocols = [r["name"] for r in con.execute("PRAGMA table_info(orders)")]
    if "zeto_order_id" not in ocols:
        con.execute("ALTER TABLE orders ADD COLUMN zeto_order_id TEXT")
    if "zeto_cost" not in ocols:
        con.execute("ALTER TABLE orders ADD COLUMN zeto_cost REAL")
    if "zeto_currency" not in ocols:
        con.execute("ALTER TABLE orders ADD COLUMN zeto_currency TEXT")
    if "bols_purchase_id" not in ocols:
        con.execute("ALTER TABLE orders ADD COLUMN bols_purchase_id TEXT")
    if "bols_idempotency_key" not in ocols:
        con.execute("ALTER TABLE orders ADD COLUMN bols_idempotency_key TEXT")
    if "bols_cost" not in ocols:
        con.execute("ALTER TABLE orders ADD COLUMN bols_cost REAL")

    con.execute("""
        CREATE TABLE IF NOT EXISTS review_requests (
            order_id INTEGER PRIMARY KEY,
            user_id INTEGER NOT NULL,
            product_title TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            review_text TEXT,
            created_at TEXT NOT NULL,
            published_at TEXT
        )
    """)

    con.execute("""
        CREATE TABLE IF NOT EXISTS button_icons (
            name TEXT PRIMARY KEY,
            icon_custom_emoji_id TEXT NOT NULL
        )
    """)

    con.execute("""
        CREATE TABLE IF NOT EXISTS category_icons (
            category TEXT PRIMARY KEY,
            icon_custom_emoji_id TEXT NOT NULL
        )
    """)

    con.execute("""
        CREATE TABLE IF NOT EXISTS admin_states (
            user_id INTEGER NOT NULL,
            kind TEXT NOT NULL,
            step TEXT NOT NULL,
            data TEXT NOT NULL DEFAULT '{}',
            updated_at TEXT NOT NULL,
            PRIMARY KEY (user_id, kind)
        )
    """)


def init_db():
    with db() as con:
        con.execute("""
            CREATE TABLE IF NOT EXISTS products (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                category TEXT NOT NULL,
                title TEXT NOT NULL,
                description TEXT NOT NULL,
                price INTEGER NOT NULL,
                stock INTEGER NOT NULL DEFAULT 0,
                active INTEGER NOT NULL DEFAULT 1
            )
        """)

        con.execute("""
            CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                username TEXT,
                product_id INTEGER NOT NULL,
                total INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'new',
                created_at TEXT NOT NULL
            )
        """)

        con.execute("""
            CREATE TABLE IF NOT EXISTS documents (
                name TEXT PRIMARY KEY,
                content TEXT NOT NULL
            )
        """)

        migrate_db(con)

        default_documents = {
            "privacy": (
                "🛡 Политика конфиденциальности Gold Store\n\n"
                "Бот обрабатывает Telegram ID, имя пользователя, "
                "информацию о заказах и обращения в поддержку.\n\n"
                "Данные используются для работы магазина, обработки "
                "заявок и связи с покупателями.\n\n"
                "Не отправляйте боту пароли, коды подтверждения "
                "и полные данные банковских карт.\n\n"
                "По вопросам обработки данных обращайтесь в поддержку."
            ),
            "rules": (
                "📚 Пользовательское соглашение Gold Store\n\n"
                "Gold Store предоставляет каталог товаров "
                "и возможность оформления заявок.\n\n"
                "Отправка заявки не означает автоматическую оплату "
                "или подтверждение заказа.\n\n"
                "Стоимость, наличие и способ получения товара "
                "согласовываются с покупателем.\n\n"
                "Вопросы по заказам и возвратам рассматриваются "
                "службой поддержки с учётом применимого законодательства."
            )
        }

        for name, content in default_documents.items():
            con.execute("""
                INSERT OR IGNORE INTO documents (name, content)
                VALUES (?, ?)
            """, (name, content))


SUPPORT_CONTACT = "@fenaco"
RULES_DATE_MARK = "Дата редакции:"
RULES_DATE = "20.12.2026"
RULES_CLAUSE_2_1 = (
    "2.1. Сервис предоставляет цифровые товары нематериального характера: "
    "ключи активации (CDK), коды и аккаунты для подписок и цифровых сервисов "
    "(в том числе Google One, ChatGPT и аналогичных), а также пополнение "
    "внутреннего баланса бота для оплаты этих товаров. Каждый товар "
    "выдаётся в боте автоматически после оплаты; описание, срок действия "
    "и условия использования указаны в карточке товара."
)


def apply_document_fixes():
    """Идемпотентно приводит соглашение и политику к актуальному виду."""
    import re
    with db() as con:
        row = con.execute(
            "SELECT content FROM documents WHERE name = 'rules'"
        ).fetchone()
        if row:
            text = row["content"]
            new = re.sub(
                r"2\.1\.\s*Сервис предоставляет цифровые товары и услуги"
                r".{0,600}?сервисные\s+услуги\.",
                RULES_CLAUSE_2_1, text, flags=re.S)
            if SUPPORT_CONTACT not in new:
                new += (f"\n\nПоддержка: {SUPPORT_CONTACT} "
                        "(https://t.me/fenaco)")
            new = re.sub(r"@goldsstore_bot", "@goldestore_bot", new,
                         flags=re.I)
            if RULES_DATE_MARK not in new:
                new += f"\n\n{RULES_DATE_MARK} {RULES_DATE}"
            if new != text:
                con.execute(
                    "UPDATE documents SET content = ? WHERE name = 'rules'",
                    (new,))
        row = con.execute(
            "SELECT content FROM documents WHERE name = 'privacy'"
        ).fetchone()
        if row and SUPPORT_CONTACT not in row["content"]:
            con.execute(
                "UPDATE documents SET content = ? WHERE name = 'privacy'",
                (row["content"] + f"\n\nПоддержка: {SUPPORT_CONTACT} "
                 "(https://t.me/fenaco)",))


def get_document(name):
    with db() as con:
        row = con.execute(
            "SELECT content FROM documents WHERE name = ?",
            (name,)
        ).fetchone()

    return row["content"] if row else "Документ пока не заполнен."


def save_document(name, content):
    with db() as con:
        con.execute("""
            INSERT INTO documents (name, content)
            VALUES (?, ?)
            ON CONFLICT(name)
            DO UPDATE SET content = excluded.content
        """, (name, content))


# =========================
# СОСТОЯНИЯ АДМИНА (SQLite, переживают рестарт)
# =========================

def set_state(user_id, kind, step, data=None):
    with db() as con:
        con.execute("""
            INSERT INTO admin_states (user_id, kind, step, data, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(user_id, kind) DO UPDATE SET
                step = excluded.step,
                data = excluded.data,
                updated_at = excluded.updated_at
        """, (
            user_id, kind, step,
            json.dumps(data or {}, ensure_ascii=False),
            datetime.utcnow().isoformat()
        ))


def get_state(user_id, kind):
    """Возвращает {"step", "data"}, None, либо {"broken": True}."""
    with db() as con:
        row = con.execute(
            "SELECT step, data FROM admin_states "
            "WHERE user_id = ? AND kind = ?",
            (user_id, kind)
        ).fetchone()

    if not row:
        return None

    try:
        data = json.loads(row["data"])

        if not isinstance(data, dict):
            raise ValueError
    except (ValueError, TypeError):
        log.error("Повреждено состояние user=%s kind=%s", user_id, kind)
        return {"broken": True}

    return {"step": row["step"], "data": data}


def clear_state(user_id, kind=None):
    with db() as con:
        if kind:
            cur = con.execute(
                "DELETE FROM admin_states WHERE user_id = ? AND kind = ?",
                (user_id, kind)
            )
        else:
            cur = con.execute(
                "DELETE FROM admin_states WHERE user_id = ?", (user_id,)
            )

    return cur.rowcount > 0


def leading_custom_emoji(title, entities):
    """Premium Emoji в самом начале названия -> (custom_emoji_id, название
    без него). Это значение для поля кнопки icon_custom_emoji_id, а не
    entities текста: в тексте кнопок entities не работают."""
    for e in entities or []:
        if (e.get("type") == "custom_emoji" and e.get("offset") == 0
                and e.get("custom_emoji_id")):
            raw = title.encode("utf-16-le")[e["length"] * 2:]
            rest = raw.decode("utf-16-le", errors="ignore").lstrip()
            return e["custom_emoji_id"], rest or title
    return None, title


def insert_product(category, title, description, price, stock,
                   title_entities=None, description_entities=None):
    icon_id, _ = leading_custom_emoji(title, title_entities)

    with db() as con:
        con.execute("""
            INSERT INTO products (
                category, title, description, price, stock,
                title_entities, description_entities, icon_custom_emoji_id
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            category, title, description, price, stock,
            json.dumps(title_entities, ensure_ascii=False)
            if title_entities else None,
            json.dumps(description_entities, ensure_ascii=False)
            if description_entities else None,
            icon_id,
        ))


def product_icon(product):
    """(icon_id, текст названия для кнопки). Для старых товаров иконка
    берётся из сохранённых entities названия."""
    title = product["title"]
    derived, clean = leading_custom_emoji(
        title, parse_entities(product["title_entities"])
    )

    if derived:
        return derived, clean

    return None, title


def category_key(name):
    """Название без ведущих эмодзи/символов и регистра: «🤖ChatGPT» и
    «ChatGPT» считаются одной категорией при подборе иконки."""
    i = 0
    while i < len(name) and not name[i].isalnum():
        i += 1
    return name[i:].strip().casefold()


def strip_leading_symbols(name):
    i = 0
    while i < len(name) and not name[i].isalnum():
        i += 1
    return name[i:].strip() or name


def get_category_icons():
    with db() as con:
        return {
            r["category"]: r["icon_custom_emoji_id"]
            for r in con.execute("SELECT * FROM category_icons")
        }


# =========================
# ПРОВЕРКА АДМИНА
# =========================

def is_admin(user_id):
    return ADMIN_ID != 0 and user_id == ADMIN_ID


# =========================
# ОБЯЗАТЕЛЬНАЯ ПОДПИСКА
# =========================

def subscription_menu():
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text="📢 Подписаться на канал",
                url=CHANNEL_LINK,
                style="success"
            )
        ],
        [
            InlineKeyboardButton(
                text="💬 Вступить в чат",
                url=CHAT_LINK,
                style="success"
            )
        ],
        [
            InlineKeyboardButton(
                text="✅ Проверить подписку",
                callback_data="check_subscription",
                style="success"
            )
        ]
    ])


async def check_user_subscription(user_id):
    for chat_id in (CHANNEL_ID, CHAT_ID):
        try:
            member = await bot.get_chat_member(
                chat_id=chat_id,
                user_id=user_id
            )

            if member.status in (
                "creator",
                "administrator",
                "member"
            ):
                continue

            if (
                member.status == "restricted"
                and member.is_member
            ):
                continue

            return False

        except Exception as error:
            log.exception("Ошибка проверки подписки %s", chat_id)
            return False

    return True


async def send_subscription(message):
    await message.answer(
        "🔒 Добро пожаловать в Gold Store!\n\n"
        "Для доступа к магазину необходимо выполнить два условия:\n\n"
        "1. Подписаться на наш Telegram-канал.\n"
        "2. Вступить в наш Telegram-чат.\n\n"
        "После этого нажми «Проверить подписку» 👇",
        reply_markup=subscription_menu()
    )


class SubscriptionMiddleware(BaseMiddleware):

    async def __call__(self, handler, event, data):
        user = getattr(event, "from_user", None)

        if user is None:
            return await handler(event, data)

        # Обязательная подписка действует только в личном чате с ботом.
        # В группах и супергруппах бот не должен отправлять требования подписаться.
        chat = getattr(event, "chat", None)
        if isinstance(event, CallbackQuery) and event.message:
            chat = event.message.chat
        if chat is not None and chat.type != "private":
            return await handler(event, data)

        # Администратор может пользоваться ботом без подписки.
        if is_admin(user.id):
            return await handler(event, data)

        # Разрешаем запуск бота, чтобы показать экран подписки.
        if isinstance(event, Message):
            if event.text and event.text.startswith("/start"):
                return await handler(event, data)

            if not await check_user_subscription(user.id):
                await send_subscription(event)
                return

        # Разрешаем кнопку проверки подписки.
        elif isinstance(event, CallbackQuery):
            if event.data == "check_subscription":
                return await handler(event, data)

            if not await check_user_subscription(user.id):
                await event.answer(
                    "⛔ Сначала подпишись на канал и вступи в чат!",
                    show_alert=True
                )

                if event.message:
                    await send_subscription(event.message)

                return

        return await handler(event, data)


dp.message.middleware(SubscriptionMiddleware())
dp.callback_query.middleware(SubscriptionMiddleware())


# =========================
# АДМИН-ПАНЕЛЬ
# =========================

def admin_menu():
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text="🛡 Изменить политику",
                callback_data="admin_edit:privacy",
                style="success"
            )
        ],
        [
            InlineKeyboardButton(
                text="📚 Изменить соглашение",
                callback_data="admin_edit:rules",
                style="success"
            )
        ],
        [
            InlineKeyboardButton(
                text="➕ Добавить товар",
                callback_data="admin_add_product",
                style="primary"
            )
        ],
        [
            InlineKeyboardButton(
                text="👥 Сколько людей в боте",
                callback_data="admin_users",
                style="primary"
            )
        ],
        [
            InlineKeyboardButton(
                text="📊 Статистика продаж",
                callback_data="admin_sales",
                style="success"
            )
        ],
        [
            InlineKeyboardButton(
                text="💳 Баланс Zetocnik",
                callback_data="admin_zeto_balance",
                style="success"
            )
        ],
        [
            InlineKeyboardButton(
                text="🔗 Привязать товар к Zetocnik",
                callback_data="admin_zeto_link",
                style="primary"
            )
        ],
        [
            InlineKeyboardButton(
                text="💳 Баланс BolsStore",
                callback_data="admin_bols_balance",
                style="success"
            )
        ],
        [
            InlineKeyboardButton(
                text="🔗 Привязать товар к BolsStore",
                callback_data="admin_bols_link",
                style="primary"
            )
        ],
        [
            InlineKeyboardButton(
                text="📣 Своя рассылка",
                callback_data="admin_broadcast",
                style="primary"
            )
        ],
        [
            InlineKeyboardButton(
                text="📥 Пополнить товар",
                callback_data="admin_restock",
                style="success"
            )
        ],
        [
            InlineKeyboardButton(
                text="✏️ Изменить / удалить товар",
                callback_data="admin_products",
                style="primary"
            )
        ],
        [
            InlineKeyboardButton(
                text="👁 Просмотреть документы",
                callback_data="admin_documents",
                style="primary"
            )
        ],
        [
            InlineKeyboardButton(
                text="📦 Последние заявки",
                callback_data="admin_orders",
                style="primary"
            )
        ],
        [
            InlineKeyboardButton(
                text="🗂 Готовые данные (автовыдача)",
                callback_data="admin_items",
                style="success"
            )
        ],
        [
            InlineKeyboardButton(
                text="🆔 ID наших товаров",
                callback_data="admin_product_ids",
                style="primary"
            )
        ],
        [
            InlineKeyboardButton(
                text="📋 Список команд",
                callback_data="admin_commands",
                style="primary"
            )
        ],
        [
            InlineKeyboardButton(
                text="⬅️ Главное меню",
                callback_data="home",
                style="primary"
            )
        ]
    ])


def document_admin_menu():
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text="🛡 Политика",
                callback_data="admin_view:privacy",
                style="primary"
            )
        ],
        [
            InlineKeyboardButton(
                text="📚 Соглашение",
                callback_data="admin_view:rules",
                style="primary"
            )
        ],
        [
            InlineKeyboardButton(
                text="⬅️ В админ-панель",
                callback_data="admin_back",
                style="primary"
            )
        ]
    ])


# =========================
# КЛАВИАТУРЫ МАГАЗИНА
# =========================

def main_menu():
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text="🛒 Магазин",
                callback_data="shop",
                style="success"
            ),
            InlineKeyboardButton(
                text="➕ Пополнить баланс",
                callback_data="balance",
                style="success"
            )
        ],
        [
            InlineKeyboardButton(
                text="💼 Профиль",
                callback_data="profile",
                style="primary"
            ),
            InlineKeyboardButton(
                text="ℹ️ Помощь",
                callback_data="help",
                style="primary"
            )
        ],
        [
            InlineKeyboardButton(
                text="🛡 Политика конфиденциальности",
                callback_data="privacy",
                style="primary"
            )
        ],
        [
            InlineKeyboardButton(
                text="📚 Пользовательское соглашение",
                callback_data="rules",
                style="primary"
            )
        ]
    ])


def back_menu():
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text="⬅️ Назад в меню",
                callback_data="home",
                style="primary"
            )
        ]
    ])


def _icon_kwargs(icon_id, use_icons):
    return {"icon_custom_emoji_id": icon_id} if icon_id and use_icons else {}


def categories_menu(categories, use_icons=True):
    builder = InlineKeyboardBuilder()
    icons = get_category_icons() if use_icons else {}

    for category in categories:
        icon_id = icons.get(category)
        builder.button(
            text=strip_leading_symbols(category) if icon_id
            else f"📦 {category}",
            callback_data=f"cat:{category}",
            style="primary",
            **_icon_kwargs(icon_id, use_icons)
        )

    builder.button(
        text="⬅️ Назад",
        callback_data="home",
        style="primary"
    )

    builder.adjust(2)
    return builder.as_markup()


def products_menu(products, category, use_icons=True):
    builder = InlineKeyboardBuilder()

    for product in products:
        icon_id, title = (
            product_icon(product) if use_icons else (None, product["title"])
        )
        builder.button(
            text=f"{title} — {product['price']} ₽",
            callback_data=f"product:{product['id']}",
            style="success" if product["stock"] > 0 else "danger",
            **_icon_kwargs(icon_id, use_icons)
        )

    builder.button(
        text="⬅️ К категориям",
        callback_data="shop",
        style="primary"
    )

    builder.adjust(1)
    return builder.as_markup()


def product_menu(product_id):
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text="🛒 Купить",
                callback_data=f"buy:{product_id}",
                style="success"
            )
        ],
        [
            InlineKeyboardButton(
                text="⬅️ Назад в магазин",
                callback_data="shop",
                style="primary"
            )
        ]
    ])


# =========================
# ГЛАВНЫЙ ЭКРАН
# =========================

async def send_home(message: Message):
    caption = (
        "💚 Добро пожаловать в Gold Store!\n\n"
        "Здесь ты можешь посмотреть каталог "
        "и оформить заявку на покупку.\n\n"
        "Выбери нужный раздел ниже 👇"
    )

    if BANNER_PATH.is_file():
        await message.answer_photo(
            photo=FSInputFile(BANNER_PATH),
            caption=caption,
            reply_markup=main_menu()
        )
    else:
        await message.answer(
            caption + "\n\n⚠️ Баннер пока не найден.",
            reply_markup=main_menu()
        )


# =========================
# СТАРТ И ПРОВЕРКА ПОДПИСКИ
# =========================

@dp.message(CommandStart())
async def start(message: Message):
    # Регистрируем пользователя, чтобы у него был постоянный ID для админских начислений.
    with db() as con:
        con.execute(
            "INSERT INTO users (user_id, username, created_at) VALUES (?, ?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET username=excluded.username",
            (message.from_user.id, message.from_user.username or "", datetime.utcnow().isoformat())
        )
    # Реферальный параметр: /start ref_<telegram_id>
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) > 1 and parts[1].startswith("ref_"):
        try:
            referrer_id = int(parts[1][4:])
            if referrer_id != message.from_user.id:
                with db() as con:
                    con.execute(
                        "UPDATE users SET referred_by = ? "
                        "WHERE user_id = ? AND referred_by IS NULL",
                        (referrer_id, message.from_user.id)
                    )
        except ValueError:
            pass
    if message.chat.type == "private" and not is_admin(message.from_user.id):
        if not await check_user_subscription(message.from_user.id):
            await send_subscription(message)
            return

    await send_home(message)


@dp.callback_query(F.data == "check_subscription")
async def check_subscription_callback(callback: CallbackQuery):

    if not is_admin(callback.from_user.id):
        if not await check_user_subscription(callback.from_user.id):
            await callback.answer(
                "❌ Ты ещё не подписался на оба ресурса!",
                show_alert=True
            )
            return

    await callback.answer("✅ Подписка подтверждена!")
    await send_home(callback.message)


# =========================
# Реферальная программа и промокоды
BOT_USERNAME = ""

def reward_referrer(con, order_id, buyer_id, amount):
    row = con.execute("SELECT referred_by FROM users WHERE user_id=?", (buyer_id,)).fetchone()
    if not row or not row["referred_by"] or amount <= 0:
        return 0
    reward = int(amount * 0.05)
    if reward <= 0:
        return 0
    added = con.execute("""INSERT OR IGNORE INTO referral_rewards
        (order_id,referrer_id,buyer_id,amount,created_at) VALUES (?,?,?,?,?)""",
        (order_id,row["referred_by"],buyer_id,reward,datetime.utcnow().isoformat())).rowcount
    if added:
        con.execute("UPDATE users SET balance=balance+? WHERE user_id=?", (reward,row["referred_by"]))
        return reward
    return 0

@dp.message(Command("ref"))
async def referral_command(message: Message):
    me = await bot.get_me()
    with db() as con:
        invited = con.execute("SELECT COUNT(*) n FROM users WHERE referred_by=?", (message.from_user.id,)).fetchone()["n"]
        earned = con.execute("SELECT COALESCE(SUM(amount),0) n FROM referral_rewards WHERE referrer_id=?", (message.from_user.id,)).fetchone()["n"]
    await message.answer(f"Твоя ссылка: https://t.me/{me.username}?start=ref_{message.from_user.id}\nПриглашено: {invited}\nНачислено: {earned} ₽\nЗа покупки друзей начисляется 5% на баланс.")

@dp.message(Command("promo"))
async def promo_apply(message: Message):
    parts=(message.text or "").split(maxsplit=1)
    code=parts[1].strip().upper() if len(parts)>1 else ""
    if not code:
        await message.answer("Использование: /promo КОД"); return
    with db() as con:
        p=con.execute("SELECT * FROM promo_codes WHERE code=? AND active=1",(code,)).fetchone()
        if not p or (p["max_uses"] and p["uses"]>=p["max_uses"]):
            await message.answer("Промокод недействителен или лимит исчерпан."); return
        con.execute("UPDATE users SET active_promo=? WHERE user_id=?",(code,message.from_user.id))
    await message.answer(f"Промокод применён: скидка {p['percent']}% на следующую покупку.")

@dp.message(Command("promo_create"))
async def promo_create(message: Message):
    if not is_admin(message.from_user.id): return
    a=(message.text or "").split()
    if len(a)!=4:
        await message.answer("Формат: /promo_create КОД ПРОЦЕНТ ЛИМИТ (0 = без лимита)"); return
    try: percent,limit=int(a[2]),int(a[3])
    except ValueError:
        await message.answer("Процент и лимит должны быть числами."); return
    if not 1<=percent<=90 or limit<0:
        await message.answer("Процент 1–90, лимит от 0."); return
    with db() as con:
        con.execute("""INSERT INTO promo_codes(code,percent,max_uses,created_at) VALUES(?,?,?,?)
          ON CONFLICT(code) DO UPDATE SET percent=excluded.percent,max_uses=excluded.max_uses,active=1""",
          (a[1].upper(),percent,limit,datetime.utcnow().isoformat()))
    await message.answer(f"Создан промокод {a[1].upper()} со скидкой {percent}%.")

# МОЙ ID
# =========================

@dp.message(Command("myid"))
async def myid(message: Message):
    await message.answer(
        f"🆔 Твой ID в Gold Store: <code>{message.from_user.id}</code>\n"
        f"💰 Баланс: {get_balance(message.from_user.id)} ₽\n\n"
        "Передай этот ID администратору, если нужно начислить деньги."
    , parse_mode="HTML")


@dp.message(Command("money"))
async def admin_give_money(message: Message):
    if not is_admin(message.from_user.id):
        await message.answer("⛔ Эта команда доступна только администратору.")
        return

    parts = (message.text or "").split()
    if len(parts) != 3:
        await message.answer(
            "💸 Начисление денег пользователю\n\n"
            "Формат: /money ID СУММА\n"
            "Пример: /money 123456789 500\n\n"
            "Пользователь узнаёт свой ID командой /myid."
        )
        return

    try:
        target_id = int(parts[1])
        amount = int(parts[2])
    except ValueError:
        await message.answer("❌ ID и сумма должны быть целыми числами.")
        return

    if target_id <= 0 or amount <= 0 or amount > 1_000_000:
        await message.answer("❌ Укажи корректный ID и сумму от 1 до 1 000 000 ₽.")
        return

    with db() as con:
        user = con.execute(
            "SELECT user_id, username FROM users WHERE user_id=?", (target_id,)
        ).fetchone()
        if not user:
            await message.answer(
                "❌ Пользователь не найден в базе. Попроси его открыть бота и нажать /start, "
                "затем прислать свой ID из /myid."
            )
            return
        con.execute(
            "UPDATE users SET balance=COALESCE(balance, 0)+? WHERE user_id=?",
            (amount, target_id)
        )
        new_balance = con.execute(
            "SELECT balance FROM users WHERE user_id=?", (target_id,)
        ).fetchone()["balance"]

    try:
        await bot.send_message(
            target_id,
            f"💰 Администратор начислил тебе {amount} ₽ на баланс Gold Store.\n"
            f"Текущий баланс: {new_balance} ₽"
        )
        notify_text = "\nУведомление пользователю отправлено."
    except TelegramAPIError:
        notify_text = "\n⚠️ Не удалось отправить уведомление (возможно, пользователь не открыл бота)."

    await message.answer(
        f"✅ Начислено {amount} ₽ пользователю <code>{target_id}</code>.\n"
        f"Новый баланс: {new_balance} ₽{notify_text}",
        parse_mode="HTML"
    )


# =========================
# АДМИН-КОМАНДА
# =========================

@dp.message(Command("admin"))
async def admin_command(message: Message):
    if not is_admin(message.from_user.id):
        await message.answer("⛔ Доступ запрещён.")
        return

    await message.answer(
        "⚙️ Админ-панель Gold Store\n\n"
        "Выбери нужное действие:",
        reply_markup=admin_menu()
    )


ADMIN_COMMANDS_TEXT = (
    "📋 Список команд\n\n"
    "/start — главное меню\n"
    "/myid — узнать свой ID\n"
    "/money ID СУММА — начислить деньги пользователю (админ)\n"
    "/admin — админ-панель\n"
    "/orders — последние заявки\n"
    "/add — добавить товар (быстрый формат)\n"
    "/cancel — отменить текущее действие\n"
    "/category_icon — Premium Emoji для категории\n"
    "/button_icon <кнопка> | <эмодзи> — Premium Emoji на кнопку "
    "(купить, магазин, профиль, usdt, stars и др.); «-» вместо эмодзи "
    "убирает\n"
    "/button_icons — список кнопок и где уже стоят иконки\n"
    "Кнопка «ID наших товаров» в /admin — список ID товаров\n"
    "Кнопка «Своя рассылка» в /admin — отправить текст всем и в канал\n"
    "Кнопка «Привязать товар к Zetocnik» — привязка товара через кнопки\n"
    "Кнопка «Готовые данные» в /admin — свои данные для автовыдачи\n"
    "/zeto_products — товары и баланс Zetocnik\n"
    "/zeto_link <наш ID> <ID Zetocnik> — привязать товар "
    "(остаток и автовыдача)\n"
    "/zeto_unlink <наш ID> — снять привязку\n"
    "/zeto_deliver <наш заказ> <заказ Zetocnik> — дослать выдачу "
    "/bols_products — каталог и баланс BolsStore\n"
    "/bols_link <наш ID> <ID BolsStore> — привязать товар\n"
    "/bols_unlink <наш ID> — снять привязку\n"
    "уже купленного заказа\n"
    "/zeto_test <наш ID> — тестовый заказ себе без оплаты"
)


@dp.callback_query(F.data == "admin_product_ids")
async def admin_product_ids(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔ Доступ запрещён.", show_alert=True)
        return
    await callback.answer()
    with db() as con:
        rows = con.execute(
            "SELECT id, title, category, price, stock, zeto_id "
            "FROM products WHERE active = 1 ORDER BY category, id"
        ).fetchall()
    if not rows:
        await callback.message.answer("Товаров пока нет.")
        return
    lines = [
        f"{'🟢' if r['stock'] > 0 else '🔴'} {r['id']} — {r['title']} — "
        f"{r['price']} ₽ (в наличии: {r['stock']})"
        + (f" · Zetocnik {r['zeto_id']}" if r["zeto_id"] else "")
        for r in rows
    ]
    text = ("🆔 ID наших товаров\n\n" + "\n".join(lines) +
            "\n\nПривязка: /zeto_link <наш ID> <ID Zetocnik>")
    chunks = split_with_entities(text, [], 4000)
    for i, (chunk, _e) in enumerate(chunks):
        await callback.message.answer(
            chunk,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="⬅️ В админ-панель",
                                     callback_data="admin_back",
                                     style="primary")
            ]]) if i == len(chunks) - 1 else None
        )


@dp.callback_query(F.data == "admin_commands")
async def admin_commands(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔ Доступ запрещён.", show_alert=True)
        return
    await callback.answer()
    await callback.message.answer(
        ADMIN_COMMANDS_TEXT,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="⬅️ В админ-панель",
                                 callback_data="admin_back",
                                 style="primary")
        ]])
    )


@dp.callback_query(F.data == "admin_back")
async def admin_back(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer(
            "⛔ Доступ запрещён.",
            show_alert=True
        )
        return

    await callback.answer()
    await callback.message.answer(
        "⚙️ Админ-панель Gold Store",
        reply_markup=admin_menu()
    )


# =========================
# ДОБАВЛЕНИЕ ТОВАРА
# =========================

@dp.callback_query(F.data == "admin_add_product")
async def admin_add_product(callback: CallbackQuery):

    if not is_admin(callback.from_user.id):
        await callback.answer(
            "⛔ Доступ запрещён.",
            show_alert=True
        )
        return

    await callback.answer()

    clear_state(callback.from_user.id, PRODUCT_EDIT)
    set_state(callback.from_user.id, PRODUCT, "category", {})

    cats = _product_categories()
    if not cats:
        await callback.message.answer(
            "➕ Добавление товара\n\n"
            "Шаг 1/5. Отправь категорию товара.\n\n"
            "Для отмены отправь /cancel"
        )
        return

    builder = InlineKeyboardBuilder()
    for i, c in enumerate(cats):
        builder.button(text=f"📦 {c}", callback_data=f"padd_cat:{i}")
    builder.button(text="➕ Создать новое", callback_data="padd_new")
    builder.adjust(1)
    await callback.message.answer(
        "➕ Добавление товара\n\n"
        "Шаг 1/5. Выбери категорию или создай новую.\n\n"
        "Для отмены отправь /cancel",
        reply_markup=builder.as_markup()
    )


def _product_categories():
    with db() as con:
        return [
            r["category"] for r in con.execute(
                "SELECT DISTINCT category FROM products ORDER BY category"
            )
        ]


@dp.callback_query(F.data.startswith("padd_cat:"))
async def admin_add_pick_category(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔ Доступ запрещён.", show_alert=True)
        return
    state = get_state(callback.from_user.id, PRODUCT)
    if not state or state.get("step") != "category":
        await callback.answer("Добавление уже не активно.", show_alert=True)
        return
    cats = _product_categories()
    try:
        category = cats[int(callback.data.split(":", 1)[1])]
    except (ValueError, IndexError):
        await callback.answer("Список изменился, начни заново.",
                              show_alert=True)
        return
    await callback.answer()
    data = state["data"]
    data["category"] = category
    set_state(callback.from_user.id, PRODUCT, "title", data)
    await callback.message.answer(
        f"📂 Категория: {category}\n\n" + STEP_PROMPTS["title"]
    )


@dp.callback_query(F.data == "padd_new")
async def admin_add_new_category(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔ Доступ запрещён.", show_alert=True)
        return
    state = get_state(callback.from_user.id, PRODUCT)
    if not state or state.get("step") != "category":
        await callback.answer("Добавление уже не активно.", show_alert=True)
        return
    await callback.answer()
    await callback.message.answer("Отправь название новой категории.")


_state_locks = {}


async def process_product_add(message: Message):
    # Апдейты обрабатываются параллельно: сериализуем шаги одного админа.
    lock = _state_locks.setdefault(message.from_user.id, asyncio.Lock())

    async with lock:
        return await _process_product_add(message)


async def _process_product_add(message: Message):
    user_id = message.from_user.id
    state = get_state(user_id, PRODUCT)

    if not state:
        return False

    if state.get("broken") or state["step"] not in PRODUCT_STEPS:
        clear_state(user_id, PRODUCT)
        await message.answer(
            "⚠️ Не удалось восстановить добавление товара.\n" + RESTART_HINT
        )
        return True

    step = state["step"]
    data = state["data"]
    raw_text, raw_ents, source = extract_message_text(message)
    value, ents = strip_with_entities(raw_text, raw_ents)

    if value == "/cancel":
        clear_state(user_id, PRODUCT)
        await message.answer("❌ Добавление товара отменено.")
        return True

    if not value:
        log_rejected_message(message, "empty_text_after_strip")
        await message.answer("⚠️ Отправь текст.")
        return True

    if source != "text":
        log.info("product step=%s text taken from %s (len=%s)",
                 step, source, len(value))

    if step == "category":
        # Если такая категория уже есть (без учёта эмодзи и регистра),
        # используем её точное название, а не создаём дубль.
        with db() as con:
            existing = [
                r["category"] for r in con.execute(
                    "SELECT DISTINCT category FROM products"
                )
            ]
        key = category_key(value)
        data["category"] = next(
            (c for c in existing if c == value), None
        ) or next(
            (c for c in existing if key and category_key(c) == key), value
        )
        set_state(user_id, PRODUCT, "title", data)
        await message.answer(STEP_PROMPTS["title"])

    elif step == "title":
        data["title"] = value
        data["title_entities"] = ents
        set_state(user_id, PRODUCT, "description", data)
        await message.answer(STEP_PROMPTS["description"])

    elif step == "description":
        data["description"] = value
        data["description_entities"] = ents
        set_state(user_id, PRODUCT, "price", data)
        await message.answer(STEP_PROMPTS["price"])

    elif step == "price":
        try:
            price = int(value)

            if price < 0:
                raise ValueError

        except ValueError:
            await message.answer(
                "⚠️ Введи корректную цену целым неотрицательным числом."
            )
            return True

        data["price"] = price
        set_state(user_id, PRODUCT, "stock", data)
        await message.answer(STEP_PROMPTS["stock"])

    elif step == "stock":
        try:
            stock = int(value)

            if stock < 0:
                raise ValueError

        except ValueError:
            await message.answer(
                "⚠️ Введи корректное количество целым неотрицательным числом."
            )
            return True

        try:
            insert_product(
                data["category"], data["title"], data["description"],
                data["price"], stock,
                data.get("title_entities"),
                data.get("description_entities"),
            )
        except KeyError:
            log.exception("В состоянии не хватает полей")
            clear_state(user_id, PRODUCT)
            await message.answer(
                "⚠️ Часть данных товара потеряна.\n" + RESTART_HINT
            )
            return True

        clear_state(user_id, PRODUCT)

        await message.answer(
            "✅ Товар успешно добавлен!\n\n"
            f"📦 Название: {data['title']}\n"
            f"📂 Категория: {data['category']}\n"
            f"💰 Цена: {data['price']} ₽\n"
            f"📊 Количество: {stock}"
        )

    return True


# =========================
# ИЗМЕНЕНИЕ И УДАЛЕНИЕ ТОВАРА
# =========================

def _admin_only(callback):
    return is_admin(callback.from_user.id)


def _short(text, n=40):
    return text if len(text) <= n else text[:n - 1] + "…"


@dp.callback_query(F.data == "admin_products")
async def admin_products(callback: CallbackQuery):
    if not _admin_only(callback):
        await callback.answer("⛔ Доступ запрещён.", show_alert=True)
        return

    await callback.answer()

    with db() as con:
        products = con.execute(
            "SELECT id, title, category FROM products "
            "WHERE active = 1 ORDER BY id DESC LIMIT 60"
        ).fetchall()

    if not products:
        await callback.message.answer("Товаров пока нет.")
        return

    builder = InlineKeyboardBuilder()

    for pr in products:
        builder.button(
            text=_short(f"{pr['id']} · {pr['title']}"),
            callback_data=f"admin_prod:{pr['id']}",
            style="primary"
        )

    builder.button(
        text="⬅️ Админ-панель", callback_data="admin_back", style="primary"
    )
    builder.adjust(1)

    await callback.message.answer(
        "✏️ Выбери товар:", reply_markup=builder.as_markup()
    )


def _product_admin_card(product):
    text = (
        f"📦 #{product['id']} · {product['title']}\n"
        f"📂 Категория: {product['category']}\n"
        f"💰 Цена: {product['price']} ₽\n"
        f"📊 Количество: {product['stock']}\n\n"
        "Что изменить?"
    )
    builder = InlineKeyboardBuilder()
    pid = product["id"]

    for field, label in (
        ("title", "✏️ Название"), ("description", "📝 Описание"),
        ("price", "💰 Цена"), ("stock", "📊 Количество"),
        ("category", "📂 Категория"),
    ):
        builder.button(
            text=label, callback_data=f"admin_pedit:{pid}:{field}",
            style="primary"
        )

    builder.button(
        text="🗑 Удалить", callback_data=f"admin_pdel:{pid}", style="danger"
    )
    builder.button(
        text="⬅️ К списку", callback_data="admin_products", style="primary"
    )
    builder.adjust(2, 2, 1, 1, 1)
    return text, builder.as_markup()


def _get_active_product(product_id):
    with db() as con:
        return con.execute(
            "SELECT * FROM products WHERE id = ? AND active = 1",
            (product_id,)
        ).fetchone()


@dp.callback_query(F.data.startswith("admin_prod:"))
async def admin_product_card(callback: CallbackQuery):
    if not _admin_only(callback):
        await callback.answer("⛔ Доступ запрещён.", show_alert=True)
        return

    await callback.answer()

    try:
        product = _get_active_product(int(callback.data.split(":")[1]))
    except (ValueError, IndexError):
        return

    if not product:
        await callback.message.answer("Товар не найден.")
        return

    text, markup = _product_admin_card(product)
    await callback.message.answer(text, reply_markup=markup)


@dp.callback_query(F.data.startswith("admin_pedit:"))
async def admin_product_edit_start(callback: CallbackQuery):
    if not _admin_only(callback):
        await callback.answer("⛔ Доступ запрещён.", show_alert=True)
        return

    await callback.answer()

    try:
        _, pid, field = callback.data.split(":")
        pid = int(pid)
    except ValueError:
        return

    if field not in EDIT_FIELDS or not _get_active_product(pid):
        await callback.message.answer("Товар не найден.")
        return

    clear_state(callback.from_user.id, PRODUCT)
    set_state(callback.from_user.id, PRODUCT_EDIT, field, {"id": pid})
    await callback.message.answer(
        f"Отправь новое значение: {EDIT_FIELDS[field]}.\n\n"
        "Для отмены отправь /cancel"
    )


@dp.callback_query(F.data.startswith("admin_pdel:"))
async def admin_product_delete_ask(callback: CallbackQuery):
    if not _admin_only(callback):
        await callback.answer("⛔ Доступ запрещён.", show_alert=True)
        return

    await callback.answer()

    try:
        product = _get_active_product(int(callback.data.split(":")[1]))
    except (ValueError, IndexError):
        return

    if not product:
        await callback.message.answer("Товар не найден.")
        return

    builder = InlineKeyboardBuilder()
    builder.button(
        text="🗑 Да, удалить",
        callback_data=f"admin_pdelok:{product['id']}", style="danger"
    )
    builder.button(
        text="⬅️ Отмена",
        callback_data=f"admin_prod:{product['id']}", style="primary"
    )
    builder.adjust(1)
    await callback.message.answer(
        f"Удалить товар «{product['title']}»? "
        "Из каталога он пропадёт, старые заявки сохранятся.",
        reply_markup=builder.as_markup()
    )


@dp.callback_query(F.data.startswith("admin_pdelok:"))
async def admin_product_delete(callback: CallbackQuery):
    if not _admin_only(callback):
        await callback.answer("⛔ Доступ запрещён.", show_alert=True)
        return

    await callback.answer()

    try:
        pid = int(callback.data.split(":")[1])
    except (ValueError, IndexError):
        return

    with db() as con:
        cur = con.execute(
            "UPDATE products SET active = 0 WHERE id = ? AND active = 1",
            (pid,)
        )

    log.info("product %s deleted (active=0) rows=%s", pid, cur.rowcount)
    await callback.message.answer(
        "🗑 Товар удалён." if cur.rowcount else "Товар уже удалён."
    )


async def process_product_edit(message: Message):
    """Принимает новое значение поля товара. True, если сообщение занято."""
    user_id = message.from_user.id
    state = get_state(user_id, PRODUCT_EDIT)

    if not state:
        return False

    field = state.get("step")
    pid = (state.get("data") or {}).get("id")

    if state.get("broken") or field not in EDIT_FIELDS or not pid:
        clear_state(user_id, PRODUCT_EDIT)
        await message.answer("⚠️ Не удалось продолжить. Начни из /admin.")
        return True

    raw_text, raw_ents, source = extract_message_text(message)
    value, ents = strip_with_entities(raw_text, raw_ents)

    if not value:
        log_rejected_message(message, "edit_empty_text")
        await message.answer("⚠️ Отправь текст.")
        return True

    if not _get_active_product(pid):
        clear_state(user_id, PRODUCT_EDIT)
        await message.answer("Товар не найден.")
        return True

    sets, args = [], []

    if field in ("price", "stock"):
        try:
            number = int(value)
            if number < 0:
                raise ValueError
        except ValueError:
            await message.answer("⚠️ Введи целое неотрицательное число.")
            return True
        sets, args = [f"{field} = ?"], [number]
    elif field == "category":
        sets, args = ["category = ?"], [value]
    else:
        sets = [f"{field} = ?", f"{field}_entities = ?"]
        args = [value, json.dumps(ents, ensure_ascii=False) if ents else None]

        if field == "title":
            icon_id, _ = leading_custom_emoji(value, ents)
            sets.append("icon_custom_emoji_id = ?")
            args.append(icon_id)

    with db() as con:
        con.execute(
            f"UPDATE products SET {', '.join(sets)} WHERE id = ?",
            (*args, pid)
        )

    clear_state(user_id, PRODUCT_EDIT)
    log.info("product %s: %s updated (source=%s, len=%s)",
             pid, field, source, len(value))

    text, markup = _product_admin_card(_get_active_product(pid))
    await message.answer("✅ Сохранено.\n\n" + text, reply_markup=markup)
    return True


# =========================
# ПОПОЛНЕНИЕ ТОВАРА И РАССЫЛКА
# =========================

class RegisterUserMiddleware(BaseMiddleware):
    """Запоминает пользователей, чтобы можно было сделать рассылку."""

    async def __call__(self, handler, event, data):
        user = getattr(event, "from_user", None)
        message = event.message if isinstance(event, CallbackQuery) else event
        chat = getattr(message, "chat", None)

        # Писать в личку можно только тем, кто сам открыл бота, поэтому
        # участников чата (@goldstorchat) в получатели не записываем.
        # 777000 — служебный аккаунт Telegram.
        if (user and not user.is_bot and user.id != 777000
                and chat and chat.type == "private"):
            try:
                with db() as con:
                    con.execute("""
                        INSERT INTO users (user_id, username, created_at)
                        VALUES (?, ?, ?)
                        ON CONFLICT(user_id) DO UPDATE SET
                            username = excluded.username
                    """, (user.id, user.username,
                          datetime.utcnow().isoformat()))
            except Exception:
                log.exception("Не удалось сохранить пользователя")

        return await handler(event, data)


dp.message.outer_middleware(RegisterUserMiddleware())
dp.callback_query.outer_middleware(RegisterUserMiddleware())

_background_tasks = set()


@dp.callback_query(F.data == "admin_users")
async def admin_users(callback: CallbackQuery):
    if not _admin_only(callback):
        await callback.answer("⛔ Доступ запрещён.", show_alert=True)
        return

    await callback.answer()

    now = datetime.utcnow()
    day = (now - timedelta(days=1)).isoformat()
    week = (now - timedelta(days=7)).isoformat()

    with db() as con:
        total = con.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        today = con.execute(
            "SELECT COUNT(*) FROM users WHERE created_at >= ?", (day,)
        ).fetchone()[0]
        weekly = con.execute(
            "SELECT COUNT(*) FROM users WHERE created_at >= ?", (week,)
        ).fetchone()[0]
        buyers = con.execute(
            "SELECT COUNT(DISTINCT user_id) FROM orders"
        ).fetchone()[0]

    await callback.message.answer(
        "👥 Пользователи бота\n\n"
        f"Всего: {total}\n"
        f"За 24 часа: {today}\n"
        f"За 7 дней: {weekly}\n"
        f"Оформляли заказ: {buyers}\n\n"
        "Считаются все, кто писал боту или нажимал кнопки "
        "(включая /start) с момента добавления статистики; "
        "ранее — только те, кто делал заказы.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(
                text="⬅️ Админ-панель", callback_data="admin_back",
                style="primary"
            )
        ]])
    )


def sales_period_bounds(period):
    now = datetime.now()
    if period == "today":
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        label = "сегодня"
    elif period == "week":
        start = (now - timedelta(days=6)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        label = "за 7 дней"
    else:
        start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        label = "за месяц"
    return start.strftime("%Y-%m-%d %H:%M:%S"), label


def sales_period_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="Сегодня", callback_data="admin_sales:today", style="success"),
            InlineKeyboardButton(text="7 дней", callback_data="admin_sales:week", style="primary"),
            InlineKeyboardButton(text="Месяц", callback_data="admin_sales:month", style="primary"),
        ],
        [InlineKeyboardButton(text="⬅️ Админ-панель", callback_data="admin_back", style="primary")]
    ])


async def show_sales_stats(target, period="today"):
    start, label = sales_period_bounds(period)
    with db() as con:
        summary = con.execute(
            "SELECT COUNT(*) AS orders_count, COALESCE(SUM(total), 0) AS revenue, "
            "COALESCE(SUM(CASE WHEN bols_cost IS NOT NULL "
            "THEN total - bols_cost WHEN zeto_cost IS NOT NULL AND "
            "LOWER(COALESCE(zeto_currency, '')) IN ('rub','руб','₽','rur') "
            "THEN total - zeto_cost ELSE 0 END), 0) AS known_profit, "
            "SUM(CASE WHEN zeto_cost IS NULL AND bols_cost IS NULL THEN 1 ELSE 0 END) AS no_cost "
            "FROM orders WHERE status = 'confirmed' AND created_at >= ?",
            (start,)
        ).fetchone()
        rows = con.execute(
            "SELECT p.title, COUNT(*) AS qty, COALESCE(SUM(o.total),0) AS revenue, "
            "COALESCE(SUM(CASE WHEN o.bols_cost IS NOT NULL "
            "THEN o.total - o.bols_cost WHEN o.zeto_cost IS NOT NULL AND "
            "LOWER(COALESCE(o.zeto_currency, '')) IN ('rub','руб','₽','rur') "
            "THEN o.total - o.zeto_cost ELSE 0 END),0) AS profit, "
            "SUM(CASE WHEN o.zeto_cost IS NULL AND o.bols_cost IS NULL THEN 1 ELSE 0 END) AS no_cost "
            "FROM orders o JOIN products p ON p.id=o.product_id "
            "WHERE o.status='confirmed' AND o.created_at >= ? "
            "GROUP BY p.id, p.title ORDER BY qty DESC, revenue DESC LIMIT 20",
            (start,)
        ).fetchall()

    count = summary["orders_count"] or 0
    lines = [
        f"📊 Продажи {label}",
        "",
        f"Заказов: {count}",
        f"Выручка: {summary['revenue']} ₽",
        f"Прибыль по известной закупке: {round(summary['known_profit'], 2)} ₽",
        f"Заказов без сохранённой закупочной цены: {summary['no_cost'] or 0}",
        "",
        "По товарам:"
    ]
    if rows:
        for r in rows:
            profit_text = f"{round(r['profit'], 2)} ₽"
            if r["no_cost"]:
                profit_text += f" (неизвестна себестоимость у {r['no_cost']} шт.)"
            lines.append(
                f"• {r['title']} — {r['qty']} шт. | "
                f"выручка {r['revenue']} ₽ | прибыль {profit_text}"
            )
    else:
        lines.append("Продаж за этот период пока нет.")
    lines += ["", "Прибыль учитывает заказы Zetocnik и BolsStore с сохранённой ценой закупки. Старые заказы и товары из собственного запаса без себестоимости в расчёт прибыли не входят."]
    await target.answer("\n".join(lines), reply_markup=sales_period_keyboard())


@dp.callback_query(F.data == "admin_sales")
@dp.callback_query(F.data.startswith("admin_sales:"))
async def admin_sales(callback: CallbackQuery):
    if not _admin_only(callback):
        await callback.answer("⛔ Доступ запрещён.", show_alert=True)
        return
    await callback.answer()
    period = callback.data.split(":", 1)[1] if ":" in callback.data else "today"
    if period not in ("today", "week", "month"):
        period = "today"
    await show_sales_stats(callback.message, period)


@dp.callback_query(F.data == "admin_restock")
async def admin_restock(callback: CallbackQuery):
    if not _admin_only(callback):
        await callback.answer("⛔ Доступ запрещён.", show_alert=True)
        return

    await callback.answer()

    with db() as con:
        products = con.execute(
            "SELECT id, title, stock FROM products "
            "WHERE active = 1 ORDER BY id DESC LIMIT 60"
        ).fetchall()

    if not products:
        await callback.message.answer("Товаров пока нет.")
        return

    builder = InlineKeyboardBuilder()

    for pr in products:
        builder.button(
            text=_short(f"{pr['title']} · {pr['stock']} шт."),
            callback_data=f"admin_rs:{pr['id']}",
            style="primary"
        )

    builder.button(
        text="⬅️ Админ-панель", callback_data="admin_back", style="primary"
    )
    builder.adjust(1)

    await callback.message.answer(
        "📥 Какой товар пополнить?", reply_markup=builder.as_markup()
    )


@dp.callback_query(F.data.startswith("admin_rs:"))
async def admin_restock_pick(callback: CallbackQuery):
    if not _admin_only(callback):
        await callback.answer("⛔ Доступ запрещён.", show_alert=True)
        return

    await callback.answer()

    try:
        product = _get_active_product(int(callback.data.split(":")[1]))
    except (ValueError, IndexError):
        return

    if not product:
        await callback.message.answer("Товар не найден.")
        return

    uid = callback.from_user.id
    clear_state(uid, PRODUCT)
    clear_state(uid, PRODUCT_EDIT)
    set_state(uid, RESTOCK, "qty", {"id": product["id"]})
    await callback.message.answer(
        f"📥 {product['title']}\n"
        f"Сейчас в наличии: {product['stock']}, цена {product['price']} ₽.\n\n"
        "Сколько штук добавить? Отправь целое число.\n\n"
        "Для отмены отправь /cancel"
    )


async def process_restock_qty(message: Message):
    user_id = message.from_user.id
    state = get_state(user_id, RESTOCK)

    if not state:
        return False

    pid = (state.get("data") or {}).get("id")

    if state.get("broken") or not pid:
        clear_state(user_id, RESTOCK)
        await message.answer("⚠️ Не удалось продолжить. Начни из /admin.")
        return True

    value = (message.text or "").strip()

    try:
        qty = int(value)
        if qty <= 0:
            raise ValueError
    except ValueError:
        await message.answer("⚠️ Введи целое число больше нуля.")
        return True

    product = _get_active_product(pid)
    clear_state(user_id, RESTOCK)

    if not product:
        await message.answer("Товар не найден.")
        return True

    with db() as con:
        total_users = con.execute(
            "SELECT COUNT(*) FROM users WHERE user_id != ?", (user_id,)
        ).fetchone()[0]

    builder = InlineKeyboardBuilder()
    builder.button(
        text=f"📣 Пополнить и оповестить ({total_users})",
        callback_data=f"admin_rsok:{pid}:{qty}:1", style="success"
    )
    builder.button(
        text="📥 Пополнить без рассылки",
        callback_data=f"admin_rsok:{pid}:{qty}:0", style="primary"
    )
    builder.button(
        text="⬅️ Отмена", callback_data="admin_back", style="primary"
    )
    builder.adjust(1)

    await message.answer(
        f"{product['title']}: +{qty} шт. "
        f"(будет {product['stock'] + qty}), цена {product['price']} ₽.\n\n"
        f"Рассылка уйдёт {total_users} пользователям и в канал {CHANNEL_ID}.",
        reply_markup=builder.as_markup()
    )
    return True


def restock_text(product, qty):
    return compose(
        (product["title"], parse_entities(product["title_entities"])),
        f"\n✅ Добавлено: {qty}\n"
        f"📦 В наличии: {product['stock']}\n"
        f"💰 Цена: {product['price']} ₽"
    )


async def send_broadcast(chat_id, text, **kwargs):
    """Возвращает "sent", "unreachable" или "failed"."""
    try:
        try:
            await bot.send_message(chat_id, text, **kwargs)
        except TelegramRetryAfter as e:
            await asyncio.sleep(e.retry_after + 1)
            await bot.send_message(chat_id, text, **kwargs)
        return "sent"
    except TelegramForbiddenError:
        return "unreachable"
    except TelegramBadRequest as e:
        reason = str(e)
        if ("chat not found" in reason
                or "USER_BOT_TO_BOT_DISABLED" in reason):
            return "unreachable"
        log.exception("рассылка: не доставлено chat=%s", chat_id)
        return "failed"
    except Exception:
        log.exception("рассылка: не доставлено chat=%s", chat_id)
        return "failed"


async def post_to_channel(text, **kwargs):
    """Публикует рассылку в канале. Возвращает строку для отчёта админу."""
    try:
        await bot.send_message(CHANNEL_ID, text, **kwargs)
        return f"Канал {CHANNEL_ID}: опубликовано"
    except Exception as e:
        log.exception("рассылка: не опубликовано в канале")
        return (
            f"⚠️ Канал {CHANNEL_ID}: не опубликовано. "
            + describe_telegram_error(e)
            + "\nПроверь, что бот — админ канала с правом публикации."
        )


async def broadcast_restock(admin_id, product, qty):
    text, ents = restock_text(product, qty)
    entities = to_message_entities(ents, text)

    markup = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text="🛒 Купить сейчас",
            callback_data=f"product:{product['id']}",
            style="primary"
        )
    ]])

    # В канале кнопка ведёт в бота: callback ответил бы прямо в канал.
    try:
        me = await bot.get_me()
        channel_markup = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(
                text="🛒 Купить в боте",
                url=f"https://t.me/{me.username}",
                style="primary"
            )
        ]])
    except Exception:
        log.exception("рассылка: не удалось узнать username бота")
        channel_markup = None

    channel_report = await post_to_channel(
        text, entities=entities, reply_markup=channel_markup
    )

    with db() as con:
        ids = [r["user_id"] for r in con.execute(
            "SELECT user_id FROM users WHERE user_id > 0 AND user_id != 777000"
        )]
    if admin_id and admin_id not in ids:
        ids.append(admin_id)

    counts = {"sent": 0, "unreachable": 0, "failed": 0}

    for uid in ids:
        counts[await send_broadcast(
            uid, text, entities=entities, reply_markup=markup
        )] += 1
        await asyncio.sleep(0.05)

    log.info("restock broadcast product=%s %s", product["id"], counts)

    try:
        await bot.send_message(
            admin_id,
            "📣 Рассылка завершена.\n\n"
            f"{channel_report}\n"
            f"Доставлено: {counts['sent']}\n"
            f"Не открывали бота или заблокировали: {counts['unreachable']}\n"
            f"Ошибок: {counts['failed']}"
        )
    except Exception:
        log.exception("Не удалось отправить отчёт о рассылке")


@dp.callback_query(F.data.startswith("admin_rsok:"))
async def admin_restock_confirm(callback: CallbackQuery):
    if not _admin_only(callback):
        await callback.answer("⛔ Доступ запрещён.", show_alert=True)
        return

    await callback.answer()

    try:
        _, pid, qty, notify = callback.data.split(":")
        pid, qty, notify = int(pid), int(qty), notify == "1"
        if qty <= 0:
            raise ValueError
    except ValueError:
        return

    # Убираем кнопки, чтобы повторное нажатие не пополнило дважды.
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass

    with db() as con:
        cur = con.execute(
            "UPDATE products SET stock = stock + ? "
            "WHERE id = ? AND active = 1", (qty, pid)
        )

    product = _get_active_product(pid)

    if not cur.rowcount or not product:
        await callback.message.answer("Товар не найден.")
        return

    log.info("restock product=%s +%s -> %s notify=%s",
             pid, qty, product["stock"], notify)

    await callback.message.answer(
        f"✅ {product['title']}: добавлено {qty}, "
        f"в наличии {product['stock']}."
        + ("\n📣 Рассылка запущена." if notify else "")
    )

    if notify:
        task = asyncio.create_task(
            broadcast_restock(callback.from_user.id, product, qty)
        )
        _background_tasks.add(task)
        task.add_done_callback(_background_tasks.discard)


# =========================
# РЕДАКТИРОВАНИЕ ДОКУМЕНТОВ
# =========================

@dp.callback_query(F.data.startswith("admin_edit:"))
async def admin_edit_document(callback: CallbackQuery):

    if not is_admin(callback.from_user.id):
        await callback.answer(
            "⛔ Доступ запрещён.",
            show_alert=True
        )
        return

    await callback.answer()

    document_name = callback.data.split(":", 1)[1]

    if document_name not in ("privacy", "rules"):
        return

    set_state(callback.from_user.id, DOCUMENT, document_name, {})

    title = (
        "политику конфиденциальности"
        if document_name == "privacy"
        else "пользовательское соглашение"
    )

    await callback.message.answer(
        f"✏️ Редактирование: {title}\n\n"
        "Отправь следующим сообщением новый полный текст документа.\n\n"
        "Для отмены отправь /cancel"
    )


@dp.message(Command("cancel"))
async def cancel_edit(message: Message):
    if not is_admin(message.from_user.id):
        return

    cancelled = clear_state(message.from_user.id)

    if cancelled:
        await message.answer("❌ Действие отменено.")
    else:
        await message.answer("Сейчас ничего не редактируется.")


def _in_topup(message: Message):
    return bool(message.from_user
                and get_state(message.from_user.id, TOPUP))


@dp.message(F.text & ~F.text.startswith("/"), _in_topup)
async def topup_amount_text(message: Message):
    digits = message.text.strip().replace(" ", "")
    if not digits.isdigit():
        await message.answer("⚠️ Отправь сумму числом, например 750.")
        return
    amount = int(digits)
    st = get_state(message.from_user.id, TOPUP)
    if st and st.get("step") == "sbp":
        if amount > SBP_MAX:
            await message.answer(
                f"Максимум {SBP_MAX} ₽ за одно пополнение. "
                "Если нужно больше — пополните несколькими платежами.")
            return
        if amount < SBP_MIN:
            await message.answer(f"Минимум {SBP_MIN} ₽ за одно пополнение.")
            return
        if not platega_enabled():
            clear_state(message.from_user.id, TOPUP)
            await message.answer(
                "Оплата через СБП скоро будет доступна. "
                "Пока пополнить рублями можно через @fenaco.",
                reply_markup=back_menu())
            return
    clear_state(message.from_user.id, TOPUP)
    await start_topup(message, message.from_user, amount)


REVIEW_CHANNEL_ID = "@goldnreviews"
REVIEW_BOT_USERNAME = "@goldestore_bot"


def review_button(order_id):
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text="⭐ Оставить отзыв",
            callback_data=f"review_start:{order_id}",
            style="success"
        )
    ]])


async def invite_review(user_id, order_id, product_title):
    """Создаёт постоянный запрос отзыва и предлагает покупателю его оставить."""
    with db() as con:
        con.execute("""
            INSERT OR IGNORE INTO review_requests
                (order_id, user_id, product_title, status, created_at)
            VALUES (?, ?, ?, 'pending', ?)
        """, (
            order_id, user_id, product_title,
            datetime.utcnow().isoformat()
        ))

    try:
        await bot.send_message(
            user_id,
            "⭐ Спасибо за покупку в Gold Store!\n\n"
            "Будем рады твоему отзыву. Нажми кнопку ниже, затем отправь "
            f"текст отзыва и обязательно укажи {REVIEW_BOT_USERNAME} "
            "прямо в тексте.",
            reply_markup=review_button(order_id)
        )
    except Exception:
        log.exception("Не удалось отправить приглашение оставить отзыв: order=%s", order_id)


@dp.callback_query(F.data.startswith("review_start:"))
async def review_start(callback: CallbackQuery):
    try:
        order_id = int(callback.data.split(":", 1)[1])
    except (ValueError, IndexError):
        await callback.answer("Не удалось определить заказ.", show_alert=True)
        return

    with db() as con:
        row = con.execute(
            "SELECT * FROM review_requests WHERE order_id=? AND user_id=?",
            (order_id, callback.from_user.id)
        ).fetchone()
        if not row:
            await callback.answer("Запрос отзыва не найден.", show_alert=True)
            return
        if row["status"] == "published":
            await callback.answer("Отзыв по этому заказу уже опубликован.", show_alert=True)
            return
        con.execute(
            "UPDATE review_requests SET status='writing' WHERE order_id=? AND user_id=?",
            (order_id, callback.from_user.id)
        )

    await callback.answer()
    await callback.message.answer(
        "✍️ Напиши отзыв одним сообщением.\n\n"
        f"Обязательно добавь в текст {REVIEW_BOT_USERNAME}. "
        "Например: «Спасибо за покупку! @goldestore_bot»\n\n"
        "После отправки бот разместит отзыв в канале @goldnreviews."
    )


def _is_review_waiting(message: Message):
    if not message.from_user or not message.text:
        return False
    with db() as con:
        row = con.execute(
            "SELECT 1 FROM review_requests WHERE user_id=? AND status='writing' "
            "ORDER BY created_at DESC LIMIT 1",
            (message.from_user.id,)
        ).fetchone()
    return row is not None


@dp.message(F.text & ~F.text.startswith("/"), _is_review_waiting)
async def receive_review(message: Message):
    review_text = (message.text or "").strip()
    if len(review_text) < 3:
        await message.answer("Отзыв слишком короткий. Напиши чуть подробнее.")
        return
    if len(review_text) > 3000:
        await message.answer("Отзыв слишком длинный. Максимум 3000 символов.")
        return
    if REVIEW_BOT_USERNAME.casefold() not in review_text.casefold():
        await message.answer(
            f"⚠️ Не забудь указать {REVIEW_BOT_USERNAME} прямо в тексте отзыва. "
            "Отправь отзыв ещё раз."
        )
        return

    with db() as con:
        row = con.execute(
            "SELECT * FROM review_requests WHERE user_id=? AND status='writing' "
            "ORDER BY created_at DESC LIMIT 1",
            (message.from_user.id,)
        ).fetchone()

    if not row:
        return

    try:
        # Пересылаем сообщение покупателя как есть, с указанием автора.
        await bot.forward_message(
            REVIEW_CHANNEL_ID,
            from_chat_id=message.chat.id,
            message_id=message.message_id
        )
    except Exception:
        log.exception("Не удалось опубликовать отзыв: order=%s", row["order_id"])
        await message.answer(
            "⚠️ Не получилось отправить отзыв в канал. Попробуй ещё раз чуть позже."
        )
        return

    with db() as con:
        con.execute(
            "UPDATE review_requests SET status='published', review_text=?, "
            "published_at=? WHERE order_id=? AND user_id=? AND status='writing'",
            (
                review_text, datetime.utcnow().isoformat(),
                row["order_id"], message.from_user.id
            )
        )

    await message.answer("✅ Спасибо! Отзыв опубликован в канале @goldnreviews.")


@dp.message(F.text & ~F.text.startswith("/"))
async def receive_text(message: Message):
    user_id = message.from_user.id

    if not is_admin(user_id):
        return

    # Произвольная рассылка администратору и всем пользователям.
    broadcast_state = get_state(user_id, "broadcast")
    if broadcast_state:
        text = (message.text or "").strip()
        if not text:
            await message.answer("⚠️ Отправь непустой текст рассылки.")
            return
        if len(text) > 4000:
            await message.answer("⚠️ Максимум 4000 символов. Сократи текст.")
            return

        entities = entities_to_list(message.entities)
        with db() as con:
            ids = [r["user_id"] for r in con.execute(
                "SELECT user_id FROM users "
                "WHERE user_id > 0 AND user_id != 777000"
            )]
        if user_id not in ids:
            ids.append(user_id)

        clear_state(user_id, "broadcast")
        counts = {"sent": 0, "unreachable": 0, "failed": 0}
        telegram_entities = to_message_entities(entities, text)
        await message.answer(
            f"📣 Начинаю рассылку: канал {CHANNEL_ID} и "
            f"{len(ids)} получателей. Тебе тоже придёт это сообщение."
        )
        channel_report = await post_to_channel(
            text, entities=telegram_entities
        )
        for uid in ids:
            counts[await send_broadcast(
                uid, text, entities=telegram_entities
            )] += 1
            await asyncio.sleep(0.05)

        await message.answer(
            "✅ Рассылка завершена.\n\n"
            f"{channel_report}\n"
            f"Доставлено: {counts['sent']}\n"
            f"Не открывали бота или заблокировали: {counts['unreachable']}\n"
            f"Ошибок: {counts['failed']}"
        )
        return

    # Сначала проверяем, идёт ли добавление товара.
    if await process_product_add(message):
        return

    if await process_product_edit(message):
        return

    if await process_restock_qty(message):
        return

    if await process_items_text(message):
        return

    # Затем проверяем редактирование документов.
    doc_state = get_state(user_id, DOCUMENT)

    if not doc_state:
        return

    document_name = doc_state.get("step")

    if document_name not in ("privacy", "rules"):
        clear_state(user_id, DOCUMENT)
        await message.answer(
            "⚠️ Не удалось восстановить редактирование документа. "
            "Начни заново из /admin."
        )
        return

    content = message.text.strip()

    if len(content) < 20:
        await message.answer(
            "⚠️ Текст слишком короткий. Отправь полный документ."
        )
        return

    if len(content) > 15000:
        await message.answer(
            "⚠️ Документ слишком большой. Максимум 15000 символов."
        )
        return

    save_document(document_name, content)
    clear_state(user_id, DOCUMENT)

    await message.answer(
        "✅ Документ успешно сохранён!\n\n"
        "Теперь покупатели увидят обновлённую версию "
        "при нажатии соответствующей кнопки."
    )


@dp.callback_query(F.data == "admin_documents")
async def admin_documents(callback: CallbackQuery):

    if not is_admin(callback.from_user.id):
        await callback.answer(
            "⛔ Доступ запрещён.",
            show_alert=True
        )
        return

    await callback.answer()

    await callback.message.answer(
        "👁 Выбери документ для просмотра:",
        reply_markup=document_admin_menu()
    )


@dp.callback_query(F.data.startswith("admin_view:"))
async def admin_view_document(callback: CallbackQuery):

    if not is_admin(callback.from_user.id):
        await callback.answer(
            "⛔ Доступ запрещён.",
            show_alert=True
        )
        return

    await callback.answer()

    document_name = callback.data.split(":", 1)[1]

    if document_name not in ("privacy", "rules"):
        return

    document_text = get_document(document_name)

    await answer_document(
        callback.message, document_text, document_admin_menu()
    )


# =========================
# ГЛАВНОЕ МЕНЮ
# =========================

@dp.callback_query(F.data == "home")
async def home_callback(callback: CallbackQuery):
    await callback.answer()

    text = (
        "💚 Gold Store\n\n"
        "Выбери нужный раздел ниже 👇"
    )

    try:
        await callback.message.edit_caption(
            caption=text,
            reply_markup=main_menu()
        )
    except Exception:
        await callback.message.answer(
            text,
            reply_markup=main_menu()
        )


async def answer_with_icon_fallback(message, text, build_markup,
                                    entities=None):
    """Если Telegram отклонил icon_custom_emoji_id (например, у владельца
    бота нет Premium), показываем те же кнопки без иконок."""
    try:
        await message.answer(text, reply_markup=build_markup(True),
                             entities=entities)
    except TelegramBadRequest as e:
        log.warning("кнопки с icon_custom_emoji_id отклонены: %s", e)
        await message.answer(text, reply_markup=build_markup(False))


def category_title_with_icon(category):
    """Текст «📦 Категория: <название>», где обычный эмодзи в начале названия
    (или заглушка) заменён Premium Emoji категории. -> (text, entities)."""
    prefix = "📦 Категория: "
    text = f"{prefix}{category}"
    icon_id = get_category_icons().get(category)

    if not icon_id:
        return text, None

    rest = strip_leading_symbols(category)
    lead = category[:len(category) - len(rest)].strip() if rest != category \
        else ""

    if lead:
        name_part = category
        emoji = lead
        offset = u16(prefix) + u16(category[:category.index(lead)])
    else:
        emoji = "⭐"
        name_part = f"{emoji} {category}"
        offset = u16(prefix)

    text = prefix + name_part
    return text, to_message_entities([{
        "type": "custom_emoji", "offset": offset, "length": u16(emoji),
        "custom_emoji_id": icon_id,
    }], text)


@dp.message(Command("category_icon"))
async def category_icon_cmd(message: Message):
    """/category_icon Категория | <Premium Emoji>  (или | - чтобы убрать)"""
    if not is_admin(message.from_user.id):
        return

    full = message.text or ""
    body = full.split(None, 1)[1] if len(full.split(None, 1)) > 1 else ""
    name, _, tail = body.partition("|")
    name = name.strip()

    if not name or not tail.strip():
        await message.answer(
            "Формат:\n/category_icon категория | Premium Emoji\n"
            "Чтобы убрать иконку: /category_icon категория | -"
        )
        return

    if tail.strip() == "-":
        with db() as con:
            for r in con.execute("SELECT category FROM category_icons"):
                if category_key(r["category"]) == category_key(name):
                    con.execute(
                        "DELETE FROM category_icons WHERE category = ?",
                        (r["category"],)
                    )
        await message.answer("✅ Иконка категории убрана.")
        return

    icon_id = next(
        (e.custom_emoji_id for e in (message.entities or [])
         if e.type == "custom_emoji"), None
    )

    if not icon_id:
        await message.answer("⚠️ Вставь Premium Emoji после «|».")
        return

    with db() as con:
        existing = [
            r["category"] for r in con.execute(
                "SELECT DISTINCT category FROM products"
            )
        ]
        targets = [
            c for c in existing
            if c == name or category_key(c) == category_key(name)
        ]

        if not targets:
            log.warning("category_icon: категория %r не найдена", name)
            await message.answer(
                "⚠️ Категория не найдена. Существующие: "
                + (", ".join(existing) or "нет")
            )
            return

        for c in targets:
            con.execute(
                "INSERT OR REPLACE INTO category_icons VALUES (?, ?)",
                (c, icon_id)
            )

    log.info("category_icon saved for %s", targets)
    await message.answer(
        "✅ Иконка категории сохранена: " + ", ".join(targets)
    )


# =========================
# МАГАЗИН
# =========================

@dp.callback_query(F.data == "shop")
async def shop(callback: CallbackQuery):
    await callback.answer()

    with db() as con:
        rows = con.execute("""
            SELECT DISTINCT category
            FROM products
            WHERE active = 1
            ORDER BY category
        """).fetchall()

    categories = [row["category"] for row in rows]

    if not categories:
        await callback.message.answer(
            "📦 Каталог пока пуст.\n\n"
            "Скоро здесь появятся товары.",
            reply_markup=back_menu()
        )
        return

    await answer_with_icon_fallback(
        callback.message,
        "🛒 Магазин\n\nВыбери категорию:",
        lambda use_icons: categories_menu(categories, use_icons)
    )


@dp.callback_query(F.data.startswith("cat:"))
async def category(callback: CallbackQuery):
    await callback.answer()

    category_name = callback.data[4:]

    with db() as con:
        products = con.execute("""
            SELECT *
            FROM products
            WHERE category = ?
            AND active = 1
            ORDER BY id DESC
        """, (category_name,)).fetchall()

    if not products:
        await callback.message.answer(
            "В этой категории пока нет товаров.",
            reply_markup=back_menu()
        )
        return

    title, title_ents = category_title_with_icon(category_name)
    text = f"{title}\n\nВыбери товар:"

    await answer_with_icon_fallback(
        callback.message,
        text,
        lambda use_icons: products_menu(products, category_name, use_icons),
        entities=title_ents
    )


# =========================
# КАРТОЧКА ТОВАРА
# =========================

@dp.callback_query(F.data.startswith("product:"))
async def product_card(callback: CallbackQuery):
    await callback.answer()

    try:
        product_id = int(callback.data.split(":")[1])
    except (ValueError, IndexError):
        return

    with db() as con:
        product = con.execute(
            "SELECT * FROM products WHERE id = ? AND active = 1",
            (product_id,)
        ).fetchone()

    if not product:
        await callback.message.answer("Товар не найден.")
        return

    text, ents = compose(
        "📦 ",
        (product["title"], parse_entities(product["title_entities"])),
        "\n\n",
        (product["description"],
         parse_entities(product["description_entities"])),
        f"\n\n💰 Цена: {product['price']} ₽\n"
        f"📊 Наличие: {product['stock']}\n"
        f"🔥 Продано: {product['sold']}"
    )

    chunks = split_with_entities(text, ents)

    try:
        for index, (chunk, chunk_ents) in enumerate(chunks):
            last = index == len(chunks) - 1
            await callback.message.answer(
                chunk,
                entities=to_message_entities(chunk_ents, chunk),
                reply_markup=product_menu(product_id) if last else None
            )
    except TelegramAPIError as error:
        log.exception("Не удалось отправить карточку товара %s", product_id)
        await callback.message.answer(
            "⚠️ Не удалось показать товар. " + describe_telegram_error(error)
        )


# =========================
# ОФОРМЛЕНИЕ ЗАЯВКИ
# =========================

async def buy_with_balance(callback, product):
    user = callback.from_user
    price = product["price"]
    balance_now = get_balance(user.id)

    if balance_now < price:
        await callback.message.answer(
            f"💰 Не хватает средств.\n\n"
            f"Цена: {price} ₽\nНа балансе: {balance_now} ₽\n"
            f"Нужно пополнить минимум на {price - balance_now} ₽.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(
                    text="➕ Пополнить баланс", callback_data="balance",
                    style="success"
                )],
                [InlineKeyboardButton(
                    text="⬅️ Назад в меню", callback_data="home"
                )],
            ])
        )
        return

    with db() as con:
        paid = con.execute(
            "UPDATE users SET balance = balance - ? "
            "WHERE user_id = ? AND balance >= ?",
            (price, user.id, price)
        ).rowcount
        took = con.execute(
            "UPDATE products SET stock = stock - 1 "
            "WHERE id = ? AND active = 1 AND stock > 0", (product["id"],)
        ).rowcount if paid else 0

        if not (paid and took):
            con.rollback()
            ok = False
        else:
            order_id = con.execute("""
                INSERT INTO orders (user_id, username, product_id, total,
                                    status, created_at)
                VALUES (?, ?, ?, ?, 'new', ?)
            """, (
                user.id, user.username or "", product["id"], price,
                datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            )).lastrowid
            reward_referrer(con, order_id, user.id, price)
            pc = con.execute("SELECT active_promo FROM users WHERE user_id=?", (user.id,)).fetchone()["active_promo"]
            if pc:
                con.execute("UPDATE promo_codes SET uses=uses+1 WHERE code=?", (pc,))
                con.execute("UPDATE users SET active_promo=NULL WHERE user_id=?", (user.id,))
            ok = True

    if not ok:
        await callback.message.answer(
            "⚠️ Не удалось оформить покупку: товар закончился "
            "или недостаточно средств. Деньги не списаны.",
            reply_markup=back_menu()
        )
        return

    await callback.message.answer(
        f"✅ Заказ №{order_id} оплачен с баланса!\n\n"
        f"📦 Товар: {product['title']}\n"
        f"💰 Списано: {price} ₽\n"
        f"💳 Остаток: {get_balance(user.id)} ₽\n\n"
        "Администратор скоро выдаст товар.",
        reply_markup=back_menu()
    )
    await invite_review(user.id, order_id, product["title"])

    await notify_admin_paid_order(
        order_id, product["title"], price, user.id, "с баланса"
    )

    # Запускаем автоматическую выдачу/закупку у привязанного поставщика.
    task = asyncio.create_task(fulfill_order(order_id))
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


# Ключ кнопки = callback_data до первого ":" -> понятное название.
BUTTON_LABELS = {
    "shop": "Магазин",
    "balance": "Пополнить баланс",
    "profile": "Профиль",
    "help": "Помощь",
    "privacy": "Политика конфиденциальности",
    "rules": "Пользовательское соглашение",
    "home": "Назад в меню / Главное меню",
    "check_subscription": "Проверить подписку",
    "cat": "Кнопки категорий",
    "product": "Кнопки товаров",
    "buy": "Купить",
    "pay_usdt": "Оплата USDT",
    "pay_stars": "Оплата Stars",
    "topup": "Суммы пополнения",
    "topup_custom": "Другая сумма",
    "topup_check": "Проверить оплату",
    "pay_rub": "Оплатить в рублях",
    "balance_buy": "Оплатить с баланса",
    "balance_sbp": "СБП (пополнение)",
    "balance_card": "Карта (пополнение)",
    "open_card": "Оплатить картой",
    "balance_method:usdt": "USDT (пополнение)",
    "balance_method:stars": "Telegram Stars (пополнение)",
    "open_sbp": "Оплатить СБП",
    "open_usdt": "Оплатить USDT",
    "open_pay": "Оплатить",
    "confirm_order": "Подтвердить заказ",
    "admin_edit": "Изменить политику / соглашение",
    "admin_add_product": "Добавить товар",
    "admin_users": "Сколько людей в боте",
    "admin_restock": "Пополнить товар",
    "admin_products": "Изменить / удалить товар",
    "admin_documents": "Просмотреть документы",
    "admin_orders": "Последние заявки",
    "admin_commands": "Список команд",
    "admin_back": "В админ-панель",
}

BUTTON_ALIASES = {
    "баланс": "balance", "с баланса": "balance_buy",
    "pay_balance": "balance_buy", "сбп": "balance_sbp",
    "карта": "balance_card", "картой": "balance_card",
    "рубли": "pay_rub", "в рублях": "pay_rub",
    "usdt": "pay_usdt", "ustd": "pay_usdt", "оплата usdt": "pay_usdt",
    "stars": "pay_stars", "звезды": "pay_stars", "звёзды": "pay_stars",
    "оплата stars": "pay_stars",
    "купить": "buy", "магазин": "shop", "профиль": "profile",
    "помощь": "help", "назад": "home", "меню": "home",
    "политика": "privacy", "соглашение": "rules",
    "пополнить": "balance", "пополнить баланс": "balance",
}


# Кнопки-ссылки не имеют callback_data: узнаём их по тексту.
URL_BUTTON_KEYS = {
    "оплатить сбп": "open_sbp",
    "оплатить usdt": "open_usdt",
    "оплатить картой": "open_card",
    "оплатить в рублях": "pay_rub",
    "оплатить": "open_pay",
}


def button_icon_key(btn):
    if btn.url:
        return URL_BUTTON_KEYS.get(strip_emoji(btn.text).casefold())
    data = btn.callback_data or ""
    if data in BUTTON_LABELS:
        return data
    key = data.split(":")[0]
    # Иконка способа не ставится на суммы balance_sbp:N / balance_card:N.
    return None if key in ("balance_sbp", "balance_card") else key


def resolve_button_key(name):
    name = strip_emoji((name or "").strip()).casefold()
    if name in BUTTON_ALIASES:
        return BUTTON_ALIASES[name]
    for key, label in BUTTON_LABELS.items():
        if name == key or name == label.casefold():
            return key
    return None


def get_button_icons():
    with db() as con:
        return {
            r["name"]: r["icon_custom_emoji_id"]
            for r in con.execute("SELECT * FROM button_icons")
        }


def strip_emoji(text):
    """Убирает все обычные эмодзи из текста кнопки (остаётся иконка)."""
    out = "".join(
        ch for ch in text
        if unicodedata.category(ch) not in ("So", "Sk", "Me", "Cs")
        and ch not in "\ufe0f\u200d"
    )
    return " ".join(out.split()) or text


def apply_button_icons(markup, icons):
    """Возвращает копию клавиатуры с Premium Emoji на кнопках."""
    if not isinstance(markup, InlineKeyboardMarkup) or not icons:
        return markup
    rows = []
    for row in markup.inline_keyboard:
        new_row = []
        for btn in row:
            key = button_icon_key(btn)
            icon = icons.get(key)
            if icon and not getattr(btn, "icon_custom_emoji_id", None):
                btn = btn.model_copy(update={
                    "icon_custom_emoji_id": icon,
                    "text": strip_emoji(btn.text),
                })
            new_row.append(btn)
        rows.append(new_row)
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def button_icons_session_middleware(make_request, bot_, method):
    """Подставляет Premium Emoji на любые inline-кнопки при отправке.
    Если Telegram отклонил иконки (нет Premium) - шлём без них."""
    markup = getattr(method, "reply_markup", None)
    if isinstance(markup, InlineKeyboardMarkup):
        try:
            icons = get_button_icons()
        except Exception:
            icons = {}
        if icons:
            patched = apply_button_icons(markup, icons)
            try:
                return await make_request(
                    bot_, method.model_copy(update={"reply_markup": patched})
                )
            except TelegramBadRequest as e:
                log.warning("иконки кнопок отклонены: %s", e)
    return await make_request(bot_, method)


bot.session.middleware(button_icons_session_middleware)


# ---- Оплата: USDT (Crypto Pay) и Telegram Stars ----

CRYPTO_PAY_TOKEN = os.getenv("CRYPTO_PAY_TOKEN", "").strip()
CRYPTO_PAY_URL = (
    os.getenv("CRYPTO_PAY_URL") or "https://pay.crypt.bot/api"
).rstrip("/")
try:
    RUB_PER_STAR = float(os.getenv("RUB_PER_STAR", "1.3").replace(",", "."))
except ValueError:
    RUB_PER_STAR = 1.3


def stars_price(price_rub):
    return max(1, int(math.ceil(price_rub / RUB_PER_STAR)))


def pay_choice_menu(product, admin=False):
    builder = InlineKeyboardBuilder()
    if admin:
        builder.button(
            text="🎁 Бесплатно (админ)",
            callback_data=f"admin_free:{product['id']}", style="success"
        )
    builder.button(
        text="💲 Оплата USDT",
        callback_data=f"pay_usdt:{product['id']}", style="primary"
    )
    builder.button(
        text="💵 Оплатить в рублях",
        callback_data=f"pay_rub:{product['id']}", style="primary"
    )
    builder.button(
        text="⭐ Оплата Stars",
        callback_data=f"pay_stars:{product['id']}", style="primary"
    )
    builder.button(
        text="💰 Оплатить с баланса",
        callback_data=f"balance_buy:{product['id']}", style="success"
    )
    builder.button(
        text="⬅️ Назад в магазин", callback_data="shop", style="primary"
    )
    builder.adjust(1)
    return builder.as_markup()


async def show_pay_choice(message, product):
    await message.answer(
        f"🛒 {product['title']}\n\n"
        f"💰 Цена: {product['price']} ₽\n"
        f"⭐ В Stars: {stars_price(product['price'])}\n\n"
        "Выбери способ оплаты:",
        reply_markup=pay_choice_menu(
            product, admin=is_admin(message.chat.id)
        )
    )


def _active_product(product_id):
    with db() as con:
        return con.execute(
            "SELECT * FROM products WHERE id = ? AND active = 1",
            (product_id,)
        ).fetchone()


def apply_user_promo(product, user_id):
    """Возвращает копию товара с действующей скидкой пользователя."""
    if not product:
        return product
    with db() as con:
        promo = con.execute(
            """SELECT p.* FROM users u
               JOIN promo_codes p ON p.code = u.active_promo
               WHERE u.user_id = ? AND p.active = 1""",
            (user_id,)
        ).fetchone()
    if promo and (not promo["max_uses"] or promo["uses"] < promo["max_uses"]):
        discounted = dict(product)
        discounted["price"] = max(
            1, int(product["price"] * (100 - promo["percent"]) / 100)
        )
        return discounted
    return product


async def _product_for_payment(callback):
    try:
        product = _active_product(int(callback.data.split(":")[1]))
    except (ValueError, IndexError):
        return None
    if not product or product["stock"] <= 0:
        await callback.message.answer(
            "К сожалению, товара сейчас нет в наличии.",
            reply_markup=back_menu()
        )
        return None
    return product


async def crypto_api(method, params=None):
    async with aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=20)
    ) as http:
        async with http.get(
            f"{CRYPTO_PAY_URL}/{method}", params=params or {},
            headers={"Crypto-Pay-API-Token": CRYPTO_PAY_TOKEN}
        ) as resp:
            body = await resp.json(content_type=None)
            if resp.status != 200 or not (body or {}).get("ok"):
                log.error("Crypto Pay %s: HTTP %s %s",
                          method, resp.status, body)
                raise RuntimeError(f"Crypto Pay HTTP {resp.status}")
            return body["result"]


async def crypto_status(invoice_id):
    try:
        res = await crypto_api("getInvoices", {"invoice_ids": invoice_id})
        items = res["items"] if isinstance(res, dict) else res
        if not items:
            return None
        st = items[0].get("status")
        return {"paid": "CONFIRMED", "expired": "CANCELED"}.get(st)
    except Exception:
        return None


@dp.callback_query(F.data.startswith("admin_free:"))
async def admin_free_order(callback: CallbackQuery):
    """Бесплатный заказ для админа (проверка выдачи)."""
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔ Доступ запрещён.", show_alert=True)
        return
    await callback.answer()
    product = await _product_for_payment(callback)
    if not product:
        return
    with db() as con:
        took = con.execute(
            "UPDATE products SET stock = stock - 1 "
            "WHERE id = ? AND stock > 0", (product["id"],)
        ).rowcount
        if not took:
            await callback.message.answer("Товар закончился.")
            return
        order_id = con.execute("""
            INSERT INTO orders (user_id, username, product_id, total,
                                status, created_at)
            VALUES (?, ?, ?, 0, 'new', ?)
        """, (
            callback.from_user.id, callback.from_user.username or "",
            product["id"], datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        )).lastrowid
    await callback.message.answer(
        f"🎁 Бесплатный заказ №{order_id}: {product['title']}",
        reply_markup=back_menu()
    )
    if product["zeto_id"] or product["bols_id"] or product["own_items"]:
        await fulfill_order(order_id)


def reserve_order_no(con):
    """Занимает следующий номер заказа, чтобы показать его в счёте."""
    updated = con.execute(
        "UPDATE sqlite_sequence SET seq = seq + 1 WHERE name = 'orders'"
    ).rowcount
    if not updated:
        con.execute(
            "INSERT INTO sqlite_sequence (name, seq) "
            "SELECT 'orders', COALESCE(MAX(id), 0) + 1 FROM orders"
        )
    return con.execute(
        "SELECT seq FROM sqlite_sequence WHERE name = 'orders'"
    ).fetchone()["seq"]


async def send_purchase_invoice(message, user_id, tx_id, product,
                                pay_text, url):
    with db() as con:
        order_no = reserve_order_no(con)
        pid = con.execute(
            "INSERT INTO topups (user_id, tx_id, amount, kind, product_id, "
            "created_at, order_no) VALUES (?, ?, ?, 'purchase', ?, ?, ?)",
            (user_id, tx_id, product["price"], product["id"],
             datetime.utcnow().isoformat(), order_no)
        ).lastrowid

    await message.answer(
        f"✅ Счёт на {product['price']:.2f} ₽ создан для заказа "
        f"#{order_no}. После оплаты нажмите «Проверить оплату».",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=pay_text, url=url)],
            [InlineKeyboardButton(
                text="🔄 Проверить оплату",
                callback_data=f"topup_check:{pid}"
            )],
        ])
    )


@dp.callback_query(F.data.startswith("pay_usdt:"))
async def pay_with_usdt(callback: CallbackQuery):
    await callback.answer()
    product = await _product_for_payment(callback)
    if not product:
        return
    product = apply_user_promo(product, callback.from_user.id)
    if not CRYPTO_PAY_TOKEN:
        await callback.message.answer(
            "Оплата USDT пока не настроена. Попробуй Stars.",
            reply_markup=back_menu()
        )
        return

    user = callback.from_user
    try:
        inv = await crypto_api("createInvoice", {
            "currency_type": "fiat", "fiat": "RUB",
            "accepted_assets": "USDT",
            "amount": str(product["price"]),
            "description": f"Gold Store: {product['title']}"[:1000],
            "payload": f"{user.id}:{product['id']}",
            "expires_in": 3600,
        })
        invoice_id = str(inv["invoice_id"])
        url = inv.get("bot_invoice_url") or inv.get("pay_url")
    except Exception:
        log.exception("Не удалось создать счёт Crypto Pay")
        await callback.message.answer(
            "⚠️ Не удалось создать счёт. Попробуй позже.",
            reply_markup=back_menu()
        )
        return

    await send_purchase_invoice(
        callback.message, user.id, "crypto:" + invoice_id, product,
        "💲 Оплатить USDT", url
    )


@dp.callback_query(F.data.startswith(("pay_rub:", "pay_sbp:")))
async def pay_with_rubles(callback: CallbackQuery):
    await callback.answer()
    product = await _product_for_payment(callback)
    if not product:
        return
    product = apply_user_promo(product, callback.from_user.id)
    if not platega_enabled():
        await callback.message.answer(
            "Оплата в рублях пока не настроена. Попробуй другой способ.",
            reply_markup=back_menu()
        )
        return

    user = callback.from_user
    try:
        # Без payment_method: СБП или карту покупатель выбирает на форме.
        tx = await platega_create(
            user.id, user.username, int(product["price"]),
            description=f"Gold Store: {product['title']}"[:200]
        )
        tx_id = tx["transactionId"]
        url = tx.get("redirect") or tx["url"]
    except Exception:
        log.exception("Не удалось создать платёж в рублях")
        await callback.message.answer(
            "⚠️ Не удалось создать платёж. Попробуй позже.",
            reply_markup=back_menu()
        )
        return

    await send_purchase_invoice(
        callback.message, user.id, tx_id, product,
        "💵 Оплатить в рублях", url
    )


@dp.callback_query(F.data.startswith("pay_stars:"))
async def pay_with_stars(callback: CallbackQuery):
    await callback.answer()
    product = await _product_for_payment(callback)
    if not product:
        return
    product = apply_user_promo(product, callback.from_user.id)
    stars = stars_price(product["price"])
    await bot.send_invoice(
        chat_id=callback.from_user.id,
        title=str(product["title"])[:32] or "Товар",
        description=f"Gold Store: {product['title']}"[:255],
        payload=f"stars:{product['id']}:{product['price']}",
        currency="XTR",
        prices=[LabeledPrice(label="Товар", amount=stars)],
    )


@dp.pre_checkout_query()
async def pre_checkout(query: PreCheckoutQuery):
    if query.invoice_payload.startswith("balance_stars:"):
        try:
            topup_id = int(query.invoice_payload.split(":", 1)[1])
        except (ValueError, IndexError):
            await query.answer(ok=False, error_message="Счёт не найден.")
            return
        with db() as con:
            row = con.execute(
                "SELECT * FROM topups WHERE id=? AND user_id=? AND status='pending'",
                (topup_id, query.from_user.id)
            ).fetchone()
        if not row or query.currency != "XTR" or query.total_amount != stars_price(row["amount"]):
            await query.answer(ok=False, error_message="Счёт недействителен.")
            return
        await query.answer(ok=True)
        return
    try:
        parts = query.invoice_payload.split(":")
        product_id = int(parts[1])
        invoice_rub = int(parts[2]) if len(parts) > 2 else None
        product = _active_product(product_id)
    except (ValueError, IndexError):
        product = None
        invoice_rub = None
    if not product or product["stock"] <= 0:
        await query.answer(ok=False, error_message="Товар закончился.")
        return
    # Для новых счетов проверяем именно сумму со скидкой; старые payload
    # без суммы проверяем по текущей цене товара.
    expected_rub = invoice_rub if invoice_rub is not None else product["price"]
    if query.currency != "XTR" or query.total_amount != stars_price(expected_rub):
        await query.answer(ok=False, error_message="Сумма счёта изменилась. Создай новый счёт.")
        return
    await query.answer(ok=True)


@dp.message(F.successful_payment)
async def stars_paid(message: Message):
    pay = message.successful_payment
    if pay.invoice_payload.startswith("balance_stars:"):
        try:
            topup_id = int(pay.invoice_payload.split(":", 1)[1])
        except (ValueError, IndexError):
            log.error("Stars balance: неверный payload")
            return
        with db() as con:
            changed = con.execute(
                "UPDATE topups SET tx_id=? WHERE id=? AND user_id=? AND status='pending'",
                ("stars:" + pay.telegram_payment_charge_id, topup_id, message.from_user.id)
            ).rowcount
        if not changed:
            log.warning("Stars balance: пополнение не найдено или уже обработано: %s", topup_id)
            return
        credited = await credit_topup(topup_id)
        if credited:
            await notify_credited(credited)
        return

    try:
        parts = pay.invoice_payload.split(":")
        product_id = int(parts[1])
        amount = int(parts[2]) if len(parts) > 2 else 0
    except (ValueError, IndexError):
        log.error("Stars: непонятный payload %s", pay.invoice_payload)
        return
    product = _active_product(product_id)
    # Старые счета без сохранённой цены обрабатываем по текущей цене.
    if amount <= 0 and product:
        amount = product["price"]
    if not product or amount <= 0:
        log.error("Stars: товар или сумма не найдены: %s", pay.invoice_payload)
        return
    with db() as con:
        pid = con.execute(
            "INSERT INTO topups (user_id, tx_id, amount, kind, product_id, "
            "created_at) VALUES (?, ?, ?, 'purchase', ?, ?)",
            (message.from_user.id, "stars:" + pay.telegram_payment_charge_id,
             amount, product_id, datetime.utcnow().isoformat())
        ).lastrowid
    credited = await credit_topup(pid)
    if credited:
        await notify_credited(credited)


@dp.message(Command("button_icon"))
async def button_icon_cmd(message: Message):
    """/button_icon <кнопка> | <Premium Emoji>  (или | - чтобы убрать)"""
    if not is_admin(message.from_user.id):
        return

    full = message.text or ""
    body = full.split(None, 1)[1] if len(full.split(None, 1)) > 1 else ""
    name, _, tail = body.partition("|")
    key = resolve_button_key(name)

    if not key or not tail.strip():
        await message.answer(
            "Формат:\n/button_icon купить | Premium Emoji\n"
            "Убрать иконку: /button_icon купить | -\n"
            "Список кнопок: /button_icons"
        )
        return

    if tail.strip() == "-":
        with db() as con:
            con.execute("DELETE FROM button_icons WHERE name = ?", (key,))
        await message.answer("✅ Иконка кнопки убрана.")
        return

    icon_id = next(
        (e.custom_emoji_id for e in (message.entities or [])
         if e.type == "custom_emoji"), None
    )
    if not icon_id:
        await message.answer("⚠️ Вставь Premium Emoji после «|».")
        return

    with db() as con:
        con.execute(
            "INSERT OR REPLACE INTO button_icons VALUES (?, ?)",
            (key, icon_id)
        )
    await message.answer(
        f"✅ Иконка для «{BUTTON_LABELS[key]}» сохранена."
    )


@dp.message(Command("button_icons"))
async def button_icons_cmd(message: Message):
    if not is_admin(message.from_user.id):
        return
    icons = get_button_icons()
    lines = [
        f"{'✅' if k in icons else '▫️'} {k} — {label}"
        for k, label in BUTTON_LABELS.items()
    ]
    await message.answer(
        "Кнопки, на которые можно поставить Premium Emoji "
        "(✅ — уже стоит):\n\n" + "\n".join(lines) +
        "\n\n/button_icon <ключ или название> | <Premium Emoji>"
    )


@dp.callback_query(F.data.startswith("balance_buy:"))
async def buy_product_from_balance(callback: CallbackQuery):
    await callback.answer()
    try:
        product = _active_product(int(callback.data.split(":", 1)[1]))
    except (ValueError, IndexError):
        return
    if not product:
        await callback.message.answer("Товар не найден или больше не доступен.")
        return
    if product["stock"] <= 0:
        await callback.message.answer("К сожалению, товара сейчас нет в наличии.")
        return

    product = apply_user_promo(product, callback.from_user.id)
    await buy_with_balance(callback, product)


@dp.callback_query(F.data.startswith("buy:"))
async def buy_product(callback: CallbackQuery):
    await callback.answer()
    try:
        product = _active_product(int(callback.data.split(":")[1]))
    except (ValueError, IndexError):
        return
    if not product:
        await callback.message.answer("Товар не найден.")
        return
    if product["stock"] <= 0:
        await callback.message.answer(
            "К сожалению, товара сейчас нет в наличии."
        )
        return
    product = apply_user_promo(product, callback.from_user.id)
    await show_pay_choice(callback.message, product)


# =========================
# ПРОФИЛЬ
# =========================

@dp.callback_query(F.data == "profile")
async def profile(callback: CallbackQuery):
    await callback.answer()

    user_id = callback.from_user.id

    with db() as con:
        orders = con.execute("""
            SELECT COUNT(*) AS count
            FROM orders
            WHERE user_id = ?
        """, (user_id,)).fetchone()["count"]

    balance_rub = get_balance(user_id)
    text = (
        "💼 Твой профиль\n\n"
        f"🆔 ID: {user_id}\n"
        f"📦 Заявок: {orders}\n"
        f"💰 Баланс: {balance_rub} ₽"
    )

    profile_keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text="➕ Пополнить баланс",
                callback_data="balance",
                style="success"
            )
        ],
        [
            InlineKeyboardButton(
                text="🎟 Промокоды",
                callback_data="profile_promos",
                style="success"
            )
        ],
        [
            InlineKeyboardButton(
                text="👥 Реферальная ссылка",
                callback_data="profile_referral",
                style="success"
            )
        ],
        [
            InlineKeyboardButton(
                text="⬅️ Назад в меню",
                callback_data="home",
                style="primary"
            )
        ]
    ])

    await callback.message.answer(
        text,
        reply_markup=profile_keyboard
    )


@dp.callback_query(F.data == "profile_promos")
async def profile_promos(callback: CallbackQuery):
    await callback.answer()
    user_id = callback.from_user.id
    with db() as con:
        row = con.execute(
            "SELECT active_promo FROM users WHERE user_id=?",
            (user_id,)
        ).fetchone()
        code = row["active_promo"] if row else None

        promo_text = "Сейчас промокод не применён."
        if code:
            promo = con.execute(
                "SELECT percent, active, max_uses, uses FROM promo_codes WHERE code=?",
                (code,)
            ).fetchone()
            if promo and promo["active"] and (
                not promo["max_uses"] or promo["uses"] < promo["max_uses"]
            ):
                promo_text = f"Применён промокод: {code} — скидка {promo['percent']}%."
            else:
                promo_text = "Ранее выбранный промокод больше недействителен."

    await callback.message.answer(
        "🎟 **Промокоды**\n\n"
        f"{promo_text}\n\n"
        "Чтобы применить промокод, отправь команду:\n"
        "`/promo КОД`",
        parse_mode="Markdown",
        reply_markup=back_menu()
    )


@dp.callback_query(F.data == "profile_referral")
async def profile_referral(callback: CallbackQuery):
    await callback.answer()
    user_id = callback.from_user.id
    me = await bot.get_me()
    with db() as con:
        invited = con.execute(
            "SELECT COUNT(*) AS n FROM users WHERE referred_by=?",
            (user_id,)
        ).fetchone()["n"]
        earned = con.execute(
            "SELECT COALESCE(SUM(amount), 0) AS n FROM referral_rewards WHERE referrer_id=?",
            (user_id,)
        ).fetchone()["n"]

    link = f"https://t.me/{me.username}?start=ref_{user_id}"
    await callback.message.answer(
        "👥 **Реферальная программа**\n\n"
        f"Твоя ссылка:\n{link}\n\n"
        f"Приглашено: {invited}\n"
        f"Заработано: {earned} ₽\n\n"
        "Когда приглашённый пользователь совершит покупку, "
        "тебе начислится 5% от оплаченной суммы на баланс Gold Store.",
        parse_mode="Markdown",
        reply_markup=back_menu()
    )


# =========================
# ПОПОЛНЕНИЕ БАЛАНСА
# =========================

PLATEGA_MERCHANT_ID = os.getenv("PLATEGA_MERCHANT_ID", "").strip()
PLATEGA_SECRET = os.getenv("PLATEGA_SECRET", "").strip()
PLATEGA_BASE_URL = (
    os.getenv("PLATEGA_BASE_URL") or "https://api.payplatform.cc"
).rstrip("/")
try:
    PLATEGA_COMMISSION = float(
        os.getenv("PLATEGA_COMMISSION_PERCENT", "0").replace(",", ".")
    )
except ValueError:
    PLATEGA_COMMISSION = 0.0
TOPUP_MIN, TOPUP_MAX = 50, 50000
TOPUP_AMOUNTS = (100, 300, 500, 1000)
TOPUP_TTL_HOURS = 2
TOPUP = "topup"
PLATEGA_SBP, PLATEGA_CARD = 2, 11  # коды paymentMethod


def platega_enabled():
    return bool(PLATEGA_MERCHANT_ID and PLATEGA_SECRET)


def _platega_headers():
    return {
        "X-MerchantId": PLATEGA_MERCHANT_ID,
        "X-Secret": PLATEGA_SECRET,
        "Content-Type": "application/json",
    }


async def platega_create(user_id, username, amount, description=None,
                         payment_method=None):
    payload = {
        "paymentDetails": {"amount": amount, "currency": "RUB"},
        "description": description
        or f"Пополнение баланса Gold Store, {amount} ₽",
        "payload": str(user_id),
        "metadata": {
            "userId": str(user_id),
            "userName": f"@{username}" if username else "",
            "user_email": f"{user_id}@telegram.org",
        },
    }
    # /v2 даёт форму с выбором способа; заданный способ принимает только
    # /transaction/process.
    path = "/v2/transaction/process"
    if payment_method:
        payload["paymentMethod"] = payment_method
        path = "/transaction/process"
    async with aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=20)
    ) as http:
        async with http.post(
            f"{PLATEGA_BASE_URL}{path}",
            json=payload, headers=_platega_headers()
        ) as resp:
            body = await resp.json(content_type=None)
            if resp.status != 200:
                log.error("Platega create: HTTP %s %s", resp.status, body)
                raise RuntimeError(f"Platega HTTP {resp.status}")
            return body


async def platega_status(tx_id):
    async with aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=20)
    ) as http:
        async with http.get(
            f"{PLATEGA_BASE_URL}/transaction/{tx_id}",
            headers=_platega_headers()
        ) as resp:
            if resp.status != 200:
                log.warning("Platega status: HTTP %s", resp.status)
                return None
            body = await resp.json(content_type=None)
            return (body or {}).get("status")


def get_balance(user_id):
    with db() as con:
        row = con.execute(
            "SELECT balance FROM users WHERE user_id = ?", (user_id,)
        ).fetchone()
    return row["balance"] if row else 0


def topup_amounts_menu(method):
    builder = InlineKeyboardBuilder()
    for amount in TOPUP_AMOUNTS:
        builder.button(
            text=f"{amount} ₽", callback_data=f"balance_{method}:{amount}",
            style="success"
        )
    builder.button(text="⬅️ Назад к способам оплаты", callback_data="balance")
    builder.adjust(2, 2, 1)
    return builder.as_markup()


@dp.callback_query(F.data == "balance")
async def balance(callback: CallbackQuery):
    await callback.answer()
    clear_state(callback.from_user.id, TOPUP)
    builder = InlineKeyboardBuilder()
    builder.button(text="💲 USDT", callback_data="balance_method:usdt", style="success")
    builder.button(text="⭐ Telegram Stars", callback_data="balance_method:stars", style="success")
    builder.button(text="🏦 СБП", callback_data="balance_sbp", style="success")
    builder.button(text="💳 Банковская карта", callback_data="balance_card", style="success")
    builder.button(text="💵 Рубли через администратора", url="https://t.me/fenaco")
    builder.button(text="⬅️ Назад в меню", callback_data="home", style="primary")
    builder.adjust(1)
    await callback.message.answer(
        f"➕ Пополнение баланса\n\n💰 Текущий баланс: {get_balance(callback.from_user.id)} ₽\n\n"
        "Выбери способ пополнения.\n"
        "USDT и Stars зачисляются автоматически после подтверждения оплаты.\n"
        "Для оплаты рублями напиши администратору @fenaco.",
        reply_markup=builder.as_markup()
    )


SBP_MIN, SBP_MAX = 100, 10000


@dp.callback_query(F.data == "balance_sbp")
async def balance_sbp_menu(callback: CallbackQuery):
    await callback.answer()
    if not platega_enabled():
        await callback.message.answer(
            "⚠️ Оплата через СБП пока не настроена. "
            "Пополнить рублями можно через @fenaco.",
            reply_markup=back_menu()
        )
        return
    await callback.message.answer(
        "🏦 Пополнение через СБП\n\nВыбери сумму пополнения:",
        reply_markup=topup_amounts_menu("sbp")
    )


@dp.callback_query(F.data.startswith("balance_sbp:"))
async def balance_topup_sbp(callback: CallbackQuery):
    await callback.answer()
    try:
        amount = int(callback.data.split(":", 1)[1])
    except (ValueError, IndexError):
        return
    if amount not in TOPUP_AMOUNTS:
        await callback.message.answer("⚠️ Недопустимая сумма.")
        return
    await start_topup(callback.message, callback.from_user, amount,
                      payment_method=2, title="СБП")


@dp.callback_query(F.data == "balance_card")
async def balance_card_menu(callback: CallbackQuery):
    await callback.answer()
    if not platega_enabled():
        await callback.message.answer(
            "⚠️ Оплата картой пока не настроена. "
            "Пополнить рублями можно через @fenaco.",
            reply_markup=back_menu()
        )
        return
    await callback.message.answer(
        "💳 Пополнение картой\n\nВыбери сумму пополнения:",
        reply_markup=topup_amounts_menu("card")
    )


@dp.callback_query(F.data.startswith("balance_card:"))
async def balance_topup_card(callback: CallbackQuery):
    await callback.answer()
    try:
        amount = int(callback.data.split(":", 1)[1])
    except (ValueError, IndexError):
        return
    if amount not in TOPUP_AMOUNTS:
        await callback.message.answer("⚠️ Недопустимая сумма.")
        return
    await start_topup(callback.message, callback.from_user, amount,
                      payment_method=PLATEGA_CARD, title="карту")


@dp.callback_query(F.data == "balance_check")
async def balance_check(callback: CallbackQuery):
    """Проверяет все незавершённые пополнения пользователя."""
    with db() as con:
        rows = con.execute(
            "SELECT id, tx_id FROM topups WHERE user_id = ? "
            "AND status = 'pending' AND kind = 'topup' "
            "ORDER BY id DESC LIMIT 5", (callback.from_user.id,)
        ).fetchall()
    credited_any = False
    for r in rows:
        try:
            status = await pay_status(r["tx_id"])
        except Exception:
            log.exception("balance_check: не удалось проверить %s", r["id"])
            continue
        if status == "CONFIRMED":
            credited = await credit_topup(r["id"])
            if credited:
                credited_any = True
                await notify_credited(credited)
    if credited_any:
        await callback.answer()
    elif rows:
        await callback.answer(
            "Оплата ещё не поступила. Попробуй через минуту.",
            show_alert=True)
    else:
        await callback.answer(
            f"Незавершённых пополнений нет. Баланс: "
            f"{get_balance(callback.from_user.id)} ₽",
            show_alert=True)


@dp.callback_query(F.data.startswith("balance_method:"))
async def balance_choose_method(callback: CallbackQuery):
    await callback.answer()
    method = callback.data.split(":", 1)[1]
    if method not in ("usdt", "stars", "sbp"):
        return
    if method == "usdt" and not CRYPTO_PAY_TOKEN:
        await callback.message.answer("⚠️ Оплата USDT пока не настроена.", reply_markup=back_menu())
        return
    await callback.message.answer(
        "Выбери сумму пополнения:",
        reply_markup=topup_amounts_menu(method)
    )


@dp.callback_query(F.data.startswith("balance_usdt:"))
async def balance_topup_usdt(callback: CallbackQuery):
    await callback.answer()
    try:
        amount = int(callback.data.split(":", 1)[1])
    except (ValueError, IndexError):
        return
    if amount not in TOPUP_AMOUNTS or not CRYPTO_PAY_TOKEN:
        await callback.message.answer("⚠️ Не удалось создать пополнение. Проверь настройки оплаты.")
        return
    try:
        inv = await crypto_api("createInvoice", {
            "currency_type": "fiat", "fiat": "RUB", "accepted_assets": "USDT",
            "amount": str(amount), "description": f"Gold Store: пополнение баланса {amount} RUB",
            "payload": f"balance:{callback.from_user.id}:{amount}", "expires_in": 3600,
        })
        invoice_id = str(inv["invoice_id"])
        url = inv.get("bot_invoice_url") or inv.get("pay_url")
        if not url:
            raise RuntimeError("Crypto Pay не вернул ссылку оплаты")
    except Exception:
        log.exception("Не удалось создать счёт USDT для пополнения баланса")
        await callback.message.answer("⚠️ Не удалось создать счёт. Попробуй позже.")
        return
    with db() as con:
        topup_id = con.execute(
            "INSERT INTO topups (user_id, tx_id, amount, kind, created_at) VALUES (?, ?, ?, 'topup', ?)",
            (callback.from_user.id, "crypto:" + invoice_id, amount, datetime.utcnow().isoformat())
        ).lastrowid
    await callback.message.answer(
        f"💲 Пополнение на {amount} ₽ через USDT\n\nПосле оплаты нажми «Проверить оплату». Баланс будет зачислен автоматически.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="💲 Оплатить USDT", url=url)],
            [InlineKeyboardButton(text="🔄 Проверить оплату", callback_data=f"topup_check:{topup_id}")]
        ])
    )


@dp.callback_query(F.data.startswith("balance_stars:"))
async def balance_topup_stars(callback: CallbackQuery):
    await callback.answer()
    try:
        amount = int(callback.data.split(":", 1)[1])
    except (ValueError, IndexError):
        return
    if amount not in TOPUP_AMOUNTS:
        await callback.message.answer("⚠️ Недопустимая сумма.")
        return
    stars = stars_price(amount)
    with db() as con:
        topup_id = con.execute(
            "INSERT INTO topups (user_id, tx_id, amount, kind, created_at) VALUES (?, ?, ?, 'topup', ?)",
            (callback.from_user.id, "stars_balance_pending", amount, datetime.utcnow().isoformat())
        ).lastrowid
    await bot.send_invoice(
        chat_id=callback.from_user.id, title="Пополнение Gold Store",
        description=f"Пополнение баланса на {amount} ₽",
        payload=f"balance_stars:{topup_id}", currency="XTR",
        prices=[LabeledPrice(label=f"Баланс Gold Store: {amount} ₽", amount=stars)],
    )


async def start_topup(message, user, amount, payment_method=None, title=None):
    if not platega_enabled():
        await message.answer("Платёжная система не подключена.")
        return
    if not TOPUP_MIN <= amount <= TOPUP_MAX:
        await message.answer(
            f"⚠️ Сумма от {TOPUP_MIN} до {TOPUP_MAX} ₽."
        )
        return

    try:
        tx = await platega_create(user.id, user.username, amount,
                                  payment_method=payment_method)
        tx_id = tx["transactionId"]
        url = tx.get("redirect") or tx["url"]
    except Exception:
        log.exception("Не удалось создать платёж Platega")
        await message.answer(
            "⚠️ Не удалось создать платёж. Попробуй позже.",
            reply_markup=back_menu()
        )
        return

    with db() as con:
        topup_id = con.execute(
            "INSERT INTO topups (user_id, tx_id, amount, created_at) "
            "VALUES (?, ?, ?, ?)",
            (user.id, tx_id, amount, datetime.utcnow().isoformat())
        ).lastrowid

    await message.answer(
        f"💳 Пополнение на {amount} ₽" + (f" через {title}" if title else "") + "\n\n"
        "Нажми «Оплатить». Баланс пополнится автоматически "
        "после оплаты (ссылка действует 15 минут).",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(
                text={PLATEGA_SBP: "🏦 Оплатить СБП",
                      PLATEGA_CARD: "💳 Оплатить картой"}.get(
                          payment_method, "💳 Оплатить"),
                url=url
            )],
            [InlineKeyboardButton(
                text="🔄 Проверить оплату",
                callback_data=f"topup_check:{topup_id}"
            )],
        ])
    )


@dp.callback_query(F.data.startswith("topup:"))
async def topup_amount(callback: CallbackQuery):
    await callback.answer()
    try:
        amount = int(callback.data.split(":")[1])
    except (ValueError, IndexError):
        return
    clear_state(callback.from_user.id, TOPUP)
    await start_topup(callback.message, callback.from_user, amount)


@dp.callback_query(F.data == "topup_custom")
async def topup_custom(callback: CallbackQuery):
    await callback.answer()
    set_state(callback.from_user.id, TOPUP, "amount", {})
    await callback.message.answer(
        f"Отправь сумму пополнения числом ({TOPUP_MIN}–{TOPUP_MAX} ₽)."
    )


def with_commission(price):
    """Сумма к оплате в рублях с учётом комиссии Platega."""
    if PLATEGA_COMMISSION <= 0:
        return int(price)
    return int(math.ceil(price / (1 - PLATEGA_COMMISSION / 100)))


async def credit_topup(topup_id):
    """Обрабатывает оплаченный платёж ровно один раз.

    Пополнение: начисляет баланс. Покупка в рублях: создаёт заказ;
    если товар успел закончиться, зачисляет оплаченную сумму на баланс.
    Возвращает dict с полями платежа и order_id, либо None."""
    with db() as con:
        row = con.execute(
            "SELECT * FROM topups WHERE id = ?", (topup_id,)
        ).fetchone()
        if not row:
            return None
        changed = con.execute(
            "UPDATE topups SET status = 'paid' "
            "WHERE id = ? AND status = 'pending'", (topup_id,)
        ).rowcount
        if not changed:
            return None

        result = dict(row)
        result["order_id"] = None

        if row["kind"] == "purchase":
            product = con.execute(
                "SELECT * FROM products WHERE id = ?", (row["product_id"],)
            ).fetchone()
            took = con.execute(
                "UPDATE products SET stock = stock - 1 "
                "WHERE id = ? AND stock > 0", (row["product_id"],)
            ).rowcount
            if took and product:
                uname = con.execute(
                    "SELECT username FROM users WHERE user_id = ?",
                    (row["user_id"],)
                ).fetchone()
                result["order_id"] = con.execute("""
                    INSERT INTO orders (id, user_id, username, product_id,
                                        total, status, created_at)
                    VALUES (?, ?, ?, ?, ?, 'new', ?)
                """, (
                    row["order_no"], row["user_id"], (uname["username"] if uname else "") or "",
                    row["product_id"], row["amount"],
                    datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                )).lastrowid
                reward_referrer(con, result["order_id"], row["user_id"], row["amount"])
                pc = con.execute("SELECT active_promo FROM users WHERE user_id=?", (row["user_id"],)).fetchone()["active_promo"]
                if pc:
                    con.execute("UPDATE promo_codes SET uses=uses+1 WHERE code=?", (pc,))
                    con.execute("UPDATE users SET active_promo=NULL WHERE user_id=?", (row["user_id"],))
                result["title"] = product["title"]
                result["price"] = row["amount"]
                return result

        con.execute(
            "UPDATE users SET balance = balance + ? WHERE user_id = ?",
            (row["amount"], row["user_id"])
        )
    return result


async def notify_credited(row):
    try:
        if row["kind"] == "purchase" and row["order_id"]:
            await bot.send_message(
                row["user_id"],
                f"✅ Заказ №{row['order_id']} оплачен!\n\n"
                f"📦 Товар: {row['title']}\n"
                f"💰 Оплачено: {row['amount']} ₽\n\n"
                "Администратор скоро выдаст товар.",
                reply_markup=back_menu()
            )
            await invite_review(
                row["user_id"], row["order_id"], row["title"]
            )
            await notify_admin_paid_order(
                row["order_id"], row["title"], row["price"],
                row["user_id"],
                "USDT" if str(row["tx_id"]).startswith("crypto:")
                else "Stars" if str(row["tx_id"]).startswith("stars:")
                else "в рублях через Platega"
            )
            task = asyncio.create_task(fulfill_order(row["order_id"]))
            _background_tasks.add(task)
            task.add_done_callback(_background_tasks.discard)
            return
        extra = ""
        if row["kind"] == "purchase":
            extra = ("Товар закончился, пока шла оплата, "
                     "поэтому сумма зачислена на баланс.\n")
        await bot.send_message(
            row["user_id"],
            f"✅ Баланс пополнен на {row['amount']} ₽.\n{extra}"
            f"💰 Сейчас на балансе: {get_balance(row['user_id'])} ₽",
            reply_markup=back_menu()
        )
    except Exception:
        log.exception("Не удалось уведомить о платеже")


async def notify_admin_paid_order(order_id, title, price, user_id, via):
    if not ADMIN_ID:
        return
    with db() as con:
        u = con.execute(
            "SELECT username FROM users WHERE user_id = ?", (user_id,)
        ).fetchone()
    username = (u["username"] if u else None) or "не указан"
    try:
        await bot.send_message(
            ADMIN_ID,
            f"🛒 Оплаченный заказ №{order_id} ({via})\n\n"
            f"Товар: {title}\n"
            f"Сумма: {price} ₽\n"
            f"ID: {user_id}\n"
            f"Username: @{username}",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(
                    text=f"✅ Подтвердить №{order_id}",
                    callback_data=f"confirm_order:{order_id}",
                    style="success"
                )
            ]])
        )
    except Exception:
        log.exception("Не удалось отправить уведомление админу")


@dp.callback_query(F.data.startswith("topup_check:"))
async def topup_check(callback: CallbackQuery):
    try:
        topup_id = int(callback.data.split(":")[1])
    except (ValueError, IndexError):
        await callback.answer()
        return

    with db() as con:
        row = con.execute(
            "SELECT * FROM topups WHERE id = ? AND user_id = ?",
            (topup_id, callback.from_user.id)
        ).fetchone()

    if not row:
        await callback.answer("Платёж не найден.", show_alert=True)
        return
    if row["status"] == "paid":
        await callback.answer("Уже зачислено.", show_alert=True)
        return

    status = await pay_status(row["tx_id"])
    if status == "CONFIRMED":
        credited = await credit_topup(topup_id)
        await callback.answer()
        if credited:
            await notify_credited(credited)
    elif status in ("CANCELED", "CHARGEBACKED"):
        with db() as con:
            con.execute(
                "UPDATE topups SET status = 'canceled' "
                "WHERE id = ? AND status = 'pending'", (topup_id,)
            )
        await callback.answer("Платёж отменён.", show_alert=True)
    else:
        await callback.answer("Оплата ещё не поступила.", show_alert=True)


async def pay_status(tx_id):
    if str(tx_id).startswith("crypto:"):
        return await crypto_status(tx_id.split(":", 1)[1])
    if str(tx_id).startswith("stars:") or str(tx_id) == "stars_balance_pending":
        return None
    return await platega_status(tx_id)


async def topup_poller():
    """Раз в 15 секунд проверяет неоплаченные пополнения в Platega."""
    while True:
        await asyncio.sleep(15)
        if not (platega_enabled() or CRYPTO_PAY_TOKEN):
            continue
        try:
            since = (datetime.utcnow()
                     - timedelta(hours=TOPUP_TTL_HOURS)).isoformat()
            with db() as con:
                con.execute(
                    "UPDATE topups SET status = 'expired' "
                    "WHERE status = 'pending' AND created_at < ?", (since,)
                )
                pending = con.execute(
                    "SELECT id, tx_id FROM topups WHERE status = 'pending'"
                ).fetchall()
            for row in pending:
                status = await pay_status(row["tx_id"])
                if status == "CONFIRMED":
                    credited = await credit_topup(row["id"])
                    if credited:
                        await notify_credited(credited)
                elif status in ("CANCELED", "CHARGEBACKED"):
                    with db() as con:
                        con.execute(
                            "UPDATE topups SET status = 'canceled' "
                            "WHERE id = ? AND status = 'pending'",
                            (row["id"],)
                        )
        except Exception:
            log.exception("Ошибка проверки пополнений")


# =========================
# СВОИ ГОТОВЫЕ ДАННЫЕ (автовыдача со склада бота)
# =========================

def own_stock_count(product_id):
    with db() as con:
        return con.execute(
            "SELECT COUNT(*) FROM product_items "
            "WHERE product_id = ? AND sold_order_id IS NULL", (product_id,)
        ).fetchone()[0]


def _sync_own_stock(con, product_id):
    n = con.execute(
        "SELECT COUNT(*) FROM product_items "
        "WHERE product_id = ? AND sold_order_id IS NULL", (product_id,)
    ).fetchone()[0]
    con.execute(
        "UPDATE products SET stock = ? + CASE WHEN zeto_id IS NOT NULL "
        "THEN zeto_stock ELSE 0 END + CASE WHEN bols_id IS NOT NULL "
        "THEN bols_stock ELSE 0 END WHERE id = ?", (n, product_id)
    )
    return n


async def fulfill_order(order_id):
    """Автовыдача: собственный склад, затем привязанный API-поставщик."""
    with db() as con:
        row = con.execute(
            "SELECT p.zeto_id, p.bols_id, p.own_items, p.id AS product_id "
            "FROM orders o JOIN products p ON p.id = o.product_id "
            "WHERE o.id = ?", (order_id,)
        ).fetchone()
    if not row:
        return
    own_left = own_stock_count(row["product_id"]) if row["own_items"] else 0
    if own_left > 0:
        await own_fulfill(order_id)
    elif row["zeto_id"]:
        await zeto_fulfill(order_id)
    elif row["bols_id"]:
        await bols_fulfill(order_id)
    elif row["own_items"]:
        await own_fulfill(order_id)


async def own_fulfill(order_id):
    with db() as con:
        o = con.execute(
            "SELECT o.user_id, o.product_id, p.title FROM orders o "
            "JOIN products p ON p.id = o.product_id WHERE o.id = ?",
            (order_id,)
        ).fetchone()
        item = None
        if o:
            already = con.execute(
                "SELECT 1 FROM product_items WHERE sold_order_id = ?",
                (order_id,)
            ).fetchone()
            if already:
                return
            item = con.execute(
                "SELECT id, data FROM product_items "
                "WHERE product_id = ? AND sold_order_id IS NULL "
                "ORDER BY id LIMIT 1", (o["product_id"],)
            ).fetchone()
            if item:
                con.execute(
                    "UPDATE product_items SET sold_order_id = ? "
                    "WHERE id = ? AND sold_order_id IS NULL",
                    (order_id, item["id"])
                )
                _sync_own_stock(con, o["product_id"])
    if not o:
        return
    if not item:
        try:
            await bot.send_message(
                o["user_id"],
                f"⏳ Заказ №{order_id}: выдача задерживается. "
                "Администратор выдаст товар вручную."
            )
            if ADMIN_ID:
                await bot.send_message(
                    ADMIN_ID,
                    f"⚠️ Заказ №{order_id} ({o['title']}): закончились "
                    "готовые данные, выдай вручную."
                )
        except Exception:
            log.exception("own_fulfill: уведомление не отправлено")
        return
    try:
        await send_delivery(o["user_id"], order_id, [item["data"]])
    except Exception:
        log.exception("own_fulfill: не удалось отправить выдачу")
        with db() as con:
            con.execute(
                "UPDATE product_items SET sold_order_id = NULL "
                "WHERE id = ?", (item["id"],)
            )
            _sync_own_stock(con, o["product_id"])
        return
    with db() as con:
        changed = con.execute(
            "UPDATE orders SET status = 'confirmed' "
            "WHERE id = ? AND status = 'new'", (order_id,)
        ).rowcount
        if changed:
            con.execute(
                "UPDATE products SET sold = sold + 1 WHERE id = ?",
                (o["product_id"],)
            )
    if ADMIN_ID:
        try:
            await bot.send_message(
                ADMIN_ID,
                f"✅ Заказ №{order_id} ({o['title']}) выдан автоматически "
                f"из готовых данных. Осталось: "
                f"{own_stock_count(o['product_id'])}."
            )
        except Exception:
            pass


def _items_card(product):
    note = (product["delivery_note"] or "").strip()
    return (
        f"🗂 {product['title']}\n"
        f"Готовых данных в наличии: {own_stock_count(product['id'])}\n"
        f"Текст под выдачей: {note if note else '— не задан —'}"
    )


def _items_card_menu(pid):
    builder = InlineKeyboardBuilder()
    builder.button(text="➕ Добавить данные",
                   callback_data=f"admin_itadd:{pid}", style="success")
    builder.button(text="📝 Текст выдачи",
                   callback_data=f"admin_itnote:{pid}", style="primary")
    builder.button(text="⬅️ К списку", callback_data="admin_items",
                   style="primary")
    builder.adjust(1)
    return builder.as_markup()


@dp.callback_query(F.data == "admin_items")
async def admin_items(callback: CallbackQuery):
    if not _admin_only(callback):
        await callback.answer("⛔ Доступ запрещён.", show_alert=True)
        return
    await callback.answer()
    with db() as con:
        products = con.execute(
            "SELECT id, title, stock, own_items FROM products "
            "WHERE active = 1 ORDER BY id DESC LIMIT 60"
        ).fetchall()
    if not products:
        await callback.message.answer("Товаров пока нет. Сначала добавь товар.")
        return
    builder = InlineKeyboardBuilder()
    for pr in products:
        mark = "🗂 " if pr["own_items"] else ""
        builder.button(
            text=_short(f"{mark}{pr['title']} · {pr['stock']} шт."),
            callback_data=f"admin_it:{pr['id']}", style="primary"
        )
    builder.button(text="⬅️ Админ-панель", callback_data="admin_back",
                   style="primary")
    builder.adjust(1)
    await callback.message.answer(
        "🗂 Выбери товар, в который добавить готовые данные "
        "(аккаунты, ключи). Бот сам выдаст их покупателю после оплаты.",
        reply_markup=builder.as_markup()
    )


@dp.callback_query(F.data.startswith("admin_it:"))
async def admin_item_card(callback: CallbackQuery):
    if not _admin_only(callback):
        await callback.answer("⛔ Доступ запрещён.", show_alert=True)
        return
    await callback.answer()
    try:
        product = _get_active_product(int(callback.data.split(":")[1]))
    except (ValueError, IndexError):
        return
    if not product:
        await callback.message.answer("Товар не найден.")
        return
    await callback.message.answer(
        _items_card(product), reply_markup=_items_card_menu(product["id"])
    )


@dp.callback_query(F.data.startswith("admin_itadd:"))
async def admin_item_add_start(callback: CallbackQuery):
    if not _admin_only(callback):
        await callback.answer("⛔ Доступ запрещён.", show_alert=True)
        return
    await callback.answer()
    try:
        product = _get_active_product(int(callback.data.split(":")[1]))
    except (ValueError, IndexError):
        return
    if not product:
        await callback.message.answer("Товар не найден.")
        return
    uid = callback.from_user.id
    clear_state(uid)
    set_state(uid, ITEMS, "add", {"id": product["id"]})
    await callback.message.answer(
        f"➕ {product['title']}\n\n"
        "Отправь данные: одна строка = одна выдача (например, "
        "login|password|почта). Можно сразу много строк.\n\n"
        "Для отмены /cancel"
    )


@dp.callback_query(F.data.startswith("admin_itnote:"))
async def admin_item_note_start(callback: CallbackQuery):
    if not _admin_only(callback):
        await callback.answer("⛔ Доступ запрещён.", show_alert=True)
        return
    await callback.answer()
    try:
        product = _get_active_product(int(callback.data.split(":")[1]))
    except (ValueError, IndexError):
        return
    if not product:
        await callback.message.answer("Товар не найден.")
        return
    uid = callback.from_user.id
    clear_state(uid)
    set_state(uid, ITEMS, "note", {"id": product["id"]})
    await callback.message.answer(
        f"📝 {product['title']}\n\n"
        "Отправь текст, который покупатель увидит под данными "
        "(инструкция, гарантия, ссылка на поддержку). "
        "«-» — убрать текст.\n\nДля отмены /cancel"
    )


async def process_items_text(message: Message):
    user_id = message.from_user.id
    state = get_state(user_id, ITEMS)
    if not state:
        return False
    pid = (state.get("data") or {}).get("id")
    if state.get("broken") or not pid:
        clear_state(user_id, ITEMS)
        await message.answer("⚠️ Не удалось продолжить. Начни из /admin.")
        return True
    product = _get_active_product(pid)
    if not product:
        clear_state(user_id, ITEMS)
        await message.answer("Товар не найден.")
        return True

    text = (message.text or "").strip()
    if state["step"] == "note":
        if len(text) > 1000:
            await message.answer("⚠️ Максимум 1000 символов.")
            return True
        with db() as con:
            con.execute(
                "UPDATE products SET delivery_note = ? WHERE id = ?",
                (None if text == "-" else text, pid)
            )
        clear_state(user_id, ITEMS)
        await message.answer(
            "✅ Текст выдачи сохранён.",
            reply_markup=_items_card_menu(pid)
        )
        return True

    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        await message.answer("⚠️ Отправь хотя бы одну строку с данными.")
        return True
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with db() as con:
        con.executemany(
            "INSERT INTO product_items (product_id, data, created_at) "
            "VALUES (?, ?, ?)", [(pid, ln, now) for ln in lines]
        )
        con.execute("UPDATE products SET own_items = 1 WHERE id = ?", (pid,))
        total = _sync_own_stock(con, pid)
    clear_state(user_id, ITEMS)
    await message.answer(
        f"✅ Добавлено: {len(lines)}. Теперь в наличии: {total}.\n"
        "Покупатели получат эти данные автоматически после оплаты.",
        reply_markup=_items_card_menu(pid)
    )
    return True


# =========================
# ПЕРЕПРОДАЖА: ZETOCNIK API
# =========================

ZETO_API_KEY = os.getenv("ZETOCNIK_API_KEY", "").strip()
ZETO_BASE_URL = (
    os.getenv("ZETOCNIK_BASE_URL")
    or "https://bot-production-7e1c.up.railway.app"
).rstrip("/")
ZETO_SYNC_SECONDS = 60
ZETO_MARKUP_RUB = 50  # наценка на товары, привязанные к Zetocnik
ZETO_LOW_BALANCE_THRESHOLD = 50  # предупреждение при остатке ниже 50 ₽
ZETO_BALANCE_CHECK_SECONDS = 300
_zeto_low_balance_notified = False
_zeto_busy = set()


def zeto_enabled():
    return bool(ZETO_API_KEY)


async def zeto_request(method, path, json_body=None, params=None):
    async with aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=25)
    ) as http:
        async with http.request(
            method, f"{ZETO_BASE_URL}/api/v2{path}",
            json=json_body, params=params,
            headers={"x-api-key": ZETO_API_KEY}
        ) as resp:
            body = await resp.json(content_type=None)
            if resp.status >= 400:
                log.error("Zetocnik %s %s: HTTP %s %s",
                          method, path, resp.status, body)
                raise RuntimeError(
                    f"Zetocnik HTTP {resp.status}: "
                    f"{str(body)[:300]}"
                )
            return body


async def zeto_all_products():
    items, offset = [], 0
    while True:
        body = await zeto_request(
            "GET", "/products", params={"limit": 100, "offset": offset}
        )
        batch = body.get("data") or []
        items.extend(batch)
        offset += len(batch)
        total = (body.get("meta") or {}).get("count", len(items))
        if not batch or offset >= total:
            return items


def zeto_retail_price(item):
    """Розничная цена в рублях: цена Zetocnik + фиксированная наценка."""
    if not item:
        return None
    currency = str(item.get("currency") or "").strip().lower()
    if currency not in ("rub", "руб", "₽", "rur", "ruble", "рубль", "рублей"):
        return None
    raw_price = item.get("price")
    if raw_price is None:
        return None
    try:
        return max(0, int(round(float(str(raw_price).replace(",", "."))))) + ZETO_MARKUP_RUB
    except (TypeError, ValueError):
        return None


def _zeto_texts(node, out):
    if isinstance(node, str):
        out.append(node)
    elif isinstance(node, dict):
        for v in node.values():
            _zeto_texts(v, out)
    elif isinstance(node, list):
        for v in node:
            _zeto_texts(v, out)
    return out


def zeto_is_restock_event(item):
    """True только если в тексте товара Zetocnik есть пометка «пополнение».

    Если там «в наличии» (и нет слова «пополнение») — это не событие.
    """
    if not isinstance(item, dict):
        return False
    text = " ".join(_zeto_texts(item, [])).casefold()
    if "пополнен" in text or "restock" in text:
        return True
    return False


async def zeto_sync_stock(notify=True):
    """Синхронизирует остатки. Рассылка — только при приросте и пометке «пополнение» в тексте."""
    with db() as con:
        linked = con.execute(
            "SELECT id, zeto_id, stock, zeto_stock, zeto_seen, own_items, price "
            "FROM products WHERE zeto_id IS NOT NULL"
        ).fetchall()
    if not linked:
        return 0
    remote = {p["id"]: p for p in await zeto_all_products()}
    changed = 0
    restocked = []
    with db() as con:
        for row in linked:
            p = remote.get(row["zeto_id"])
            if p is None:
                stock = 0
            elif int(p.get("min_purchase_quantity") or 1) > 1:
                stock = 0
            else:
                stock = max(0, int(p.get("stock") or 0))
            own = (
                con.execute(
                    "SELECT COUNT(*) FROM product_items WHERE product_id = ? "
                    "AND sold_order_id IS NULL", (row["id"],)
                ).fetchone()[0] if row["own_items"] else 0
            )
            total = stock + own
            retail_price = zeto_retail_price(p)
            if (total != row["stock"] or stock != row["zeto_stock"]
                    or not row["zeto_seen"]
                    or (retail_price is not None and retail_price != row["price"])):
                if retail_price is not None:
                    con.execute(
                        "UPDATE products SET stock = ?, zeto_stock = ?, "
                        "zeto_seen = 1, price = ? WHERE id = ?",
                        (total, stock, retail_price, row["id"])
                    )
                else:
                    con.execute(
                        "UPDATE products SET stock = ?, zeto_stock = ?, "
                        "zeto_seen = 1 WHERE id = ?", (total, stock, row["id"])
                    )
                changed += 1
            # Рассылаем только при приросте и тексте «пополнение» у товара.
            # Первый запуск синхронизации не считается пополнением.
            # Текстовый статус «В наличии» сам по себе рассылку не запускает.
            stock_increase = stock - row["zeto_stock"]
            if (notify and row["zeto_seen"] and stock_increase >= 1
                    and zeto_is_restock_event(p)):
                restocked.append((row["id"], stock_increase))
    for pid, qty in restocked:
        product = _get_active_product(pid)
        if product and ADMIN_ID:
            task = asyncio.create_task(
                broadcast_restock(ADMIN_ID, product, qty)
            )
            _background_tasks.add(task)
            task.add_done_callback(_background_tasks.discard)
    return changed


async def zeto_sync_loop():
    while True:
        await asyncio.sleep(ZETO_SYNC_SECONDS)
        if not zeto_enabled():
            continue
        try:
            await zeto_sync_stock()
        except Exception:
            log.exception("Ошибка синхронизации остатков Zetocnik")


_DELIVERY_KEYS = ("delivery", "delivered", "delivered_item", "items", "item",
                  "product", "result", "output", "data", "accounts", "codes",
                  "keys", "content", "text", "value", "message")
_SKIP_KEYS = ("id", "order_id", "purchase_id", "item_id", "status", "created_at",
              "product_id", "quantity", "price", "total", "currency")


def delivery_to_text(node):
    if node is None:
        return ""
    if isinstance(node, str):
        return node.strip()
    if isinstance(node, (int, float)):
        return str(node)
    if isinstance(node, list):
        parts = [delivery_to_text(x) for x in node]
        return "\n\n".join(p for p in parts if p)
    if isinstance(node, dict):
        parts = []
        for k in _DELIVERY_KEYS:
            if k in node:
                t = delivery_to_text(node[k])
                if t:
                    parts.append(t)
        if parts:
            return "\n\n".join(parts)
        rest = {k: v for k, v in node.items() if k not in _SKIP_KEYS}
        return json.dumps(rest, ensure_ascii=False, indent=1) if rest else ""
    return str(node)


def delivery_items(data):
    """Список выданных позиций (каждая — отдельная строка с данными)."""
    if isinstance(data, dict) and isinstance(data.get("items"), list):
        out = []
        for it in data["items"]:
            t = delivery_to_text(
                it.get("data") if isinstance(it, dict) and "data" in it
                else it
            )
            if t:
                out.append(t)
        return out
    t = delivery_to_text(data)
    return [t] if t else []


def to_msk(created_at):
    """Время заказа (локальное время сервера) -> «ГГГГ-ММ-ДД ЧЧ:ММ:СС» МСК."""
    try:
        dt = datetime.strptime(created_at, "%Y-%m-%d %H:%M:%S")
        msk = dt.astimezone().astimezone(timezone(timedelta(hours=3)))
        return msk.strftime("%Y-%m-%d %H:%M:%S")
    except (ValueError, TypeError):
        return str(created_at)


async def send_delivery(user_id, order_id, items):
    """Сообщение «Данные покупки» покупателю."""
    with db() as con:
        o = con.execute(
            "SELECT o.total, o.created_at, p.title, p.delivery_note "
            "FROM orders o "
            "JOIN products p ON p.id = o.product_id WHERE o.id = ?",
            (order_id,)
        ).fetchone()
    title = html.escape(str(o["title"]))
    head = (
        "🔐 <b>Данные покупки</b>\n\n"
        f"Заказ: #{order_id}\n"
        f"Товар: <b>{title}</b> x{len(items)}\n"
        f"{o['total']} ₽ · {to_msk(o['created_at'])} МСК\n\n"
    )
    parts, cur = [], head
    for i, item in enumerate(items, 1):
        line = f"{i}. <code>{html.escape(item)}</code>\n"
        if len(cur) + len(line) > 3800 and cur != head:
            parts.append(cur)
            cur = ""
        cur += line
    note = (o["delivery_note"] or "").strip()
    if note:
        cur += "\n" + html.escape(note)
    parts.append(cur)
    for part in parts:
        await bot.send_message(user_id, part, parse_mode="HTML")


async def zeto_fulfill(order_id):
    """Покупает товар у Zetocnik с их баланса и отправляет выдачу
    покупателю. Ровно один раз на заказ."""
    if order_id in _zeto_busy:
        return
    _zeto_busy.add(order_id)
    try:
        with db() as con:
            row = con.execute(
                "SELECT o.user_id, o.status, o.zeto_order_id, p.title, "
                "p.zeto_id, p.id AS pid FROM orders o "
                "JOIN products p ON p.id = o.product_id WHERE o.id = ?",
                (order_id,)
            ).fetchone()
            if not row or not row["zeto_id"] or not zeto_enabled():
                return
            claimed = con.execute(
                "UPDATE orders SET zeto_order_id = 'pending' "
                "WHERE id = ? AND zeto_order_id IS NULL", (order_id,)
            ).rowcount
        if not claimed:
            return

        try:
            # Сохраняем цену закупки на момент заказа для последующего расчёта прибыли.
            supplier_cost = None
            supplier_currency = None
            try:
                supplier_products = await zeto_all_products()
                supplier_product = next(
                    (item for item in supplier_products
                     if str(item.get("id")) == str(row["zeto_id"])),
                    None
                )
                if supplier_product is not None:
                    raw_cost = supplier_product.get("price")
                    if raw_cost is not None:
                        supplier_cost = float(str(raw_cost).replace(",", "."))
                        supplier_currency = str(supplier_product.get("currency") or "")
            except Exception:
                log.exception("Не удалось получить закупочную цену Zetocnik для заказа %s", order_id)

            body = await zeto_request("POST", "/orders", json_body={
                "items": [{"product_id": row["zeto_id"], "quantity": 1}],
                "payment_method": "wallet",
            })
            data = body.get("data") or {}
            zorders = data.get("orders") or []
            zid = (
                (zorders[0].get("order_id") or zorders[0].get("id"))
                if zorders else None
            ) or data.get("id") or data.get("order_id")
            if zid is None:
                raise RuntimeError(f"нет id заказа в ответе: {str(body)[:300]}")
            with db() as con:
                con.execute(
                    "UPDATE orders SET zeto_order_id = ? WHERE id = ?",
                    (str(zid), order_id)
                )

            items = delivery_items(data.get("delivery"))
            for _ in range(6):
                if items:
                    break
                d = await zeto_request("GET", f"/orders/{zid}/delivery")
                items = delivery_items(d.get("data"))
                if not items:
                    await asyncio.sleep(3)
            if not items:
                raise RuntimeError("выдача пустая")
        except Exception as error:
            log.exception("Zetocnik: заказ %s не выполнен", order_id)
            with db() as con:
                con.execute(
                    "UPDATE orders SET zeto_order_id = NULL WHERE id = ? "
                    "AND zeto_order_id = 'pending'", (order_id,)
                )
            try:
                await bot.send_message(
                    row["user_id"],
                    f"⏳ Заказ №{order_id}: выдача задерживается. "
                    "Администратор выдаст товар вручную."
                )
            except Exception:
                pass
            if ADMIN_ID:
                try:
                    await bot.send_message(
                        ADMIN_ID,
                        f"⚠️ Автовыдача заказа №{order_id} "
                        f"({row['title']}) не удалась: {error}\n"
                        "Выдай вручную (проверь баланс Zetocnik)."
                    )
                except Exception:
                    pass
            return

        await send_delivery(row["user_id"], order_id, items)
        with db() as con:
            changed = con.execute(
                "UPDATE orders SET status = 'confirmed' "
                "WHERE id = ? AND status = 'new'", (order_id,)
            ).rowcount
            if changed:
                con.execute(
                    "UPDATE products SET sold = sold + 1 WHERE id = ?",
                    (row["pid"],)
                )
                if supplier_cost is not None:
                    con.execute(
                        "UPDATE orders SET zeto_cost = ?, zeto_currency = ? WHERE id = ?",
                        (supplier_cost, supplier_currency, order_id)
                    )
        if ADMIN_ID:
            try:
                await bot.send_message(
                    ADMIN_ID,
                    f"✅ Заказ №{order_id} выдан автоматически "
                    f"(Zetocnik №{zid})."
                )
            except Exception:
                pass
    finally:
        _zeto_busy.discard(order_id)


async def zeto_get_balance():
    body = await zeto_request("GET", "/wallet/balance")
    data = body.get("data") or {}
    return data.get("balance"), data.get("currency") or ""


@dp.callback_query(F.data == "admin_zeto_balance")
async def admin_zeto_balance(callback: CallbackQuery):
    if not _admin_only(callback):
        await callback.answer("⛔ Доступ запрещён.", show_alert=True)
        return
    await callback.answer()
    if not zeto_enabled():
        await callback.message.answer("Не задан ZETOCNIK_API_KEY в Railway.")
        return
    try:
        balance, currency = await zeto_get_balance()
        await callback.message.answer(
            f"💳 Баланс Zetocnik: {balance} {currency}\n"
            f"⚠️ Порог предупреждения: {ZETO_LOW_BALANCE_THRESHOLD} ₽"
        )
    except Exception as error:
        log.exception("Не удалось получить баланс Zetocnik из админ-панели")
        await callback.message.answer(f"⚠️ Не удалось получить баланс: {error}")


async def zeto_balance_monitor():
    global _zeto_low_balance_notified
    while True:
        if zeto_enabled() and ADMIN_ID:
            try:
                balance, currency = await zeto_get_balance()
                try:
                    numeric_balance = float(str(balance).replace(",", "."))
                except (TypeError, ValueError):
                    numeric_balance = None
                # Порог сравниваем только для баланса в рублях.
                is_rub = str(currency).strip().lower() in ("rub", "руб", "₽", "rur")
                if numeric_balance is not None and is_rub:
                    if numeric_balance < ZETO_LOW_BALANCE_THRESHOLD:
                        if not _zeto_low_balance_notified:
                            await bot.send_message(
                                ADMIN_ID,
                                "🚨 Низкий баланс Zetocnik!\n\n"
                                f"Остаток: {balance} {currency}\n"
                                f"Порог: {ZETO_LOW_BALANCE_THRESHOLD} ₽\n"
                                "Пополните баланс, чтобы автовыдача не остановилась."
                            )
                            _zeto_low_balance_notified = True
                    else:
                        _zeto_low_balance_notified = False
            except Exception:
                log.exception("Ошибка проверки баланса Zetocnik")
        await asyncio.sleep(ZETO_BALANCE_CHECK_SECONDS)


@dp.callback_query(F.data == "admin_broadcast")
async def admin_broadcast_start(callback: CallbackQuery):
    if not _admin_only(callback):
        await callback.answer("⛔ Доступ запрещён.", show_alert=True)
        return
    await callback.answer()
    set_state(callback.from_user.id, "broadcast", "text", {})
    await callback.message.answer(
        "📣 Отправь одним сообщением текст рассылки.\n\n"
        "Сообщение получат все пользователи бота, включая тебя, "
        f"и оно появится в канале {CHANNEL_ID}. "
        "Поддерживается обычное форматирование Telegram.\n"
        "Для отмены отправь /cancel."
    )


def _zeto_link_products_keyboard(products, our_id, offset=0, page_size=8):
    builder = InlineKeyboardBuilder()
    page = products[offset:offset + page_size]
    for item in page:
        zid = item.get("id")
        title = str(item.get("title") or f"Товар {zid}")
        price = item.get("price", "?")
        currency = item.get("currency", "")
        stock = item.get("stock", 0)
        builder.button(
            text=_short(f"{title} · {price} {currency} · {stock} шт.", 60),
            callback_data=f"admin_zlchoose:{our_id}:{zid}",
            style="success" if stock else "primary"
        )
    nav = []
    if offset > 0:
        nav.append(InlineKeyboardButton(
            text="⬅️ Назад",
            callback_data=f"admin_zlpage:{our_id}:{max(0, offset-page_size)}",
            style="primary"
        ))
    if offset + page_size < len(products):
        nav.append(InlineKeyboardButton(
            text="Вперёд ➡️",
            callback_data=f"admin_zlpage:{our_id}:{offset+page_size}",
            style="primary"
        ))
    if nav:
        builder.row(*nav)
    builder.button(
        text="⬅️ К выбору нашего товара",
        callback_data="admin_zeto_link",
        style="primary"
    )
    builder.adjust(1)
    return builder.as_markup()


async def _show_zeto_link_products(target, our_id, offset=0):
    if not zeto_enabled():
        await target.answer("⚠️ Не задан ZETOCNIK_API_KEY.")
        return
    try:
        products = await zeto_all_products()
    except Exception as error:
        await target.answer(f"⚠️ Не удалось загрузить товары Zetocnik: {error}")
        return
    if not products:
        await target.answer("В Zetocnik пока нет товаров.")
        return
    offset = max(0, min(offset, max(0, len(products)-1)))
    await target.answer(
        f"🔗 Выбери товар Zetocnik для нашего товара #{our_id}.\n"
        f"Показано {offset+1}–{min(offset+8, len(products))} из {len(products)}:",
        reply_markup=_zeto_link_products_keyboard(products, our_id, offset)
    )


@dp.callback_query(F.data == "admin_zeto_link")
async def admin_zeto_link_start(callback: CallbackQuery):
    if not _admin_only(callback):
        await callback.answer("⛔ Доступ запрещён.", show_alert=True)
        return
    await callback.answer()
    with db() as con:
        products = con.execute(
            "SELECT id, title, zeto_id FROM products "
            "WHERE active = 1 ORDER BY title LIMIT 80"
        ).fetchall()
    if not products:
        await callback.message.answer("Сначала добавь товар в магазин.")
        return
    builder = InlineKeyboardBuilder()
    for product in products:
        suffix = f" · привязан {product['zeto_id']}" if product["zeto_id"] else ""
        builder.button(
            text=_short(f"#{product['id']} {product['title']}{suffix}", 60),
            callback_data=f"admin_zlprod:{product['id']}",
            style="success" if product["zeto_id"] else "primary"
        )
    builder.button(
        text="⬅️ Админ-панель", callback_data="admin_back", style="primary"
    )
    builder.adjust(1)
    await callback.message.answer(
        "🔗 Выбери свой товар, который нужно привязать:",
        reply_markup=builder.as_markup()
    )


@dp.callback_query(F.data.startswith("admin_zlprod:"))
async def admin_zeto_link_pick_our(callback: CallbackQuery):
    if not _admin_only(callback):
        await callback.answer("⛔ Доступ запрещён.", show_alert=True)
        return
    await callback.answer()
    try:
        our_id = int(callback.data.split(":")[1])
    except (ValueError, IndexError):
        return
    product = _get_active_product(our_id)
    if not product:
        await callback.message.answer("Наш товар не найден или отключён.")
        return
    builder = InlineKeyboardBuilder()
    builder.button(
        text="📋 Выбрать товар из Zetocnik",
        callback_data=f"admin_zlpage:{our_id}:0",
        style="success"
    )
    if product["zeto_id"]:
        builder.button(
            text="🔓 Снять текущую привязку",
            callback_data=f"admin_zlunlink:{our_id}",
            style="danger"
        )
    builder.button(
        text="⬅️ К списку наших товаров",
        callback_data="admin_zeto_link",
        style="primary"
    )
    builder.adjust(1)
    await callback.message.answer(
        f"📦 Наш товар: #{our_id} — {product['title']}\n"
        f"Текущая привязка: {product['zeto_id'] or 'нет'}\n\n"
        "Нажми кнопку, чтобы выбрать соответствующий товар Zetocnik.",
        reply_markup=builder.as_markup()
    )


@dp.callback_query(F.data.startswith("admin_zlpage:"))
async def admin_zeto_link_page(callback: CallbackQuery):
    if not _admin_only(callback):
        await callback.answer("⛔ Доступ запрещён.", show_alert=True)
        return
    await callback.answer()
    try:
        _, our_id, offset = callback.data.split(":")
        our_id, offset = int(our_id), int(offset)
    except ValueError:
        return
    await _show_zeto_link_products(callback.message, our_id, offset)


@dp.callback_query(F.data.startswith("admin_zlchoose:"))
async def admin_zeto_link_choose(callback: CallbackQuery):
    if not _admin_only(callback):
        await callback.answer("⛔ Доступ запрещён.", show_alert=True)
        return
    await callback.answer()
    try:
        _, our_id, zeto_id = callback.data.split(":")
        our_id, zeto_id = int(our_id), int(zeto_id)
    except ValueError:
        return
    # При привязке сразу ставим розничную цену: закупка Zetocnik + 50 ₽.
    try:
        supplier_products = await zeto_all_products()
        supplier_product = next(
            (item for item in supplier_products
             if str(item.get("id")) == str(zeto_id)), None
        )
    except Exception as error:
        await callback.message.answer(
            f"⚠️ Не удалось проверить цену товара Zetocnik: {error}. "
            "Привязка не изменена."
        )
        return
    retail_price = zeto_retail_price(supplier_product)
    if supplier_product is None:
        await callback.message.answer("⚠️ Товар Zetocnik не найден. Привязка не изменена.")
        return
    if retail_price is None:
        await callback.message.answer(
            "⚠️ Не удалось определить цену в рублях у товара Zetocnik. "
            "Привязка не изменена, чтобы не установить неверную цену."
        )
        return
    with db() as con:
        ok = con.execute(
            "UPDATE products SET zeto_id = ?, zeto_seen = 0, zeto_stock = 0, "
            "bols_id = NULL, bols_stock = 0, bols_seen = 0, "
            "price = ? WHERE id = ? AND active = 1",
            (zeto_id, retail_price, our_id)
        ).rowcount
    if not ok:
        await callback.message.answer("Наш товар не найден или отключён.")
        return
    try:
        await zeto_sync_stock(notify=False)
        await callback.message.answer(
            f"✅ Привязка готова!\nНаш товар #{our_id} → Zetocnik #{zeto_id}.\n"
            f"Остаток синхронизирован. Цена продажи: {retail_price} ₽ "
            f"(цена Zetocnik + {ZETO_MARKUP_RUB} ₽)."
        )
    except Exception as error:
        await callback.message.answer(
            f"✅ Привязка сохранена, но синхронизация не удалась: {error}"
        )


@dp.callback_query(F.data.startswith("admin_zlunlink:"))
async def admin_zeto_unlink_button(callback: CallbackQuery):
    if not _admin_only(callback):
        await callback.answer("⛔ Доступ запрещён.", show_alert=True)
        return
    await callback.answer()
    try:
        our_id = int(callback.data.split(":")[1])
    except (ValueError, IndexError):
        return
    with db() as con:
        ok = con.execute(
            "UPDATE products SET zeto_id = NULL, zeto_seen = 0, zeto_stock = 0 "
            "WHERE id = ? AND active = 1", (our_id,)
        ).rowcount
    await callback.message.answer(
        "✅ Привязка снята." if ok else "Товар не найден."
    )


@dp.message(Command("zeto_products"))
async def zeto_products_cmd(message: Message):
    if not is_admin(message.from_user.id):
        return
    if not zeto_enabled():
        await message.answer("Не задан ZETOCNIK_API_KEY.")
        return
    try:
        items = await zeto_all_products()
        me = await zeto_request("GET", "/wallet/balance")
    except Exception as error:
        await message.answer(f"⚠️ Ошибка API Zetocnik: {error}")
        return
    bal = (me.get("data") or {})
    lines = [
        f"{'🟢' if p.get('stock', 0) > 0 else '🔴'} {p['id']} — "
        f"{p['title']} — {p['price']} {p.get('currency', '')} "
        f"(в наличии: {p.get('stock', 0)})"
        for p in items
    ]
    text = (f"Баланс Zetocnik: {bal.get('balance')} {bal.get('currency')}"
            "\n\n" + "\n".join(lines) +
            "\n\nПривязать: /zeto_link <наш ID товара> <ID Zetocnik>")
    for chunk, _e in split_with_entities(text, [], 4000):
        await message.answer(chunk)


@dp.message(Command("zeto_link"))
async def zeto_link_cmd(message: Message):
    if not is_admin(message.from_user.id):
        return
    parts = (message.text or "").split()
    try:
        our_id, zeto_id = int(parts[1]), int(parts[2])
    except (ValueError, IndexError):
        await message.answer(
            "Формат: /zeto_link <наш ID товара> <ID в Zetocnik>\n"
            "Отвязать: /zeto_unlink <наш ID товара>\n"
            "Список: /zeto_products"
        )
        return
    with db() as con:
        ok = con.execute(
            "UPDATE products SET zeto_id = ?, zeto_seen = 0, zeto_stock = 0, "
            "bols_id = NULL, bols_stock = 0, bols_seen = 0 WHERE id = ?",
            (zeto_id, our_id)
        ).rowcount
    if not ok:
        await message.answer("Товар с таким ID не найден.")
        return
    try:
        await zeto_sync_stock(notify=False)
    except Exception as error:
        await message.answer(f"Привязано, но синхронизация не удалась: {error}")
        return
    await message.answer(
        f"✅ Товар {our_id} привязан к Zetocnik {zeto_id}. "
        "Остаток синхронизирован, дальше обновляется раз в минуту."
    )


@dp.message(Command("zeto_test"))
async def zeto_test_cmd(message: Message):
    """Тестовый заказ для админа без оплаты: реально покупает товар
    у Zetocnik с их баланса и присылает выдачу."""
    if not is_admin(message.from_user.id):
        return
    try:
        our_id = int((message.text or "").split()[1])
    except (ValueError, IndexError):
        await message.answer(
            "Формат: /zeto_test <наш ID товара>\n"
            "Заказ без оплаты, но товар реально купится на балансе "
            "Zetocnik."
        )
        return
    product = _active_product(our_id)
    if not product or not product["zeto_id"]:
        await message.answer("Товар не найден или не привязан к Zetocnik.")
        return
    with db() as con:
        order_id = con.execute("""
            INSERT INTO orders (user_id, username, product_id, total,
                                status, created_at)
            VALUES (?, ?, ?, 0, 'new', ?)
        """, (
            message.from_user.id, message.from_user.username or "",
            our_id, datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        )).lastrowid
    await message.answer(
        f"🧪 Тестовый заказ №{order_id}: {product['title']}. "
        "Покупаю у Zetocnik..."
    )
    await zeto_fulfill(order_id)


@dp.message(Command("zeto_deliver"))
async def zeto_deliver_cmd(message: Message):
    """Забрать выдачу уже купленного заказа Zetocnik и отправить
    покупателю нашего заказа: /zeto_deliver <наш заказ> <заказ Zetocnik>"""
    if not is_admin(message.from_user.id):
        return
    try:
        _, our, zid = (message.text or "").split()[:3]
        our = int(our)
        int(zid)
    except ValueError:
        await message.answer(
            "Формат: /zeto_deliver <наш номер заказа> <номер заказа "
            "в Zetocnik>"
        )
        return
    with db() as con:
        row = con.execute(
            "SELECT o.user_id, p.title FROM orders o "
            "JOIN products p ON p.id = o.product_id WHERE o.id = ?",
            (our,)
        ).fetchone()
    if not row:
        await message.answer("Заказ не найден.")
        return
    try:
        d = await zeto_request("GET", f"/orders/{zid}/delivery")
    except Exception as error:
        await message.answer(f"⚠️ {error}")
        return
    items = delivery_items(d.get("data"))
    if not items:
        await message.answer("Выдача пустая.")
        return
    await send_delivery(row["user_id"], our, items)
    with db() as con:
        con.execute(
            "UPDATE orders SET status = 'confirmed', zeto_order_id = ? "
            "WHERE id = ?", (zid, our)
        )
    await message.answer(f"✅ Выдача отправлена покупателю заказа №{our}.")


@dp.message(Command("zeto_unlink"))
async def zeto_unlink_cmd(message: Message):
    if not is_admin(message.from_user.id):
        return
    try:
        our_id = int((message.text or "").split()[1])
    except (ValueError, IndexError):
        await message.answer("Формат: /zeto_unlink <наш ID товара>")
        return
    with db() as con:
        con.execute(
            "UPDATE products SET zeto_id = NULL, zeto_stock = 0 "
            "WHERE id = ?", (our_id,)
        )
        if con.execute("SELECT own_items FROM products WHERE id = ?",
                       (our_id,)).fetchone()["own_items"]:
            _sync_own_stock(con, our_id)
    await message.answer("✅ Привязка снята, выдача снова ручная.")


# =========================
# ПЕРЕПРОДАЖА: BOLSSTORE API
# =========================

BOLS_API_KEY = os.getenv("BOLSSTORE_API_KEY", "").strip()
BOLS_BASE_URL = (os.getenv("BOLSSTORE_BASE_URL") or "https://gordstore.vip/api/v1").rstrip("/")
BOLS_SYNC_SECONDS = 60
BOLS_MARKUP_RUB = int(os.getenv("BOLSSTORE_MARKUP_RUB", "50"))
BOLS_LOW_BALANCE_THRESHOLD = float(os.getenv("BOLSSTORE_LOW_BALANCE_THRESHOLD", "50"))
BOLS_BALANCE_CHECK_SECONDS = 300
_bols_busy = set()
_bols_low_balance_notified = False


def bols_enabled():
    return bool(BOLS_API_KEY)


async def bols_request(method, path, json_body=None, params=None, idempotency_key=None):
    headers = {"X-API-Key": BOLS_API_KEY}
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as http:
        async with http.request(
            method, f"{BOLS_BASE_URL}{path}", json=json_body,
            params=params, headers=headers
        ) as resp:
            body = await resp.json(content_type=None)
            if resp.status >= 400:
                # Не выводим ключ и не раскрываем полный ответ поставщика покупателю.
                log.error("BolsStore %s %s: HTTP %s", method, path, resp.status)
                raise RuntimeError(f"BolsStore HTTP {resp.status}: {str(body)[:250]}")
            return body


def _bols_data(body):
    data = body.get("data", body) if isinstance(body, dict) else body
    return data


def _bols_catalog_items(body):
    data = _bols_data(body)
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for key in ("items", "products", "catalog"):
            if isinstance(data.get(key), list):
                return data[key]
        # Некоторые версии API возвращают каталог по категориям.
        out = []
        categories = data.get("categories")
        if isinstance(categories, list):
            for category in categories:
                if isinstance(category, dict):
                    for key in ("items", "products"):
                        if isinstance(category.get(key), list):
                            for item in category[key]:
                                if isinstance(item, dict):
                                    item = dict(item)
                                    item.setdefault("category", category.get("name"))
                                    out.append(item)
        return out
    return []


async def bols_all_products():
    body = await bols_request("GET", "/catalog", params={"currency": "RUB"})
    return _bols_catalog_items(body)


def _bols_item_id(item):
    return item.get("id", item.get("item_id")) if isinstance(item, dict) else None


def _bols_stock(item):
    try:
        return max(0, int(item.get("available_quantity", item.get("stock", 0)) or 0))
    except (TypeError, ValueError):
        return 0


def bols_retail_price(item):
    if not isinstance(item, dict):
        return None
    raw = item.get("price_rub")
    if raw is None:
        raw = item.get("price")
    if raw is None:
        # price_minor для RUB — копейки.
        raw = item.get("price_minor")
        try:
            raw = float(raw) / 100 if raw is not None else None
        except (TypeError, ValueError):
            raw = None
    try:
        return max(0, int(round(float(str(raw).replace(",", "."))))) + BOLS_MARKUP_RUB
    except (TypeError, ValueError):
        return None


async def bols_get_balance():
    body = await bols_request("GET", "/balance")
    data = _bols_data(body)
    if isinstance(data, dict):
        return data.get("balance", data.get("amount")), data.get("currency", "RUB")
    return data, "RUB"


async def bols_sync_stock(notify=True):
    with db() as con:
        linked = con.execute(
            "SELECT id, bols_id, stock, bols_stock, bols_seen, own_items, price "
            "FROM products WHERE bols_id IS NOT NULL"
        ).fetchall()
    if not linked:
        return 0
    remote_items = await bols_all_products()
    remote = {str(_bols_item_id(item)): item for item in remote_items if _bols_item_id(item) is not None}
    changed, restocked = 0, []
    with db() as con:
        for row in linked:
            item = remote.get(str(row["bols_id"]))
            stock = _bols_stock(item) if item else 0
            own = (con.execute(
                "SELECT COUNT(*) FROM product_items WHERE product_id = ? AND sold_order_id IS NULL",
                (row["id"],)
            ).fetchone()[0] if row["own_items"] else 0)
            total = stock + own
            retail = bols_retail_price(item)
            if (total != row["stock"] or stock != row["bols_stock"] or not row["bols_seen"]
                    or (retail is not None and retail != row["price"])):
                if retail is not None:
                    con.execute(
                        "UPDATE products SET stock=?, bols_stock=?, bols_seen=1, price=? WHERE id=?",
                        (total, stock, retail, row["id"])
                    )
                else:
                    con.execute(
                        "UPDATE products SET stock=?, bols_stock=?, bols_seen=1 WHERE id=?",
                        (total, stock, row["id"])
                    )
                changed += 1
            if notify and row["bols_seen"] and stock > row["bols_stock"]:
                restocked.append((row["id"], stock - row["bols_stock"]))
    for pid, qty in restocked:
        product = _get_active_product(pid)
        if product:
            task = asyncio.create_task(broadcast_restock(ADMIN_ID, product, qty))
            _background_tasks.add(task)
            task.add_done_callback(_background_tasks.discard)
    return changed


async def bols_sync_loop():
    while True:
        await asyncio.sleep(BOLS_SYNC_SECONDS)
        if not bols_enabled():
            continue
        try:
            await bols_sync_stock()
        except Exception:
            log.exception("Ошибка синхронизации остатков BolsStore")


async def bols_balance_monitor():
    global _bols_low_balance_notified
    while True:
        if bols_enabled() and ADMIN_ID:
            try:
                balance, currency = await bols_get_balance()
                try:
                    numeric = float(str(balance).replace(",", "."))
                except (TypeError, ValueError):
                    numeric = None
                if numeric is not None and str(currency).upper() in ("RUB", "₽"):
                    if numeric < BOLS_LOW_BALANCE_THRESHOLD and not _bols_low_balance_notified:
                        await bot.send_message(
                            ADMIN_ID,
                            "🚨 Низкий баланс BolsStore!\n\n"
                            f"Остаток: {balance} {currency}\n"
                            f"Порог: {BOLS_LOW_BALANCE_THRESHOLD} ₽\n"
                            "Пополните баланс, чтобы автовыдача не остановилась."
                        )
                        _bols_low_balance_notified = True
                    elif numeric >= BOLS_LOW_BALANCE_THRESHOLD:
                        _bols_low_balance_notified = False
            except Exception:
                log.exception("Ошибка проверки баланса BolsStore")
        await asyncio.sleep(BOLS_BALANCE_CHECK_SECONDS)


async def bols_fulfill(order_id):
    """Покупает позицию через BolsStore API с постоянным Idempotency-Key."""
    if order_id in _bols_busy:
        return
    _bols_busy.add(order_id)
    try:
        with db() as con:
            row = con.execute(
                "SELECT o.user_id, o.status, o.bols_purchase_id, o.bols_idempotency_key, "
                "p.title, p.bols_id, p.id AS pid FROM orders o "
                "JOIN products p ON p.id=o.product_id WHERE o.id=?", (order_id,)
            ).fetchone()
            if not row or not row["bols_id"] or not bols_enabled() or row["status"] != "new":
                return
            if row["bols_purchase_id"] and row["bols_purchase_id"] not in ("pending", "error"):
                return
            key = row["bols_idempotency_key"] or f"goldstore-order-{order_id}-{uuid.uuid4().hex}"
            con.execute(
                "UPDATE orders SET bols_idempotency_key=?, bols_purchase_id='pending' "
                "WHERE id=? AND status='new'", (key, order_id)
            )

        # Цена фиксируется для учёта. Сервер BolsStore сам перепроверит цену и остаток.
        cost = None
        try:
            catalog = await bols_all_products()
            item = next((x for x in catalog if str(_bols_item_id(x)) == str(row["bols_id"])), None)
            if item:
                raw = item.get("price_rub", item.get("price"))
                if raw is not None:
                    cost = float(str(raw).replace(",", "."))
        except Exception:
            log.exception("Не удалось получить закупочную цену BolsStore для заказа %s", order_id)

        try:
            result = await bols_request(
                "POST", "/purchases",
                json_body={"item_id": int(row["bols_id"]), "quantity": 1, "currency": "RUB"},
                idempotency_key=key
            )
            data = _bols_data(result)
            purchase_id = None
            if isinstance(data, dict):
                purchase_obj = data.get("purchase") if isinstance(data.get("purchase"), dict) else data
                purchase_id = purchase_obj.get("purchase_id", purchase_obj.get("id"))
            if purchase_id is not None:
                with db() as con:
                    con.execute("UPDATE orders SET bols_purchase_id=? WHERE id=?", (str(purchase_id), order_id))
            items = delivery_items(data)
            # API документирует отдельный endpoint получения результата покупки.
            if not items and purchase_id is not None:
                for _ in range(8):
                    status_body = await bols_request("GET", f"/purchases/{purchase_id}")
                    status_data = _bols_data(status_body)
                    items = delivery_items(status_data)
                    if items:
                        break
                    if isinstance(status_data, dict) and str(status_data.get("status", "")).lower() in ("failed", "error", "cancelled"):
                        raise RuntimeError("поставщик сообщил, что покупка не выполнена")
                    await asyncio.sleep(2)
            if not items:
                raise RuntimeError("BolsStore не вернул выданный товар; проверьте заказ в кабинете поставщика")
        except Exception as error:
            log.exception("BolsStore: заказ %s не выполнен/не получена выдача", order_id)
            with db() as con:
                con.execute("UPDATE orders SET bols_purchase_id='error' WHERE id=? AND bols_purchase_id='pending'", (order_id,))
            try:
                await bot.send_message(row["user_id"], f"⏳ Заказ №{order_id}: поставщик задерживает выдачу. Администратор проверит заказ.")
            except Exception:
                pass
            if ADMIN_ID:
                try:
                    await bot.send_message(ADMIN_ID, f"⚠️ BolsStore: не удалось завершить выдачу заказа №{order_id} ({row['title']}): {error}. Проверь покупку в кабинете поставщика; при повторе используется тот же Idempotency-Key.")
                except Exception:
                    pass
            return

        await send_delivery(row["user_id"], order_id, items)
        with db() as con:
            changed = con.execute(
                "UPDATE orders SET status='confirmed', bols_purchase_id=? "
                "WHERE id=? AND status='new'", (str(purchase_id or "completed"), order_id)
            ).rowcount
            if changed:
                con.execute("UPDATE products SET sold=sold+1 WHERE id=?", (row["pid"],))
                if cost is not None:
                    con.execute("UPDATE orders SET bols_cost=? WHERE id=?", (cost, order_id))
        if ADMIN_ID:
            try:
                await bot.send_message(ADMIN_ID, f"✅ Заказ №{order_id} выдан автоматически через BolsStore (покупка №{purchase_id or '—'}).")
            except Exception:
                pass
    finally:
        _bols_busy.discard(order_id)


@dp.callback_query(F.data == "admin_bols_balance")
async def admin_bols_balance(callback: CallbackQuery):
    if not _admin_only(callback):
        await callback.answer("⛔ Доступ запрещён.", show_alert=True)
        return
    await callback.answer()
    if not bols_enabled():
        await callback.message.answer("Не задан BOLSSTORE_API_KEY в Railway Variables.")
        return
    try:
        balance, currency = await bols_get_balance()
        await callback.message.answer(f"💳 Баланс BolsStore: {balance} {currency}\n⚠️ Порог предупреждения: {BOLS_LOW_BALANCE_THRESHOLD} ₽")
    except Exception as error:
        await callback.message.answer(f"⚠️ Не удалось получить баланс BolsStore: {error}")


def _bols_link_products_keyboard(products, our_id, offset=0, page_size=8):
    builder = InlineKeyboardBuilder()
    page = products[offset:offset + page_size]
    for item in page:
        iid = _bols_item_id(item)
        title = str(item.get("name") or item.get("title") or f"Товар {iid}")
        price = item.get("price_rub", item.get("price", "?"))
        stock = _bols_stock(item)
        builder.button(text=f"{_short(title, 24)} · {price} ₽ · {stock} шт.", callback_data=f"admin_blchoose:{our_id}:{iid}", style="success" if stock > 0 else None)
    if offset > 0:
        builder.button(text="⬅️ Назад", callback_data=f"admin_blpage:{our_id}:{max(0, offset-page_size)}")
    if offset + page_size < len(products):
        builder.button(text="Вперёд ➡️", callback_data=f"admin_blpage:{our_id}:{offset+page_size}")
    builder.button(text="⬅️ К товарам Gold Store", callback_data="admin_bols_link")
    builder.adjust(1)
    return builder.as_markup()


async def _show_bols_link_products(target, our_id, offset=0):
    if not bols_enabled():
        await target.answer("⚠️ Не задан BOLSSTORE_API_KEY.")
        return
    try:
        products = await bols_all_products()
    except Exception as error:
        await target.answer(f"⚠️ Не удалось загрузить каталог BolsStore: {error}")
        return
    if not products:
        await target.answer("В каталоге BolsStore пока нет товаров.")
        return
    await target.answer(
        f"🔗 Выбери товар BolsStore для нашего товара #{our_id}.\n"
        f"Страница {offset // 8 + 1} из {(len(products) + 7) // 8}.",
        reply_markup=_bols_link_products_keyboard(products, our_id, offset)
    )


@dp.callback_query(F.data == "admin_bols_link")
async def admin_bols_link_start(callback: CallbackQuery):
    if not _admin_only(callback):
        await callback.answer("⛔ Доступ запрещён.", show_alert=True)
        return
    await callback.answer()
    with db() as con:
        products = con.execute("SELECT id, title, bols_id FROM products WHERE active=1 ORDER BY id DESC").fetchall()
    builder = InlineKeyboardBuilder()
    for p in products:
        suffix = f" · BolsStore {p['bols_id']}" if p["bols_id"] else ""
        builder.button(text=f"#{p['id']} {_short(p['title'], 28)}{suffix}", callback_data=f"admin_blpick:{p['id']}")
    builder.button(text="⬅️ В админ-панель", callback_data="admin_back")
    builder.adjust(1)
    await callback.message.answer("Выбери товар Gold Store для привязки к BolsStore:", reply_markup=builder.as_markup())


@dp.callback_query(F.data.startswith("admin_blpick:"))
async def admin_bols_link_pick_our(callback: CallbackQuery):
    if not _admin_only(callback):
        await callback.answer("⛔ Доступ запрещён.", show_alert=True)
        return
    await callback.answer()
    try:
        our_id = int(callback.data.split(":")[1])
    except (ValueError, IndexError):
        return
    product = _get_active_product(our_id)
    if not product:
        await callback.message.answer("Наш товар не найден или отключён.")
        return
    builder = InlineKeyboardBuilder()
    builder.button(text="📋 Выбрать товар из BolsStore", callback_data=f"admin_blpage:{our_id}:0", style="success")
    if product["bols_id"]:
        builder.button(text="🔓 Снять текущую привязку", callback_data=f"admin_blunlink:{our_id}", style="danger")
    builder.button(text="⬅️ К списку наших товаров", callback_data="admin_bols_link")
    builder.adjust(1)
    await callback.message.answer(f"📦 Наш товар: #{our_id} — {product['title']}\nТекущая привязка BolsStore: {product['bols_id'] or 'нет'}", reply_markup=builder.as_markup())


@dp.callback_query(F.data.startswith("admin_blpage:"))
async def admin_bols_link_page(callback: CallbackQuery):
    if not _admin_only(callback):
        await callback.answer("⛔ Доступ запрещён.", show_alert=True)
        return
    await callback.answer()
    try:
        _, our_id, offset = callback.data.split(":")
        our_id, offset = int(our_id), int(offset)
    except ValueError:
        return
    await _show_bols_link_products(callback.message, our_id, offset)


@dp.callback_query(F.data.startswith("admin_blchoose:"))
async def admin_bols_link_choose(callback: CallbackQuery):
    if not _admin_only(callback):
        await callback.answer("⛔ Доступ запрещён.", show_alert=True)
        return
    await callback.answer()
    try:
        _, our_id, item_id = callback.data.split(":")
        our_id = int(our_id)
    except ValueError:
        return
    try:
        catalog = await bols_all_products()
        item = next((x for x in catalog if str(_bols_item_id(x)) == str(item_id)), None)
    except Exception as error:
        await callback.message.answer(f"⚠️ Не удалось проверить товар BolsStore: {error}")
        return
    retail = bols_retail_price(item)
    if not item or retail is None:
        await callback.message.answer("⚠️ Товар не найден или его цена не распознана. Привязка не изменена.")
        return
    with db() as con:
        ok = con.execute(
            "UPDATE products SET bols_id=?, zeto_id=NULL, zeto_stock=0, zeto_seen=0, bols_stock=0, bols_seen=0, price=? WHERE id=? AND active=1",
            (str(item_id), retail, our_id)
        ).rowcount
    if not ok:
        await callback.message.answer("Наш товар не найден или отключён.")
        return
    try:
        await bols_sync_stock(notify=False)
        await callback.message.answer(f"✅ Привязка готова!\nНаш товар #{our_id} → BolsStore #{item_id}.\nЦена продажи: {retail} ₽ (закупка + {BOLS_MARKUP_RUB} ₽). Остаток синхронизирован.")
    except Exception as error:
        await callback.message.answer(f"✅ Привязка сохранена, но синхронизация не удалась: {error}")


@dp.callback_query(F.data.startswith("admin_blunlink:"))
async def admin_bols_unlink(callback: CallbackQuery):
    if not _admin_only(callback):
        await callback.answer("⛔ Доступ запрещён.", show_alert=True)
        return
    await callback.answer()
    try:
        our_id = int(callback.data.split(":")[1])
    except (ValueError, IndexError):
        return
    with db() as con:
        ok = con.execute("UPDATE products SET bols_id=NULL, bols_stock=0, bols_seen=0 WHERE id=? AND active=1", (our_id,)).rowcount
    await callback.message.answer("✅ Привязка BolsStore снята." if ok else "Товар не найден.")


@dp.message(Command("bols_products"))
async def bols_products_cmd(message: Message):
    if not is_admin(message.from_user.id):
        return
    if not bols_enabled():
        await message.answer("Не задан BOLSSTORE_API_KEY.")
        return
    try:
        items = await bols_all_products()
        balance, currency = await bols_get_balance()
    except Exception as error:
        await message.answer(f"⚠️ Ошибка API BolsStore: {error}")
        return
    lines = [f"{'🟢' if _bols_stock(x)>0 else '🔴'} {_bols_item_id(x)} — {x.get('name') or x.get('title') or 'Без названия'} — {x.get('price_rub', x.get('price', '?'))} ₽ (в наличии: {_bols_stock(x)})" for x in items]
    text = f"Баланс BolsStore: {balance} {currency}\n\n" + "\n".join(lines) + "\n\nПривязка: админ-панель → «Привязать товар к BolsStore»."
    for chunk in [text[i:i+3900] for i in range(0, len(text), 3900)]:
        await message.answer(chunk)


@dp.message(Command("bols_link"))
async def bols_link_cmd(message: Message):
    if not is_admin(message.from_user.id):
        return
    parts = (message.text or "").split()
    try:
        our_id, item_id = int(parts[1]), parts[2]
    except (ValueError, IndexError):
        await message.answer("Формат: /bols_link <наш ID товара> <ID BolsStore>")
        return
    try:
        catalog = await bols_all_products()
        item = next((x for x in catalog if str(_bols_item_id(x)) == str(item_id)), None)
    except Exception as error:
        await message.answer(f"Ошибка каталога BolsStore: {error}")
        return
    retail = bols_retail_price(item)
    if not item or retail is None:
        await message.answer("Товар не найден или цена не распознана.")
        return
    with db() as con:
        ok = con.execute("UPDATE products SET bols_id=?, zeto_id=NULL, zeto_stock=0, zeto_seen=0, bols_stock=0, bols_seen=0, price=? WHERE id=?", (str(item_id), retail, our_id)).rowcount
    if not ok:
        await message.answer("Наш товар не найден.")
        return
    await bols_sync_stock(notify=False)
    await message.answer(f"✅ Товар {our_id} привязан к BolsStore {item_id}; цена {retail} ₽.")


@dp.message(Command("bols_unlink"))
async def bols_unlink_cmd(message: Message):
    if not is_admin(message.from_user.id):
        return
    try:
        our_id = int((message.text or "").split()[1])
    except (ValueError, IndexError):
        await message.answer("Формат: /bols_unlink <наш ID товара>")
        return
    with db() as con:
        con.execute("UPDATE products SET bols_id=NULL, bols_stock=0, bols_seen=0 WHERE id=?", (our_id,))
    await message.answer("✅ Привязка BolsStore снята.")


# =========================
# ПОМОЩЬ И ДОКУМЕНТЫ
# =========================

@dp.callback_query(F.data == "help")
async def help_page(callback: CallbackQuery):
    await callback.answer()

    await callback.message.answer(
        "ℹ️ Помощь\n\n"
        "По вопросам заказов, оплаты и пополнения баланса "
        "обращайся в поддержку: @fenaco",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(
                text="🆘 Написать в поддержку",
                url="https://t.me/fenaco", style="success"
            )],
            [InlineKeyboardButton(
                text="⬅️ Назад в меню", callback_data="home",
                style="primary"
            )],
        ])
    )


async def answer_document(message, text, reply_markup=None):
    """Документ может быть длиннее лимита Telegram (4096) — шлём частями,
    клавиатура только под последней."""
    chunks = split_with_entities(text, [])
    for index, (chunk, _) in enumerate(chunks):
        last = index == len(chunks) - 1
        await message.answer(chunk, reply_markup=reply_markup if last else None)


@dp.callback_query(F.data == "privacy")
async def privacy(callback: CallbackQuery):
    await callback.answer()

    await answer_document(
        callback.message, get_document("privacy"), back_menu()
    )


@dp.callback_query(F.data == "rules")
async def rules(callback: CallbackQuery):
    await callback.answer()

    await answer_document(
        callback.message, get_document("rules"), back_menu()
    )


# =========================
# ДОБАВЛЕНИЕ ТОВАРА ЧЕРЕЗ /add
# =========================

@dp.message(Command("add"))
async def add_product(message: Message):
    if not is_admin(message.from_user.id):
        await message.answer("⛔ Доступ запрещён.")
        return

    full = message.text or ""
    all_ents = entities_to_list(message.entities)
    parts = full.split("|")

    if len(parts) != 5:
        await message.answer(
            "Формат команды:\n\n"
            "/add категория | название | описание | цена | количество"
        )
        return

    # Границы частей в UTF-16 для переноса entities.
    bounds = []
    pos = 0

    for part in parts:
        bounds.append((u16(full[:pos]), u16(full[:pos + len(part)])))
        pos += len(part) + 1

    try:
        category_name = parts[0].replace("/add", "").strip()
        title, title_ents = strip_with_entities(
            *slice_with_entities(full, all_ents, *bounds[1])
        )
        description, desc_ents = strip_with_entities(
            *slice_with_entities(full, all_ents, *bounds[2])
        )
        price = int(parts[3].strip())
        stock = int(parts[4].strip())

        if (
            not category_name
            or not title
            or not description
            or price < 0
            or stock < 0
        ):
            raise ValueError

    except ValueError:
        await message.answer("Проверь данные товара.")
        return

    insert_product(
        category_name, title, description, price, stock,
        title_ents, desc_ents
    )

    await message.answer("✅ Товар добавлен в каталог!")


# =========================
# АДМИН: ЗАЯВКИ
# =========================

async def send_orders(message: Message):
    with db() as con:
        orders = con.execute("""
            SELECT orders.*, products.title
            FROM orders
            LEFT JOIN products ON products.id = orders.product_id
            ORDER BY orders.id DESC
            LIMIT 20
        """).fetchall()

    if not orders:
        await message.answer("Заявок пока нет.")
        return

    text = "📋 Последние заявки:\n\n"

    for order in orders:
        text += (
            f"№{order['id']} — {order['title'] or 'Товар удалён'}\n"
            f"Покупатель: {order['user_id']}\n"
            f"Сумма: {order['total']} ₽\n"
            f"Статус: {order['status']}\n\n"
        )

    builder = InlineKeyboardBuilder()
    for order in orders:
        if order["status"] == "new":
            builder.row(InlineKeyboardButton(
                text=f"✅ Подтвердить №{order['id']}",
                callback_data=f"confirm_order:{order['id']}",
                style="success"
            ))

    await message.answer(text, reply_markup=builder.as_markup())


@dp.callback_query(F.data.startswith("confirm_order:"))
async def confirm_order(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔ Доступ запрещён.", show_alert=True)
        return

    try:
        order_id = int(callback.data.split(":")[1])
    except (ValueError, IndexError):
        await callback.answer()
        return

    with db() as con:
        changed = con.execute(
            "UPDATE orders SET status = 'confirmed' "
            "WHERE id = ? AND status = 'new'",
            (order_id,)
        ).rowcount

        if changed:
            con.execute("""
                UPDATE products SET sold = sold + 1
                WHERE id = (SELECT product_id FROM orders WHERE id = ?)
            """, (order_id,))

    if changed:
        await callback.answer(f"Заказ №{order_id} подтверждён.", show_alert=True)
    else:
        await callback.answer("Заказ уже обработан или не найден.", show_alert=True)


@dp.message(Command("orders"))
async def orders_command(message: Message):
    if not is_admin(message.from_user.id):
        await message.answer("⛔ Доступ запрещён.")
        return

    await send_orders(message)


@dp.callback_query(F.data == "admin_orders")
async def admin_orders_callback(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer(
            "⛔ Доступ запрещён.",
            show_alert=True
        )
        return

    await callback.answer()
    await send_orders(callback.message)


# =========================
# ДИАГНОСТИКА
# =========================

class LogIncomingMiddleware(BaseMiddleware):
    """Логирует метаданные входящих сообщений. Сам текст не пишем."""

    async def __call__(self, handler, event, data):
        if isinstance(event, Message):
            ents = event.entities or []
            custom = sum(1 for e in ents if e.type == "custom_emoji")
            log.info(
                "incoming message user=%s chat=%s text_len=%s "
                "entities=%s custom_emoji=%s content_type=%s extra_fields=%s",
                event.from_user.id if event.from_user else None,
                event.chat.id,
                len(event.text or event.caption or ""),
                entity_types(ents),
                custom,
                event.content_type,
                sorted((event.model_extra or {}).keys()),
            )
        elif isinstance(event, CallbackQuery):
            log.info(
                "incoming callback user=%s data=%s",
                event.from_user.id, event.data
            )

        return await handler(event, data)


dp.message.outer_middleware(LogIncomingMiddleware())
dp.callback_query.outer_middleware(LogIncomingMiddleware())


@dp.errors()
async def on_error(event: ErrorEvent):
    log.error(
        "Необработанная ошибка в хендлере",
        exc_info=event.exception
    )
    update = event.update
    message = update.message or (
        update.callback_query.message if update.callback_query else None
    )

    if message:
        try:
            await message.answer(
                "⚠️ Произошла ошибка. "
                + describe_telegram_error(event.exception)
            )
        except Exception:
            log.exception("Не удалось отправить сообщение об ошибке")


@dp.message(F.from_user.id == ADMIN_ID, ~F.text)
async def admin_non_text_during_state(message: Message):
    if ADMIN_ID and (get_state(message.from_user.id, PRODUCT)
                     or get_state(message.from_user.id, PRODUCT_EDIT)):
        # Текст мог прийти не в message.text (rich message, caption).
        text, _, source = extract_message_text(message)

        if text.strip() and not text.strip().startswith("/"):
            log.info("text recovered from %s, len=%s", source, len(text))
            if not await process_product_add(message):
                await process_product_edit(message)
            return

        log_rejected_message(message, "no_text_in_message")
        await message.answer(
            "⚠️ Сейчас нужен текст. Для отмены отправь /cancel"
        )


# =========================
# ОДИН ЭКЗЕМПЛЯР POLLING
# =========================

_lock_file = None


def acquire_single_instance_lock():
    """Не даёт запустить второй процесс бота в том же контейнере/томе."""
    global _lock_file
    import fcntl

    lock_path = Path(DB_PATH).parent / "bot.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    _lock_file = open(lock_path, "w")

    try:
        fcntl.flock(_lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        log.error("Уже запущен другой экземпляр бота (%s). Выход.", lock_path)
        raise SystemExit(1)


async def notify_pending_states():
    """После рестарта сообщаем админу, что добавление товара сохранено."""
    if not ADMIN_ID:
        return

    state = get_state(ADMIN_ID, PRODUCT)

    if not state:
        return

    try:
        if state.get("broken") or state["step"] not in PRODUCT_STEPS:
            clear_state(ADMIN_ID, PRODUCT)
            text = (
                "⚠️ Бот перезапущен, добавление товара восстановить "
                "не удалось.\n" + RESTART_HINT
            )
        else:
            text = (
                "🔄 Бот перезапущен. Добавление товара сохранено, "
                "продолжаем.\n\n" + STEP_PROMPTS[state["step"]] +
                "\n\nДля отмены отправь /cancel"
            )

        await bot.send_message(ADMIN_ID, text)
    except Exception:
        log.exception("Не удалось уведомить админа о восстановлении")


# =========================
# ЗАПУСК
# =========================

async def main():
    acquire_single_instance_lock()
    init_db()
    apply_document_fixes()

    log.info("Gold Store запущен!")
    log.info("DB_PATH=%s", DB_PATH)
    log.info("Баннер найден: %s", BANNER_PATH.is_file())
    log.info("ADMIN_ID задан: %s", ADMIN_ID != 0)
    log.info("Канал для проверки: %s", CHANNEL_ID)
    log.info("Чат для проверки: %s", CHAT_ID)

    await notify_pending_states()

    log.info("Platega подключена: %s", platega_enabled())
    log.info("Crypto Pay (USDT) подключен: %s", bool(CRYPTO_PAY_TOKEN))
    poller = asyncio.create_task(topup_poller())
    _background_tasks.add(poller)
    log.info("Zetocnik API подключен: %s", zeto_enabled())
    zsync = asyncio.create_task(zeto_sync_loop())
    _background_tasks.add(zsync)
    zbalance = asyncio.create_task(zeto_balance_monitor())
    _background_tasks.add(zbalance)
    log.info("BolsStore API подключён: %s", bols_enabled())
    bsync = asyncio.create_task(bols_sync_loop())
    _background_tasks.add(bsync)
    bbalance = asyncio.create_task(bols_balance_monitor())
    _background_tasks.add(bbalance)

    try:
        await dp.start_polling(bot)
    except TelegramConflictError:
        log.exception(
            "Конфликт polling: тот же BOT_TOKEN используется "
            "другим экземпляром бота"
        )
        raise


if __name__ == "__main__":
    asyncio.run(main())
