import asyncio
import logging
import os
import sqlite3
from datetime import datetime
from pathlib import Path

from aiogram import Bot, Dispatcher, F, BaseMiddleware
from aiogram.filters import Command, CommandStart
from aiogram.types import (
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

bot = Bot(TOKEN)
dp = Dispatcher()

admin_document_states = {}
product_add_states = {}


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


class LoggingMiddleware(BaseMiddleware):
    """Логирует входящие сообщения и текущее состояние администратора."""

    async def __call__(self, handler, event, data):
        user = data.get("event_from_user")

        if user is not None and isinstance(event, Message):
            text = event.text or event.caption or ""
            state = product_add_states.get(user.id)
            log.info(
                "MSG user=%s admin=%s type=%s text=%r add_state=%s doc_state=%s",
                user.id,
                is_admin(user.id),
                event.content_type,
                text[:200],
                state,
                admin_document_states.get(user.id),
            )
        elif user is not None and isinstance(event, CallbackQuery):
            log.info("CALLBACK user=%s data=%r", user.id, event.data)

        try:
            return await handler(event, data)
        except Exception:
            log.exception("Ошибка в обработчике")
            target = event if isinstance(event, Message) else getattr(event, "message", None)
            if target is not None:
                try:
                    await target.answer(
                        "⚠️ Произошла ошибка при обработке. "
                        "Попробуй ещё раз или отправь /cancel."
                    )
                except Exception:
                    log.exception("Не удалось отправить сообщение об ошибке")
            if isinstance(event, CallbackQuery):
                try:
                    await event.answer("⚠️ Ошибка, попробуй ещё раз.", show_alert=True)
                except Exception:
                    pass


dp.message.outer_middleware(LoggingMiddleware())
dp.callback_query.outer_middleware(LoggingMiddleware())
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

    product_add_states[callback.from_user.id] = {
        "step": "category"
    }

    await callback.message.answer(
        "➕ Добавление товара\n\n"
        "Шаг 1/5. Отправь категорию товара.\n\n"
        "Для отмены отправь /cancel"
    )


PASS_THROUGH_COMMANDS = ("/start", "/admin", "/myid", "/add", "/orders")


def in_product_add(message: Message) -> bool:
    """Админ сейчас добавляет товар, и сообщение не служебная команда."""
    if message.from_user is None:
        return False
    if message.from_user.id not in product_add_states:
        return False
    if not is_admin(message.from_user.id):
        return False
    text = (message.text or "").strip()
    command = text.split()[0].split("@")[0].lower() if text else ""
    return command not in PASS_THROUGH_COMMANDS


@dp.message(in_product_add)
async def product_add_flow(message: Message):
    # Зарегистрирован раньше остальных текстовых обработчиков и принимает
    # любое сообщение админа во время добавления товара (в т.ч. не текст).
    try:
        handled = await process_product_add(message)
    except Exception:
        log.exception("Ошибка на шаге добавления товара")
        await message.answer(
            "⚠️ Не удалось обработать этот шаг. Попробуй ещё раз "
            "или отправь /cancel, чтобы начать заново."
        )
        return

    if not handled:
        await message.answer("⚠️ Не удалось обработать сообщение.")


async def process_product_add(message: Message):
    user_id = message.from_user.id
    state = product_add_states.get(user_id)

    if not state:
        return False

    value = (message.text or "").strip()
    log.info("Шаг добавления товара: user=%s step=%s", user_id, state.get("step"))

    if value == "/cancel":
        product_add_states.pop(user_id, None)
        admin_document_states.pop(user_id, None)
        await message.answer("❌ Добавление товара отменено.")
        return True

    if not value:
        await message.answer(
            "⚠️ Отправь ответ обычным текстовым сообщением "
            "(не фото, не файл и не стикер)."
        )
        return True

    step = state["step"]

    if step == "category":
        state["category"] = value
        state["step"] = "title"

        await message.answer(
            "Шаг 2/5.\n\n"
            "Отправь название товара:"
        )

    elif step == "title":
        state["title"] = value
        state["step"] = "description"

        await message.answer(
            "Шаг 3/5.\n\n"
            "Отправь описание товара:"
        )

    elif step == "description":
        state["description"] = value
        state["step"] = "price"
        log.info("Описание получено, жду цену: user=%s", user_id)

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
            con.execute("""
                INSERT INTO products (
                    category,
                    title,
                    description,
                    price,
                    stock
                )
                VALUES (?, ?, ?, ?, ?)
            """, (
                state["category"],
                state["title"],
                state["description"],
                state["price"],
                stock
            ))

        product_add_states.pop(user_id, None)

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

    if message.from_user.id in product_add_states:
        product_add_states.pop(message.from_user.id, None)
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

    # Сначала проверяем, идёт ли добавление товара.
    if await process_product_add(message):
        return

    # Затем проверяем редактирование документов.
    document_name = admin_document_states.get(user_id)

    if not document_name:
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

    text = (
        f"📦 {product['title']}\n\n"
        f"{product['description']}\n\n"
        f"💰 Цена: {product['price']} ₽\n"
        f"📊 Наличие: {product['stock']}\n"
        f"🔥 Продано: {product['sold']}"
    )

    await callback.message.answer(
        text,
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

    parts = message.text.split("|")

    if len(parts) != 5:
        await message.answer(
            "Формат команды:\n\n"
            "/add категория | название | описание | цена | количество"
        )
        return

    try:
        category_name = parts[0].replace("/add", "").strip()
        title = parts[1].strip()
        description = parts[2].strip()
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

    with db() as con:
        con.execute("""
            INSERT INTO products (
                category,
                title,
                description,
                price,
                stock
            )
            VALUES (?, ?, ?, ?, ?)
        """, (
            category_name,
            title,
            description,
            price,
            stock
        ))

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

async def main():
    init_db()

    print("Gold Store запущен!")
    print(f"Баннер найден: {BANNER_PATH.is_file()}")
    print(f"ADMIN_ID задан: {ADMIN_ID != 0}")
    print(f"Канал для проверки: {CHANNEL_ID}")
    print(f"Чат для проверки: {CHAT_ID}")

    me = await bot.get_me()
    log.info("Бот @%s запущен, ADMIN_ID задан: %s", me.username, ADMIN_ID != 0)

    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
