import os
import sqlite3
from functools import wraps
from datetime import datetime
from flask import Flask, request, redirect, url_for, session, flash, render_template_string, g
from werkzeug.security import generate_password_hash, check_password_hash

# Fameds Cloud — single-file starter version
# All HTML/CSS/JS is embedded here so only app.py is needed.

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "change-this-secret-before-public-launch")
DATABASE = os.environ.get("DATABASE_PATH", "fameds_cloud.db")


def db():
    if "db" not in g:
        g.db = sqlite3.connect(DATABASE)
        g.db.row_factory = sqlite3.Row
    return g.db


@app.teardown_appcontext
def close_db(_error=None):
    connection = g.pop("db", None)
    if connection is not None:
        connection.close()


def init_db():
    connection = sqlite3.connect(DATABASE)
    connection.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
    """)
    connection.execute("""
        CREATE TABLE IF NOT EXISTS saved_templates (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            title TEXT NOT NULL,
            body TEXT NOT NULL,
            created_at TEXT NOT NULL,
            FOREIGN KEY(user_id) REFERENCES users(id)
        )
    """)
    connection.commit()
    connection.close()


init_db()


def current_user():
    user_id = session.get("user_id")
    if not user_id:
        return None
    return db().execute("SELECT id, username FROM users WHERE id = ?", (user_id,)).fetchone()


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not current_user():
            flash("Сначала войдите в аккаунт.")
            return redirect(url_for("login"))
        return view(*args, **kwargs)
    return wrapped


BASE = """
<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{{ title }} — Fameds Cloud</title>
<style>
:root{--bg:#07111f;--panel:#0d1b2e;--panel2:#10243b;--line:#1d3c5d;--blue:#36a9ff;--cyan:#67ddff;--text:#eef7ff;--muted:#9bb2c9}
*{box-sizing:border-box}body{margin:0;background:radial-gradient(circle at 15% 0%,#102d4b 0,transparent 35%),var(--bg);color:var(--text);font:15px Arial,sans-serif}
a{color:var(--cyan);text-decoration:none}.wrap{max-width:1080px;margin:auto;padding:22px}
nav{display:flex;justify-content:space-between;align-items:center;gap:14px;padding:12px 0 24px;flex-wrap:wrap}
.logo{font-size:22px;font-weight:800;letter-spacing:.3px}.logo span{color:var(--blue)}
.navlinks{display:flex;gap:16px;align-items:center;flex-wrap:wrap}.muted{color:var(--muted)}
.hero{padding:52px 0 38px;max-width:760px}.eyebrow{color:var(--cyan);font-weight:700;letter-spacing:2px;text-transform:uppercase;font-size:12px}
h1{font-size:clamp(34px,6vw,58px);line-height:1.04;margin:14px 0}h2{margin-top:0}p{line-height:1.6;color:var(--muted)}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(230px,1fr));gap:16px;margin:22px 0}
.card{background:linear-gradient(145deg,var(--panel2),var(--panel));border:1px solid var(--line);border-radius:18px;padding:22px;box-shadow:0 12px 35px #0002}
.card h3{margin:0 0 10px}.btn,button{display:inline-block;background:linear-gradient(90deg,#1688ed,#36baff);color:white;border:0;border-radius:11px;padding:12px 17px;font-weight:700;cursor:pointer;font-size:14px}
.btn.secondary{background:#17334f;border:1px solid var(--line)}.btnrow{display:flex;gap:10px;flex-wrap:wrap;margin-top:18px}
input,textarea,select{width:100%;padding:13px;border-radius:10px;border:1px solid var(--line);background:#071526;color:var(--text);margin:7px 0 15px;font:inherit}
textarea{min-height:130px;resize:vertical}label{font-weight:700;font-size:13px}
.formbox{max-width:480px;margin:32px auto}.result{white-space:pre-wrap;background:#071526;border:1px solid var(--line);padding:16px;border-radius:12px;margin-top:16px}
.flash{background:#17334f;border:1px solid #2e6591;padding:12px;border-radius:10px;margin:10px 0}
.stat{font-size:28px;font-weight:800;color:var(--cyan)}footer{border-top:1px solid var(--line);margin-top:55px;padding:22px 0;color:var(--muted);font-size:13px}
.small{font-size:12px;color:var(--muted)}.topline{display:flex;justify-content:space-between;gap:12px;align-items:center;flex-wrap:wrap}
@media(max-width:600px){.wrap{padding:16px}.hero{padding:30px 0}.navlinks{gap:10px}}
</style>
</head>
<body><div class="wrap">
<nav><a class="logo" href="{{ url_for('home') }}">FAMEDS <span>CLOUD</span></a>
<div class="navlinks">
<a href="{{ url_for('home') }}">Главная</a>
{% if user %}<a href="{{ url_for('dashboard') }}">Кабинет</a><a href="{{ url_for('saved') }}">Шаблоны</a><a href="{{ url_for('pricing') }}">PRO</a><a href="{{ url_for('logout') }}">Выйти</a>
{% else %}<a href="{{ url_for('login') }}">Войти</a><a class="btn" href="{{ url_for('register') }}">Создать аккаунт</a>{% endif %}
</div></nav>
{% with messages = get_flashed_messages() %}{% for message in messages %}<div class="flash">{{ message }}</div>{% endfor %}{% endwith %}
{{ content|safe }}
<footer>Fameds Cloud · Инструменты для цифровых продавцов<br><span class="small">Бета-версия. Не вводите платёжные данные и не используйте один пароль с другими сервисами.</span></footer>
</div></body></html>
"""


def page(title, content):
    return render_template_string(BASE, title=title, content=content, user=current_user())


@app.route("/")
def home():
    content = """
    <section class="hero"><div class="eyebrow">Seller workspace</div>
    <h1>Работай проще.<br><span style="color:#54c7ff">Продавай умнее.</span></h1>
    <p>Fameds Cloud — набор простых инструментов для цифровых продавцов: описания товаров, ответы покупателям, расчёт прибыли и сохранение шаблонов.</p>
    <div class="btnrow"><a class="btn" href="/register">Начать бесплатно</a><a class="btn secondary" href="/login">У меня есть аккаунт</a></div></section>
    <div class="grid">
      <div class="card"><h3>✍️ Генератор описаний</h3><p>Создавай аккуратные карточки товаров по нескольким параметрам.</p></div>
      <div class="card"><h3>💬 Ответы покупателям</h3><p>Готовые вежливые ответы для частых ситуаций.</p></div>
      <div class="card"><h3>🧮 Калькулятор прибыли</h3><p>Учитывай себестоимость, цену продажи и комиссию площадки.</p></div>
      <div class="card"><h3>📁 Свои шаблоны</h3><p>Сохраняй часто используемые тексты в личном кабинете.</p></div>
    </div>"""
    return page("Главная", content)


@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        if len(username) < 3 or len(username) > 24:
            flash("Логин должен содержать от 3 до 24 символов.")
        elif len(password) < 8:
            flash("Пароль должен содержать минимум 8 символов.")
        else:
            try:
                cur = db().execute(
                    "INSERT INTO users(username,password_hash,created_at) VALUES(?,?,?)",
                    (username, generate_password_hash(password), datetime.utcnow().isoformat())
                )
                db().commit()
                session["user_id"] = cur.lastrowid
                return redirect(url_for("dashboard"))
            except sqlite3.IntegrityError:
                flash("Такой логин уже занят.")
    content = """
    <div class="card formbox"><h2>Создать аккаунт</h2><form method="post">
    <label>Логин</label><input name="username" minlength="3" maxlength="24" required autocomplete="username">
    <label>Пароль</label><input type="password" name="password" minlength="8" required autocomplete="new-password">
    <button>Зарегистрироваться</button></form><p>Уже есть аккаунт? <a href="/login">Войти</a></p></div>"""
    return page("Регистрация", content)


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        user = db().execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
        if user and check_password_hash(user["password_hash"], password):
            session.clear()
            session["user_id"] = user["id"]
            return redirect(url_for("dashboard"))
        flash("Неверный логин или пароль.")
    content = """
    <div class="card formbox"><h2>Вход</h2><form method="post">
    <label>Логин</label><input name="username" required autocomplete="username">
    <label>Пароль</label><input type="password" name="password" required autocomplete="current-password">
    <button>Войти</button></form><p>Нет аккаунта? <a href="/register">Зарегистрироваться</a></p></div>"""
    return page("Вход", content)


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("home"))


@app.route("/dashboard")
@login_required
def dashboard():
    user = current_user()
    count = db().execute("SELECT COUNT(*) AS n FROM saved_templates WHERE user_id=?", (user["id"],)).fetchone()["n"]
    content = f"""
    <div class="topline"><div><div class="eyebrow">Личный кабинет</div><h1 style="font-size:38px">Привет, {user['username']}!</h1><p>Выбери инструмент для работы.</p></div>
    <div class="card"><div class="stat">{count}</div><div class="small">сохранённых шаблонов</div></div></div>
    <div class="grid">
      <a class="card" href="/tool/description"><h3>✍️ Генератор описаний</h3><p>Собери описание товара за минуту.</p></a>
      <a class="card" href="/tool/reply"><h3>💬 Ответ покупателю</h3><p>Подготовь ответ на частый вопрос.</p></a>
      <a class="card" href="/tool/calculator"><h3>🧮 Калькулятор прибыли</h3><p>Посчитай примерную прибыль с продажи.</p></a>
      <a class="card" href="/saved"><h3>📁 Мои шаблоны</h3><p>Открывай и используй сохранённые тексты.</p></a>
    </div>"""
    return page("Кабинет", content)


@app.route("/tool/<tool_name>", methods=["GET", "POST"])
@login_required
def tool(tool_name):
    result = ""
    if tool_name == "description":
        if request.method == "POST":
            name = request.form.get("name", "").strip()
            details = request.form.get("details", "").strip()
            delivery = request.form.get("delivery", "После оплаты")
            result = f"🔍 {name}\\n\\n📝 Описание:\\n{details}\\n\\n⚡ Получение: {delivery}\\n💬 Если возникнут вопросы — напишите продавцу."
        form = """<label>Название товара</label><input name="name" required placeholder="Например, цифровой товар">
        <label>Что входит в покупку</label><textarea name="details" required placeholder="Опиши товар, условия и важные детали"></textarea>
        <label>Получение товара</label><select name="delivery"><option>После оплаты</option><option>Вручную продавцом</option><option>По инструкции</option></select>"""
        title = "Генератор описаний"
    elif tool_name == "reply":
        if request.method == "POST":
            situation = request.form.get("situation", "Спасибо за покупку")
            extra = request.form.get("extra", "").strip()
            presets = {
                "Спасибо за покупку": "Здравствуйте! Спасибо за покупку. Если появятся вопросы — напишите, постараюсь помочь.",
                "Инструкция по получению": "Здравствуйте! Для получения товара следуйте инструкции в описании заказа. Если что-то не получится, напишите сюда.",
                "Ответ на вопрос": "Здравствуйте! Спасибо за вопрос. Сейчас уточню информацию и отвечу вам.",
                "Задержка заказа": "Здравствуйте! Извините за ожидание. Проверяю ваш заказ и сообщу, как только появится обновление."
            }
            result = presets.get(situation, presets["Спасибо за покупку"])
            if extra:
                result += "\\n\\nДополнительно: " + extra
        form = """<label>Ситуация</label><select name="situation"><option>Спасибо за покупку</option><option>Инструкция по получению</option><option>Ответ на вопрос</option><option>Задержка заказа</option></select>
        <label>Дополнительная информация (необязательно)</label><textarea name="extra" placeholder="Например, номер заказа или уточнение"></textarea>"""
        title = "Ответ покупателю"
    elif tool_name == "calculator":
        if request.method == "POST":
            try:
                price = max(0, float(request.form.get("price", "0")))
                cost = max(0, float(request.form.get("cost", "0")))
                fee = min(100, max(0, float(request.form.get("fee", "0"))))
                commission = price * fee / 100
                profit = price - cost - commission
                result = f"Цена продажи: {price:.2f} ₽\\nСебестоимость: {cost:.2f} ₽\\nКомиссия ({fee:g}%): {commission:.2f} ₽\\n\\nПримерная прибыль: {profit:.2f} ₽"
            except ValueError:
                result = "Проверь введённые числа."
        form = """<label>Цена продажи, ₽</label><input name="price" type="number" min="0" step="0.01" required>
        <label>Себестоимость, ₽</label><input name="cost" type="number" min="0" step="0.01" required>
        <label>Комиссия площадки, %</label><input name="fee" type="number" min="0" max="100" step="0.1" value="0" required>"""
        title = "Калькулятор прибыли"
    else:
        return redirect(url_for("dashboard"))

    content = f"""
    <div class="card"><div class="eyebrow">Инструмент</div><h1 style="font-size:38px">{title}</h1>
    <form method="post">{form}<button>Сгенерировать</button></form>
    {('<div class="result" id="result">'+result.replace('&','&amp;').replace('<','&lt;').replace('>','&gt;')+'</div><div class="btnrow"><button type="button" onclick="saveResult()">Сохранить шаблон</button><button type="button" class="btn secondary" onclick="copyResult()">Копировать</button></div><script>function copyResult(){navigator.clipboard.writeText(document.getElementById("result").innerText).then(()=>alert("Скопировано"))}function saveResult(){let t=prompt("Название шаблона");if(t){let f=document.createElement("form");f.method="post";f.action="/save";let a=document.createElement("input");a.name="title";a.value=t;let b=document.createElement("textarea");b.name="body";b.value=document.getElementById("result").innerText;f.append(a,b);document.body.append(f);f.submit()}}</script>') if result else ''}
    </div>"""
    return page(title, content)


@app.route("/save", methods=["POST"])
@login_required
def save():
    title = request.form.get("title", "").strip()[:80]
    body = request.form.get("body", "").strip()[:10000]
    if title and body:
        user = current_user()
        db().execute("INSERT INTO saved_templates(user_id,title,body,created_at) VALUES(?,?,?,?)",
                     (user["id"], title, body, datetime.utcnow().isoformat()))
        db().commit()
        flash("Шаблон сохранён.")
    return redirect(url_for("saved"))


@app.route("/saved")
@login_required
def saved():
    user = current_user()
    items = db().execute("SELECT * FROM saved_templates WHERE user_id=? ORDER BY id DESC", (user["id"],)).fetchall()
    cards = ""
    for item in items:
        safe_title = str(item["title"]).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        safe_body = str(item["body"]).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        cards += f"""<div class="card"><h3>{safe_title}</h3><div class="result">{safe_body}</div><form method="post" action="/delete/{item['id']}" onsubmit="return confirm('Удалить шаблон?')"><button class="btn secondary">Удалить</button></form></div>"""
    if not cards:
        cards = '<div class="card"><p>Пока нет сохранённых шаблонов. Создай текст в одном из инструментов и нажми «Сохранить шаблон».</p></div>'
    return page("Мои шаблоны", '<div class="eyebrow">Библиотека</div><h1 style="font-size:38px">Мои шаблоны</h1><div class="grid">' + cards + '</div>')


@app.route("/delete/<int:item_id>", methods=["POST"])
@login_required
def delete(item_id):
    user = current_user()
    db().execute("DELETE FROM saved_templates WHERE id=? AND user_id=?", (item_id, user["id"]))
    db().commit()
    return redirect(url_for("saved"))


@app.route("/pricing")
def pricing():
    content = """<div class="hero"><div class="eyebrow">Тарифы</div><h1>Fameds Cloud PRO</h1>
    <p>Пока доступна бесплатная бета-версия. Оплата и автоматические подписки ещё не подключены.</p></div>
    <div class="grid"><div class="card"><h2>FREE</h2><div class="stat">0 ₽</div><p>Базовые инструменты для тестирования сервиса.</p><span class="btn secondary">Текущий тариф</span></div>
    <div class="card"><h2>PRO</h2><div class="stat">Скоро</div><p>Дополнительные возможности появятся после проверки спроса и настройки сервиса.</p><span class="btn secondary">Скоро</span></div></div>"""
    return page("Тарифы", content)


@app.errorhandler(404)
def not_found(_error):
    return page("Страница не найдена", '<div class="card"><h2>Страница не найдена</h2><a class="btn" href="/">На главную</a></div>'), 404


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
