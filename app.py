import os
import sqlite3
import secrets
from functools import wraps
from datetime import datetime
from flask import Flask, render_template, request, redirect, url_for, session, flash, g
from werkzeug.security import generate_password_hash, check_password_hash

BASE_DIR = os.path.abspath(os.path.dirname(__file__))
DATABASE = os.path.join(BASE_DIR, "fameds.db")

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY") or secrets.token_hex(32)
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("COOKIE_SECURE", "0") == "1",
)

def db():
    if "db" not in g:
        g.db = sqlite3.connect(DATABASE)
        g.db.row_factory = sqlite3.Row
    return g.db

@app.teardown_appcontext
def close_db(error=None):
    connection = g.pop("db", None)
    if connection is not None:
        connection.close()

def init_db():
    connection = sqlite3.connect(DATABASE)
    connection.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            email TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT 'user',
            plan TEXT NOT NULL DEFAULT 'free',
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

    admin_email = os.environ.get("ADMIN_EMAIL", "").strip().lower()
    admin_password = os.environ.get("ADMIN_PASSWORD", "")
    if admin_email and admin_password:
        existing = connection.execute("SELECT id FROM users WHERE email = ?", (admin_email,)).fetchone()
        if not existing:
            connection.execute(
                "INSERT INTO users (email, password_hash, role, plan, created_at) VALUES (?, ?, 'admin', 'pro', ?)",
                (admin_email, generate_password_hash(admin_password), datetime.utcnow().isoformat())
            )
        else:
            connection.execute("UPDATE users SET role='admin' WHERE email=?", (admin_email,))
        connection.commit()
    connection.close()

init_db()

@app.before_request
def load_user():
    g.user = None
    if session.get("user_id"):
        g.user = db().execute("SELECT id, email, role, plan FROM users WHERE id=?", (session["user_id"],)).fetchone()

def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not g.user:
            flash("Сначала войдите в аккаунт.", "warning")
            return redirect(url_for("login"))
        return view(*args, **kwargs)
    return wrapped

def admin_required(view):
    @wraps(view)
    @login_required
    def wrapped(*args, **kwargs):
        if g.user["role"] != "admin":
            flash("Доступ только для администратора.", "danger")
            return redirect(url_for("dashboard"))
        return view(*args, **kwargs)
    return wrapped

@app.route("/")
def index():
    return render_template("index.html")

@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        if len(email) > 254 or "@" not in email:
            flash("Укажи корректный email.", "danger")
        elif len(password) < 8:
            flash("Пароль должен содержать минимум 8 символов.", "danger")
        else:
            try:
                cur = db().execute(
                    "INSERT INTO users (email, password_hash, created_at) VALUES (?, ?, ?)",
                    (email, generate_password_hash(password), datetime.utcnow().isoformat())
                )
                db().commit()
                session.clear()
                session["user_id"] = cur.lastrowid
                return redirect(url_for("dashboard"))
            except sqlite3.IntegrityError:
                flash("Аккаунт с таким email уже существует.", "danger")
    return render_template("auth.html", mode="register")

@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        user = db().execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
        if user and check_password_hash(user["password_hash"], password):
            session.clear()
            session["user_id"] = user["id"]
            return redirect(url_for("dashboard"))
        flash("Неверный email или пароль.", "danger")
    return render_template("auth.html", mode="login")

@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("index"))

@app.route("/dashboard")
@login_required
def dashboard():
    saved_count = db().execute("SELECT COUNT(*) AS n FROM saved_templates WHERE user_id=?", (g.user["id"],)).fetchone()["n"]
    return render_template("dashboard.html", saved_count=saved_count)

