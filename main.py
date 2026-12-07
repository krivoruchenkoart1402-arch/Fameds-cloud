import asyncio
import json
import logging
import os
import sqlite3
from datetime import datetime
from pathlib import Path

from aiogram import Bot, Dispatcher, F, BaseMiddleware
from aiogram.filters import Command, CommandStart
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import (
    MessageEntity,
    Message,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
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

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s"
)
log = logging.getLogger("goldstore")


class RedactSecrets(logging.Filter):
    """Вырезает BOT_TOKEN из любых записей лога (включая traceback)."""

    def filter(self, record):
        if TOKEN:
            try:
                text = record.getMessage()
                if TOKEN in text:
                    record.msg = text.replace(TOKEN, "***")
                    record.args = None
                if record.exc_info:
                    record.exc_text = None
                    record.exc_text = logging.Formatter().formatException(
                        record.exc_info
                    ).replace(TOKEN, "***")
                    record.exc_info = None
            except Exception:
                pass
        return True


for _handler in logging.getLogger().handlers:
    _handler.addFilter(RedactSecrets())

bot = Bot(TOKEN)
dp = Dispatcher()

log = logging.getLogger("goldstore")

# Лимиты Telegram Bot API: 4096 символов в сообщении, 100 entities на сообщение.
MAX_MESSAGE_LEN = 4096
MAX_ENTITIES = 100
CARD_OVERHEAD = 300  # заголовок, цена, наличие, продано
MAX_DESCRIPTION_LEN = MAX_MESSAGE_LEN - CARD_OVERHEAD

admin_document_states = {}
product_add_states = {}  # кэш; источник правды — таблица admin_states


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
    if "description_entities" not in columns:
        con.execute(
            "ALTER TABLE products ADD COLUMN description_entities TEXT"
        )
    con.execute("""
        CREATE TABLE IF NOT EXISTS product_custom_emojis (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            product_id INTEGER NOT NULL,
            offset INTEGER NOT NULL,
            length INTEGER NOT NULL,
            custom_emoji_id TEXT NOT NULL,
            fallback TEXT
        )
    """)


# =========================
# ENTITIES / PREMIUM EMOJI
# =========================
# Telegram считает offset/length в UTF-16 code units, а не в символах Python.

def _u16len(text):
    return len(text.encode("utf-16-le")) // 2


def cut_text(text, entities, start, end):
    """Вырезает [start:end) (в UTF-16 units) вместе с entities, сдвигая offsets."""
    raw = text.encode("utf-16-le")
    part = raw[start * 2:end * 2].decode("utf-16-le", errors="ignore")
    result = []
    for e in entities or []:
        e_start, e_end = e.offset, e.offset + e.length
        if e_end <= start or e_start >= end:
            continue
        new_start = max(e_start, start) - start
        new_end = min(e_end, end) - start
        data = e.model_dump(exclude_none=True)
        data["offset"] = new_start
        data["length"] = new_end - new_start
        result.append(MessageEntity(**data))
    return part, result


def strip_text(text, entities):
    """strip() с корректным пересчётом entities."""
    total = _u16len(text)
    left = _u16len(text[:len(text) - len(text.lstrip())])
    right = total - _u16len(text[len(text.rstrip()):])
    return cut_text(text, entities, left, right)


def entities_to_json(entities):
    if not entities:
        return None
    return json.dumps(
        [e.model_dump(exclude_none=True) for e in entities],
        ensure_ascii=False
    )


def entities_from_json(raw):
    if not raw:
        return []
    try:
        return [MessageEntity(**d) for d in json.loads(raw)]
    except Exception:
        log.exception("Не удалось прочитать description_entities")
        return []


def custom_emoji_of(text, entities):
    """[(offset, length, custom_emoji_id, символ-fallback)]"""
    raw = text.encode("utf-16-le")
    return [
        (
            e.offset,
            e.length,
            e.custom_emoji_id,
            raw[e.offset * 2:(e.offset + e.length) * 2].decode(
                "utf-16-le", errors="ignore"
            ),
        )
        for e in entities or []
        if e.type == "custom_emoji" and e.custom_emoji_id
    ]


