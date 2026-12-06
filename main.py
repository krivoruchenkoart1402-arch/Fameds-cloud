import asyncio
import os
import sqlite3
from datetime import datetime
from pathlib import Path

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.types import Message, CallbackQuery, ReplyKeyboardMarkup, KeyboardButton, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.utils.keyboard import InlineKeyboardBuilder

TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
DB_PATH = os.getenv("DB_PATH", "fameds_store.db")
if not TOKEN:
    raise RuntimeError("Set BOT_TOKEN environment variable")

bot = Bot(TOKEN)
dp = Dispatcher()

def db():
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    return con

def init_db():
    with db() as con:
        con.execute("""CREATE TABLE IF NOT EXISTS products (
            id INTEGER PRIMARY KEY AUTOINCREMENT, category TEXT NOT NULL,
            title TEXT NOT NULL, description TEXT NOT NULL,
            price INTEGER NOT NULL, stock INTEGER NOT NULL DEFAULT 0,
            active INTEGER NOT NULL DEFAULT 1)""")
        con.execute("""CREATE TABLE IF NOT EXISTS orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
            username TEXT, product_id INTEGER NOT NULL, total INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'new', created_at TEXT NOT NULL)""")
        if con.execute("SELECT COUNT(*) FROM products").fetchone()[0] == 0:
            con.executemany("""INSERT INTO products(category,title,description,price,stock)
                VALUES(?,?,?,?,?)""", [
                ("Цифровые материалы", "Набор шаблонов", "Оригинальные шаблоны для личного использования.", 149, 20),
                ("Цифровые материалы", "Учебный чек-лист", "Собственный PDF-чек-лист для планирования задач.", 99, 30)
            ])

def admin(uid):
    return ADMIN_ID != 0 and uid == ADMIN_ID

def main_menu():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🛒 Магазин", callback_data="shop", style="success")],
        [InlineKeyboardButton(text="➕ Пополнить баланс", callback_data="topup", style="success")],
        [
            InlineKeyboardButton(text="💼 Профиль", callback_data="profile", style="primary"),
            InlineKeyboardButton(text="ℹ️ Помощь", callback_data="help", style="primary")
        ],
        [InlineKeyboardButton(text="🛡 Политика конфиденциальности", callback_data="privacy", style="primary")],
        [InlineKeyboardButton(text="📚 Пользовательское соглашение", callback_data="terms", style="primary")]
    ])

def categories_kb():
    with db() as con:
        rows = con.execute("SELECT DISTINCT category FROM products WHERE active=1 ORDER BY category").fetchall()
    b = InlineKeyboardBuilder()
    for r in rows:
        b.button(text=r["category"], callback_data="cat:"+r["category"])
    b.button(text="↩️ Главное меню", callback_data="home")
    b.adjust(1)
    return b.as_markup()

def products_kb(cat):
    with db() as con:
        rows = con.execute("SELECT id,title,price,stock FROM products WHERE active=1 AND category=? ORDER BY id DESC",(cat,)).fetchall()
    b = InlineKeyboardBuilder()
    for r in rows:
        b.button(text=f'{r["title"]} · {r["price"]} ₽ · {"есть" if r["stock"] else "нет"}', callback_data=f'product:{r["id"]}')
    b.button(text="↩️ К категориям", callback_data="catalog")
    b.adjust(1)
    return b.as_markup()

@dp.message(CommandStart())
async def start(m: Message):
    text = (f"👋 Привет, {m.from_user.first_name or 'покупатель'}!\n\n"
            "✨ Добро пожаловать в Gold Store!\n\n"
            "🛍 Здесь вы найдёте цифровые товары и подробные описания.\n\n"
            "Выберите действие ниже и ознакомьтесь с условиями перед оформлением заказа.")
    banner = Path("banner(0).png")
    if banner.is_file():
        await m.answer_photo(banner.read_bytes(), caption=text, reply_markup=main_menu())
    else:
        await m.answer(text, reply_markup=main_menu())

@dp.message(Command("myid"))
async def myid(m: Message):
    await m.answer(f"Ваш Telegram ID: {m.from_user.id}")

@dp.message(Command("admin"))
async def admin_help(m: Message):
    if not admin(m.from_user.id):
        return await m.answer("⛔ Доступ запрещён.")
    await m.answer("Админ-команды:\n/add Категория | Название | Описание | Цена | Остаток\n/orders — последние заказы")

@dp.message(Command("add"))
async def add(m: Message):
    if not admin(m.from_user.id):
        return await m.answer("⛔ Доступ запрещён.")
    p = [x.strip() for x in m.text.partition(" ")[2].split("|")]
    if len(p) != 5:
        return await m.answer("Формат: /add Категория | Название | Описание | Цена | Остаток")
    try:
        price, stock = int(p[3]), int(p[4])
        if price < 0 or stock < 0: raise ValueError
    except ValueError:
        return await m.answer("Цена и остаток должны быть числами от 0.")
    with db() as con:
        con.execute("INSERT INTO products(category,title,description,price,stock) VALUES(?,?,?,?,?)",(p[0],p[1],p[2],price,stock))
    await m.answer(f"✅ Добавлен товар: {p[1]}")

