import asyncio
import os
import sqlite3
from datetime import datetime
from pathlib import Path

from aiogram import Bot, Dispatcher, F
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
DB_PATH = os.getenv("DB_PATH", str(BASE_DIR / "gold_store.db"))
BANNER_PATH = BASE_DIR / "banner.jpg"

try:
    ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
except ValueError:
    ADMIN_ID = 0

if not TOKEN:
    raise RuntimeError("Не задан BOT_TOKEN в переменных Railway")

bot = Bot(TOKEN)
dp = Dispatcher()


# =========================
# БАЗА ДАННЫХ
# =========================

def db():
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    return con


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


# =========================
# КЛАВИАТУРЫ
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
                callback_data="home"
            )
        ]
    ])


def categories_menu(categories):
    builder = InlineKeyboardBuilder()

    for category in categories:
        builder.button(
            text=f"📦 {category}",
            callback_data=f"cat:{category}"
        )

    builder.button(
        text="⬅️ Назад",
        callback_data="home"
    )

    builder.adjust(2)
    return builder.as_markup()


def products_menu(products, category):
    builder = InlineKeyboardBuilder()

    for product in products:
        builder.button(
            text=f"{product['title']} — {product['price']} ₽",
            callback_data=f"product:{product['id']}"
        )

    builder.button(
        text="⬅️ К категориям",
        callback_data="shop"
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
                callback_data="shop"
            )
        ]
    ])


# =========================
# ОТПРАВКА ГЛАВНОГО ЭКРАНА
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
# СТАРТ
# =========================

@dp.message(CommandStart())
async def start(message: Message):
    await send_home(message)


@dp.message(Command("myid"))
async def myid(message: Message):
    await message.answer(f"Твой Telegram ID: {message.from_user.id}")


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

    product_id = int(callback.data.split(":")[1])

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
        f"📊 Наличие: {product['stock']}"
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

    product_id = int(callback.data.split(":")[1])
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
                user_id, username, product_id,
                total, status, created_at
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
                f"Username: @{user.username or 'не указан'}"
            )
        except Exception:
            pass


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

    await callback.message.answer(text, reply_markup=back_menu())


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
        "🛡 Политика конфиденциальности\n\n"
        "Бот использует Telegram ID и имя пользователя "
        "для обработки заявок и связи с покупателями.\n\n"
        "Не отправляй боту пароли и другие секретные данные.",
        reply_markup=back_menu()
    )


@dp.callback_query(F.data == "rules")
async def rules(callback: CallbackQuery):
    await callback.answer()

    await callback.message.answer(
        "📚 Пользовательское соглашение\n\n"
        "Оформление заявки не означает автоматическую оплату "
        "или подтверждение заказа.\n\n"
        "Условия покупки необходимо согласовать с продавцом.",
        reply_markup=back_menu()
    )


# =========================
# АДМИН: ДОБАВЛЕНИЕ ТОВАРА
# =========================

@dp.message(Command("add"))
async def add_product(message: Message):
    if message.from_user.id != ADMIN_ID or ADMIN_ID == 0:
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

        if not category_name or not title or price < 0 or stock < 0:
            raise ValueError

    except ValueError:
        await message.answer("Проверь данные товара.")
        return

    with db() as con:
        con.execute("""
            INSERT INTO products (
                category, title, description, price, stock
            )
            VALUES (?, ?, ?, ?, ?)
        """, (category_name, title, description, price, stock))

    await message.answer("✅ Товар добавлен в каталог!")


# =========================
# АДМИН: ЗАЯВКИ
# =========================

@dp.message(Command("orders"))
async def orders_command(message: Message):
    if message.from_user.id != ADMIN_ID or ADMIN_ID == 0:
        await message.answer("⛔ Доступ запрещён.")
        return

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

    await message.answer(text)


# =========================
# ЗАПУСК
# =========================

async def main():
    init_db()
    print("Gold Store запущен!")
    print(f"Баннер найден: {BANNER_PATH.is_file()}")

    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