def validate_description(text, entities):
    """Возвращает текст ошибки или None."""
    if len(text) > MAX_DESCRIPTION_LEN:
        return (
            f"Описание слишком длинное: {len(text)} символов, "
            f"максимум {MAX_DESCRIPTION_LEN}."
        )
    if len(entities or []) > MAX_ENTITIES:
        return (
            f"Слишком много форматирования/эмодзи: {len(entities)}, "
            f"максимум {MAX_ENTITIES} на сообщение."
        )
    return None


def save_product_emojis(con, product_id, text, entities):
    con.execute(
        "DELETE FROM product_custom_emojis WHERE product_id = ?",
        (product_id,)
    )
    for offset, length, emoji_id, fallback in custom_emoji_of(text, entities):
        con.execute(
            "INSERT INTO product_custom_emojis "
            "(product_id, offset, length, custom_emoji_id, fallback) "
            "VALUES (?, ?, ?, ?, ?)",
            (product_id, offset, length, emoji_id, fallback)
        )


def insert_product(con, category, title, text, entities, price, stock):
    cur = con.execute(
        "INSERT INTO products (category, title, description, "
        "description_entities, price, stock) VALUES (?, ?, ?, ?, ?, ?)",
        (category, title, text, entities_to_json(entities), price, stock)
    )
    save_product_emojis(con, cur.lastrowid, text, entities)
    return cur.lastrowid


def build_card(product):
    """Текст карточки + entities описания со сдвигом на заголовок."""
    head = f"📦 {product['title']}\n\n"
    desc = product["description"]
    tail = (
        f"\n\n💰 Цена: {product['price']} ₽\n"
        f"📊 Наличие: {product['stock']}\n"
        f"🔥 Продано: {product['sold']}"
    )
    shift = _u16len(head)
    entities = []
    for e in entities_from_json(product["description_entities"]):
        data = e.model_dump(exclude_none=True)
        data["offset"] += shift
        entities.append(MessageEntity(**data))
    return head + desc + tail, entities