@dp.message(Command("orders"))
async def orders(m: Message):
    if not admin(m.from_user.id):
        return await m.answer("⛔ Доступ запрещён.")
    with db() as con:
        rows = con.execute("SELECT id,user_id,product_id,total,status FROM orders ORDER BY id DESC LIMIT 15").fetchall()
    if not rows:
        return await m.answer("Заказов пока нет.")
    await m.answer("\n".join([f'#{r["id"]} · товар {r["product_id"]} · {r["total"]} ₽ · {r["status"]} · user {r["user_id"]}' for r in rows]))

@dp.callback_query(F.data == "shop")
async def shop(c: CallbackQuery):
    await c.message.edit_text("🛍 Магазин Gold Store\\nВыберите категорию:", reply_markup=categories_kb())
    await c.answer()

@dp.callback_query(F.data == "topup")
async def topup(c: CallbackQuery):
    await c.answer()
    await c.message.answer("💳 Пополнение пока не подключено. Оно будет добавлено после настройки платёжного провайдера и проверки условий.", reply_markup=main_menu())

@dp.callback_query(F.data == "profile")
async def profile(c: CallbackQuery):
    with db() as con:
        count = con.execute("SELECT COUNT(*) FROM orders WHERE user_id=?",(c.from_user.id,)).fetchone()[0]
    await c.answer()
    await c.message.answer(f"💼 Ваш профиль\\nTelegram ID: {c.from_user.id}\\nЗаказов: {count}", reply_markup=main_menu())

@dp.callback_query(F.data == "help")
async def help_msg(c: CallbackQuery):
    await c.answer()
    await c.message.answer("ℹ️ По вопросам заказа напишите администратору магазина. Не отправляйте пароли и коды подтверждения.", reply_markup=main_menu())

@dp.callback_query(F.data == "privacy")
async def privacy(c: CallbackQuery):
    await c.answer()
    await c.message.answer("🛡 Здесь разместите проверенную политику конфиденциальности: какие данные собираются, зачем и как связаться с ответственным лицом.", reply_markup=main_menu())

@dp.callback_query(F.data == "terms")
async def terms(c: CallbackQuery):
    await c.answer()
    await c.message.answer("📚 Здесь разместите проверенные условия покупки, оплаты, доставки цифрового товара и возвратов.", reply_markup=main_menu())

@dp.callback_query(F.data == "home")
async def home(c: CallbackQuery):
    await c.message.answer("👋 Добро пожаловать в Gold Store!\\n\\nВыберите действие ниже:", reply_markup=main_menu())
    await c.answer()

@dp.callback_query(F.data == "catalog")
async def catalog(c: CallbackQuery):
    await c.message.edit_text("🛍 Каталог товаров\nВыберите категорию:", reply_markup=categories_kb())
    await c.answer()

@dp.callback_query(F.data.startswith("cat:"))
async def category(c: CallbackQuery):
    cat = c.data[4:]
    await c.message.edit_text(f"📂 {cat}\n\nВыберите товар:", reply_markup=products_kb(cat))
    await c.answer()

@dp.callback_query(F.data.startswith("product:"))
async def product(c: CallbackQuery):
    pid = int(c.data.split(":")[1])
    with db() as con:
        r = con.execute("SELECT * FROM products WHERE id=? AND active=1",(pid,)).fetchone()
    if not r:
        return await c.answer("Товар не найден", show_alert=True)
    text = f'🔍 {r["title"]}\n\n📝 Описание:\n{r["description"]}\n\n💰 Цена: {r["price"]} ₽\n📦 В наличии: {r["stock"]} шт.'
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🛒 Оформить заказ", callback_data=f"buy:{pid}")],
        [InlineKeyboardButton(text="↩️ В каталог", callback_data="catalog")]
    ])
    await c.message.edit_text(text, reply_markup=kb)
    await c.answer()

@dp.callback_query(F.data.startswith("buy:"))
async def buy(c: CallbackQuery):
    pid = int(c.data.split(":")[1])
    with db() as con:
        r = con.execute("SELECT * FROM products WHERE id=? AND active=1",(pid,)).fetchone()
        if not r or r["stock"] < 1:
            return await c.answer("Товар закончился или недоступен", show_alert=True)
        cur = con.execute("INSERT INTO orders(user_id,username,product_id,total,status,created_at) VALUES(?,?,?,?,?,?)",
            (c.from_user.id,c.from_user.username,pid,r["price"],"new",datetime.utcnow().isoformat()))
        oid = cur.lastrowid
    await c.message.answer(f'✅ Заявка #{oid} создана.\nТовар: {r["title"]}\nСумма: {r["price"]} ₽\n\nЭто заявка, а не подтверждение оплаты. Администратор проверит наличие и свяжется с вами.')
    if ADMIN_ID:
        try:
            await bot.send_message(ADMIN_ID, f'🆕 Заказ #{oid}\nПокупатель: {c.from_user.id}\nТовар: {r["title"]}\nСумма: {r["price"]} ₽')
        except Exception:
            pass
    await c.answer("Заявка создана")

async def main():
    init_db()
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