@app.route("/tools/descriptions", methods=["GET", "POST"])
@login_required
def descriptions():
    result = ""
    if request.method == "POST":
        name = request.form.get("name", "").strip()[:100]
        details = request.form.get("details", "").strip()[:800]
        tone = request.form.get("tone", "нейтральный")
        if name:
            tone_text = {
                "деловой": "Чёткое и деловое описание без лишних обещаний.",
                "дружелюбный": "Дружелюбное и понятное описание для покупателя.",
                "краткий": "Краткое описание с акцентом на главное."
            }.get(tone, "Понятное описание товара.")
            result = f"{name}\n\n{tone_text}\n\n{details}\n\nПеред покупкой внимательно ознакомьтесь с условиями товара. Если остались вопросы — напишите продавцу."
    return render_template("tool.html", tool="descriptions", result=result)

@app.route("/tools/replies", methods=["GET", "POST"])
@login_required
def replies():
    result = ""
    if request.method == "POST":
        situation = request.form.get("situation", "Уточнение по заказу")
        extra = request.form.get("extra", "").strip()[:500]
        templates = {
            "Уточнение по заказу": "Здравствуйте! Спасибо за обращение. Уточните, пожалуйста, номер заказа и что именно нужно проверить.",
            "Покупатель задаёт вопрос": "Здравствуйте! Спасибо за интерес к товару. Напишите, пожалуйста, что именно хотите уточнить — я помогу разобраться.",
            "Проблема с заказом": "Здравствуйте! Сожалею, что возникла проблема. Давайте проверим ситуацию. Пришлите, пожалуйста, подробности и номер заказа.",
            "Благодарность за покупку": "Здравствуйте! Спасибо за покупку и обратную связь. Буду рад видеть вас снова!"
        }
        result = templates.get(situation, templates["Уточнение по заказу"])
        if extra:
            result += f"\n\nДополнительная информация: {extra}"
    return render_template("tool.html", tool="replies", result=result)

@app.route("/tools/profit", methods=["GET", "POST"])
@login_required
def profit():
    values = None
    if request.method == "POST":
        try:
            price = float(request.form.get("price", "0").replace(",", "."))
            cost = float(request.form.get("cost", "0").replace(",", "."))
            fee = float(request.form.get("fee", "0").replace(",", "."))
            if min(price, cost, fee) < 0 or fee > 100:
                raise ValueError
            commission = price * fee / 100
            values = {
                "price": round(price, 2),
                "commission": round(commission, 2),
                "profit": round(price - commission - cost, 2),
                "margin": round(((price - commission - cost) / price) * 100, 2) if price else 0
            }
        except ValueError:
            flash("Проверь числа: сумма и себестоимость не могут быть отрицательными, комиссия — от 0 до 100%.", "danger")
    return render_template("tool.html", tool="profit", values=values)

@app.route("/templates", methods=["GET", "POST"])
@login_required
def templates_page():
    if request.method == "POST":
        title = request.form.get("title", "").strip()[:80]
        body = request.form.get("body", "").strip()[:3000]
        if title and body:
            db().execute(
                "INSERT INTO saved_templates (user_id, title, body, created_at) VALUES (?, ?, ?, ?)",
                (g.user["id"], title, body, datetime.utcnow().isoformat())
            )
            db().commit()
            flash("Шаблон сохранён.", "success")
            return redirect(url_for("templates_page"))
        flash("Заполни название и текст шаблона.", "warning")
    items = db().execute(
        "SELECT id, title, body, created_at FROM saved_templates WHERE user_id=? ORDER BY id DESC",
        (g.user["id"],)
    ).fetchall()
    return render_template("templates.html", items=items)

@app.post("/templates/<int:item_id>/delete")
@login_required
def delete_template(item_id):
    db().execute("DELETE FROM saved_templates WHERE id=? AND user_id=?", (item_id, g.user["id"]))
    db().commit()
    flash("Шаблон удалён.", "success")
    return redirect(url_for("templates_page"))

@app.route("/pricing")
def pricing():
    return render_template("pricing.html")

@app.route("/admin")
@admin_required
def admin():
    users = db().execute("SELECT id, email, role, plan, created_at FROM users ORDER BY id DESC").fetchall()
    return render_template("admin.html", users=users)

@app.route("/health")
def health():
    return {"status": "ok"}

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=False)