async def answer_with_entities(message, text, entities, **kwargs):
    """Отправка с entities; при ошибке Telegram — понижение формата.

    1) всё как есть (Premium-эмодзи + форматирование);
    2) без custom_emoji (останется обычный эмодзи-символ из текста);
    3) чистый текст.
    Premium-эмодзи не заменяются молча: каждое понижение пишется в лог.
    """
    attempts = [entities]
    no_custom = [e for e in entities if e.type != "custom_emoji"]
    if len(no_custom) != len(entities):
        attempts.append(no_custom)
    if no_custom:
        attempts.append([])
    last_error = None
    for i, ents in enumerate(attempts):
        try:
            return await message.answer(
                text, entities=ents or None, parse_mode=None, **kwargs
            )
        except TelegramBadRequest as exc:
            last_error = exc
            log.warning(
                "Telegram отклонил формат (попытка %s/%s): %s",
                i + 1, len(attempts), exc
            )
    raise last_error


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

        con.execute("""
            CREATE TABLE IF NOT EXISTS admin_states (
                user_id INTEGER PRIMARY KEY,
                payload TEXT NOT NULL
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
# ПРОВЕРКА АДМИНА
# =========================

def is_admin(user_id):
    return ADMIN_ID != 0 and user_id == ADMIN_ID


# Состояние добавления товара хранится в БД (/data), поэтому не теряется
# при перезапуске или редеплое контейнера.

def load_product_state(user_id):
    state = product_add_states.get(user_id)

    if state is not None:
        return state

    try:
        with db() as con:
            row = con.execute(
                "SELECT payload FROM admin_states WHERE user_id = ?",
                (user_id,)
            ).fetchone()
    except Exception:
        log.exception("Не удалось прочитать admin_states")
        return None

    if not row:
        return None

    state = json.loads(row["payload"])
    product_add_states[user_id] = state
    return state


def save_product_state(user_id, state):
    product_add_states[user_id] = state

    with db() as con:
        con.execute(
            "INSERT OR REPLACE INTO admin_states (user_id, payload) "
            "VALUES (?, ?)",
            (user_id, json.dumps(state, ensure_ascii=False))
        )


def clear_product_state(user_id):
    product_add_states.pop(user_id, None)

    try:
        with db() as con:
            con.execute(
                "DELETE FROM admin_states WHERE user_id = ?", (user_id,)
            )
    except Exception:
        log.exception("Не удалось очистить admin_states")


def entity_summary(message):
    entities = list(message.entities or []) + list(message.caption_entities or [])
    return [e.type for e in entities]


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
            print(
                f"Ошибка проверки подписки {chat_id}: {error}"
            )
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


class AdminLogMiddleware(BaseMiddleware):
    """Логирует каждое сообщение админа до фильтров и проверки состояния."""

    async def __call__(self, handler, event, data):
        message = event.message

        if message is not None and message.from_user is not None \
                and is_admin(message.from_user.id):
            types = entity_summary(message)
            log.info(
                "ADMIN IN update=%s msg=%s content_type=%s "
                "text_len=%s entities=%s types=%s "
                "product_state=%s doc_state=%s",
                event.update_id,
                message.message_id,
                message.content_type,
                len(message.text or message.caption or ""),
                len(types),
                sorted(set(str(t) for t in types)),
                (load_product_state(message.from_user.id) or {}).get("step"),
                admin_document_states.get(message.from_user.id),
            )

        return await handler(event, data)


dp.update.outer_middleware(AdminLogMiddleware())


@dp.error()
async def on_error(event):
    log.error("Необработанное исключение: %r", event.exception,
              exc_info=event.exception)

    message = event.update.message

    if message is not None and message.from_user is not None \
            and is_admin(message.from_user.id):
        try:
            await message.answer(
                "⚠️ Внутренняя ошибка бота. Введённые данные сохранены, "
                "попробуй ещё раз."
            )
        except Exception:
            log.exception("Не удалось уведомить админа об ошибке")

    return True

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


def categories_menu(categories):
    builder = InlineKeyboardBuilder()

    for category in categories:
        builder.button(
            text=f"📦 {category}",
            callback_data=f"cat:{category}",
            style="primary"
        )

    builder.button(
        text="⬅️ Назад",
        callback_data="home",
        style="primary"
    )

    builder.adjust(2)
    return builder.as_markup()


def products_menu(products, category):
    builder = InlineKeyboardBuilder()

    for product in products:
        builder.button(
            text=f"{product['title']} — {product['price']} ₽",
            callback_data=f"product:{product['id']}",
            style="primary"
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
                text="🛒 Оформить заявку",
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
    if not is_admin(message.from_user.id):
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
# МОЙ ID
# =========================

@dp.message(Command("myid"))
async def myid(message: Message):
    await message.answer(
        f"Твой Telegram ID: {message.from_user.id}"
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

    save_product_state(callback.from_user.id, {
        "step": "category"
    })

    await callback.message.answer(
        "➕ Добавление товара\n\n"
        "Шаг 1/5. Отправь категорию товара.\n\n"
        "Для отмены отправь /cancel"
    )


async def process_product_add(message: Message):
    user_id = message.from_user.id
    state = load_product_state(user_id)

    if not state:
        return False

    raw_text = message.text or ""
    value = raw_text.strip()

    if value == "/cancel":
        clear_product_state(user_id)
        await message.answer("❌ Добавление товара отменено.")
        return True

    if not value:
        await message.answer("⚠️ Отправь текст.")
        return True

    step = state["step"]

    if step == "category":
        state["category"] = value
        state["step"] = "title"
        save_product_state(user_id, state)

        await message.answer(
            "Шаг 2/5.\n\n"
            "Отправь название товара:"
        )

    elif step == "title":
        state["title"] = value
        state["step"] = "description"
        save_product_state(user_id, state)

        await message.answer(
            "Шаг 3/5.\n\n"
            "Отправь описание товара:"
        )

    elif step == "description":
        text, entities = strip_text(raw_text, message.entities)
        error = validate_description(text, entities)
        if error:
            await message.answer(f"⚠️ {error}\nОтправь описание короче.")
            return True

        state["description"] = text
        state["description_entities"] = entities_to_json(entities)
        state["step"] = "price"
        save_product_state(user_id, state)

        await message.answer(
            "Шаг 4/5.\n\n"
            "Отправь цену товара в рублях:"
        )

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

        state["price"] = price
        state["step"] = "stock"
        save_product_state(user_id, state)

        await message.answer(
            "Шаг 5/5.\n\n"
            "Отправь количество товара:"
        )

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

        with db() as con:
            insert_product(
                con,
                state["category"],
                state["title"],
                state["description"],
                entities_from_json(state.get("description_entities")),
                state["price"],
                stock
            )

        clear_product_state(user_id)

        await message.answer(
            "✅ Товар успешно добавлен!\n\n"
            f"📦 Название: {state['title']}\n"
            f"📂 Категория: {state['category']}\n"
            f"💰 Цена: {state['price']} ₽\n"
            f"📊 Количество: {stock}"
        )

    return True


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

    admin_document_states[callback.from_user.id] = document_name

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

    cancelled = False

    if message.from_user.id in admin_document_states:
        admin_document_states.pop(message.from_user.id, None)
        cancelled = True

    if load_product_state(message.from_user.id):
        clear_product_state(message.from_user.id)
        cancelled = True

    if cancelled:
        await message.answer("❌ Действие отменено.")
    else:
        await message.answer("Сейчас ничего не редактируется.")


@dp.message(F.text & ~F.text.startswith("/"))
async def receive_text(message: Message):
    user_id = message.from_user.id

    if not is_admin(user_id):
        return

    try:
        await handle_admin_text(message)
    except Exception:
        log.exception(
            "Ошибка обработки текста админа (len=%s)",
            len(message.text or "")
        )
        # Состояние остаётся в БД, ранее принятые поля не теряются.
        try:
            await message.answer(
                "⚠️ Не удалось обработать сообщение. Введённые данные "
                "сохранены, отправь это сообщение ещё раз или /cancel."
            )
        except Exception:
            log.exception("Не удалось отправить сообщение об ошибке")


async def handle_admin_text(message: Message):
    user_id = message.from_user.id

    # Сначала проверяем, идёт ли добавление товара.
    if await process_product_add(message):
        return

    # Затем проверяем редактирование документов.
    document_name = admin_document_states.get(user_id)

    if not document_name:
        # Раньше здесь был молчаливый return.
        await message.answer(
            "ℹ️ Сейчас нет активного шага (после перезапуска бота "
            "состояние документов сбрасывается). "
            "Открой /admin и начни действие заново."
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
    admin_document_states.pop(user_id, None)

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

    await callback.message.answer(
        document_text[:4000],
        reply_markup=document_admin_menu()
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

    await callback.message.answer(
        "🛒 Магазин\n\nВыбери категорию:",
        reply_markup=categories_menu(categories)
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

    await callback.message.answer(
        f"📦 Категория: {category_name}\n\nВыбери товар:",
        reply_markup=products_menu(products, category_name)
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

    text, entities = build_card(product)

    await answer_with_entities(
        callback.message,
        text,
        entities,
        reply_markup=product_menu(product_id)
    )


# =========================
# ОФОРМЛЕНИЕ ЗАЯВКИ
# =========================

@dp.callback_query(F.data.startswith("buy:"))
async def buy_product(callback: CallbackQuery):
    await callback.answer()

    try:
        product_id = int(callback.data.split(":")[1])
    except (ValueError, IndexError):
        return

    user = callback.from_user

    with db() as con:
        product = con.execute("""
            SELECT * FROM products
            WHERE id = ? AND active = 1
        """, (product_id,)).fetchone()

        if not product:
            await callback.message.answer("Товар не найден.")
            return

        if product["stock"] <= 0:
            await callback.message.answer(
                "К сожалению, товара сейчас нет в наличии."
            )
            return

        con.execute("""
            INSERT INTO orders (
                user_id,
                username,
                product_id,
                total,
                status,
                created_at
            )
            VALUES (?, ?, ?, ?, 'new', ?)
        """, (
            user.id,
            user.username or "",
            product_id,
            product["price"],
            datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        ))

        order_id = con.execute(
            "SELECT last_insert_rowid()"
        ).fetchone()[0]

    await callback.message.answer(
        f"✅ Заявка №{order_id} создана!\n\n"
        f"📦 Товар: {product['title']}\n"
        f"💰 Сумма: {product['price']} ₽\n\n"
        "Администратор свяжется с тобой."
    )

    if ADMIN_ID:
        try:
            await bot.send_message(
                ADMIN_ID,
                f"🛒 Новая заявка №{order_id}\n\n"
                f"Товар: {product['title']}\n"
                f"Цена: {product['price']} ₽\n"
                f"Покупатель: {user.full_name}\n"
                f"ID: {user.id}\n"
                f"Username: @{user.username or 'не указан'}",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(
                        text=f"✅ Подтвердить №{order_id}",
                        callback_data=f"confirm_order:{order_id}",
                        style="success"
                    )
                ]])
            )
        except Exception as error:
            print(f"Не удалось отправить уведомление админу: {error}")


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

    text = (
        "💼 Твой профиль\n\n"
        f"🆔 ID: {user_id}\n"
        f"📦 Заявок: {orders}\n"
        "💰 Баланс: не подключён"
    )

    await callback.message.answer(
        text,
        reply_markup=back_menu()
    )


# =========================
# ПОПОЛНЕНИЕ БАЛАНСА
# =========================

@dp.callback_query(F.data == "balance")
async def balance(callback: CallbackQuery):
    await callback.answer()

    await callback.message.answer(
        "➕ Пополнение баланса\n\n"
        "Платёжная система пока не подключена.\n"
        "Сейчас можно только оформить заявку на товар.",
        reply_markup=back_menu()
    )


# =========================
# ПОМОЩЬ И ДОКУМЕНТЫ
# =========================

@dp.callback_query(F.data == "help")
async def help_page(callback: CallbackQuery):
    await callback.answer()

    await callback.message.answer(
        "ℹ️ Помощь\n\n"
        "По вопросам заказов обращайся к администратору магазина.",
        reply_markup=back_menu()
    )


@dp.callback_query(F.data == "privacy")
async def privacy(callback: CallbackQuery):
    await callback.answer()

    await callback.message.answer(
        get_document("privacy"),
        reply_markup=back_menu()
    )


@dp.callback_query(F.data == "rules")
async def rules(callback: CallbackQuery):
    await callback.answer()

    await callback.message.answer(
        get_document("rules"),
        reply_markup=back_menu()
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
    parts = full.split("|")

    if len(parts) != 5:
        await message.answer(
            "Формат команды:\n\n"
            "/add категория | название | описание | цена | количество"
        )
        return

    try:
        category_name = parts[0].replace("/add", "").strip()
        title = parts[1].strip()
        price = int(parts[3].strip())
        stock = int(parts[4].strip())

        # описание вырезаем из исходного текста вместе с entities
        d_start = _u16len(parts[0]) + 1 + _u16len(parts[1]) + 1
        d_end = d_start + _u16len(parts[2])
        desc_raw, desc_ents = cut_text(
            full, message.entities, d_start, d_end
        )
        description, desc_ents = strip_text(desc_raw, desc_ents)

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

    error = validate_description(description, desc_ents)
    if error:
        await message.answer(f"⚠️ {error}")
        return

    with db() as con:
        insert_product(
            con, category_name, title, description, desc_ents, price, stock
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
# ЗАПУСК
# =========================

def acquire_polling_lock():
    try:
        import fcntl
        Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
        f = open(str(Path(DB_PATH).parent / "polling.lock"), "w")
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return f
    except BlockingIOError:
        return None
    except Exception:
        log.exception("Блокировка polling недоступна, продолжаю без неё")
        return object()


async def main():
    logging.basicConfig(level=logging.INFO)
    init_db()

    print("Gold Store запущен!")
    print(f"Баннер найден: {BANNER_PATH.is_file()}")
    print(f"ADMIN_ID задан: {ADMIN_ID != 0}")
    print(f"Канал для проверки: {CHANNEL_ID}")
    print(f"Чат для проверки: {CHAT_ID}")

    # Только один polling на токен: файловая блокировка на томе + сброс webhook.
    lock_file = acquire_polling_lock()
    if lock_file is None:
        log.error("Другой экземпляр бота уже держит блокировку, выхожу.")
        return

    await bot.delete_webhook(drop_pending_updates=False)
    log.info("Polling запущен (pid=%s)", os.getpid())

    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
