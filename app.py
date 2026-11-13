import hashlib
import hmac
import math
import os
import re
import secrets
import sqlite3
import threading
import time
from functools import wraps

from flask import (Flask, render_template, request, redirect, url_for,
                   session, flash, jsonify, g, abort)
from werkzeug.security import generate_password_hash, check_password_hash

from prices import (get_prices, get_price, get_price_any, get_live_quote,
                    get_klines, SYMBOLS, INTERVALS)
from mailer import send_email, build_code_email
from strategies import STRATEGIES, run_backtest, BOT_FEE, MIN_TRADE
from scanner import get_scan, start_scanner, MIN_VOLUME_USD, SCAN_INTERVAL, MAX_DEEP

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY") or secrets.token_hex(32)
if not os.environ.get("SECRET_KEY"):
    print("WARNING: SECRET_KEY is not set. Using a temporary random key - "
          "logins and verification codes will not survive a restart. Set SECRET_KEY on the host.")

DATABASE = os.environ.get("DATABASE_PATH", "trader.db")
START_BALANCE = 10000.0

PIE_COLORS = ["#1d6bf3", "#16a34a", "#f0b90b", "#dc2626", "#a96bff", "#ff8a3d", "#2fd0d0"]

CODE_LIFETIME = 15 * 60     # a code works for 15 minutes
RESEND_COOLDOWN = 60        # seconds between new codes
MAX_ATTEMPTS = 5            # wrong guesses allowed per code

MAX_BOTS = 5                # bots per user
MIN_CAPITAL = 50.0          # smallest amount you can give a bot
BOT_CHECK_SECONDS = 5       # how often the bot runner looks at the market

# Auto-pick bots remember tokens they just sold so they don't buy them straight back
RECENT_EXITS = {}           # (bot_id, symbol) -> time until which that token is blocked


# ---------- Formatting helpers for the HTML pages ----------
@app.template_filter("money")
def money_filter(value):
    return f"${float(value):,.2f}"


@app.template_filter("price")
def price_filter(value):
    value = float(value)
    if value >= 100:
        return f"${value:,.2f}"
    if value >= 1:
        return f"${value:,.4f}"
    return f"${value:,.6f}"


@app.template_filter("datefmt")
def datefmt_filter(ts):
    return time.strftime("%Y-%m-%d %H:%M", time.gmtime(int(ts))) + " UTC"


def coin_tag(symbol):
    return "AUTO" if symbol == "AUTO" else symbol[:-4]


def coin_label(symbol):
    if symbol == "AUTO":
        return "🌐 Whole market"
    return SYMBOLS.get(symbol, symbol[:-4])


# ---------- Database helpers ----------
def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(DATABASE, timeout=10)
        g.db.row_factory = sqlite3.Row
    return g.db


@app.teardown_appcontext
def close_db(error=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def ensure_columns(db):
    """Adds newer columns to tables that already exist."""
    user_columns = {row[1] for row in db.execute("PRAGMA table_info(users)")}
    needed = {
        "email": "TEXT",
        "full_name": "TEXT",
        "country": "TEXT",
        "created_at": "TEXT",
        "email_verified": "INTEGER NOT NULL DEFAULT 0",
        "verify_code": "TEXT",
        "verify_expires": "INTEGER",
        "verify_sent_at": "INTEGER",
        "verify_attempts": "INTEGER NOT NULL DEFAULT 0",
    }
    for name, definition in needed.items():
        if name not in user_columns:
            db.execute(f"ALTER TABLE users ADD COLUMN {name} {definition}")
    db.execute("UPDATE users SET created_at = datetime('now') WHERE created_at IS NULL")
    db.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_users_email ON users(email)")

    trade_columns = {row[1] for row in db.execute("PRAGMA table_info(trades)")}
    if "source" not in trade_columns:
        db.execute("ALTER TABLE trades ADD COLUMN source TEXT DEFAULT 'manual'")

    bot_columns = {row[1] for row in db.execute("PRAGMA table_info(bots)")}
    if "deposited" not in bot_columns:
        # Bots from an older version used a different model, so they are removed.
        db.execute("DELETE FROM bots")
        new_bot_columns = {
            "cash": "REAL NOT NULL DEFAULT 0",
            "deposited": "REAL NOT NULL DEFAULT 0",
            "cost": "REAL NOT NULL DEFAULT 0",
            "invest_pct": "REAL NOT NULL DEFAULT 100",
        }
        for name, definition in new_bot_columns.items():
            if name not in bot_columns:
                db.execute(f"ALTER TABLE bots ADD COLUMN {name} {definition}")

    db.commit()


def init_db():
    db = sqlite3.connect(DATABASE)
    db.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            balance REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS positions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            symbol TEXT NOT NULL,
            quantity REAL NOT NULL,
            UNIQUE(user_id, symbol)
        );
        CREATE TABLE IF NOT EXISTS trades (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            symbol TEXT NOT NULL,
            side TEXT NOT NULL,
            quantity REAL NOT NULL,
            price REAL NOT NULL,
            total REAL NOT NULL,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            ts INTEGER NOT NULL,
            equity REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS bots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            symbol TEXT NOT NULL,
            strategy TEXT NOT NULL,
            timeframe TEXT NOT NULL,
            amount_usd REAL NOT NULL DEFAULT 0,
            stop_loss_pct REAL NOT NULL DEFAULT 0,
            take_profit_pct REAL NOT NULL DEFAULT 0,
            active INTEGER NOT NULL DEFAULT 1,
            bot_qty REAL NOT NULL DEFAULT 0,
            entry_price REAL NOT NULL DEFAULT 0,
            realized REAL NOT NULL DEFAULT 0,
            trade_count INTEGER NOT NULL DEFAULT 0,
            last_candle_time INTEGER,
            created_at TEXT,
            cash REAL NOT NULL DEFAULT 0,
            deposited REAL NOT NULL DEFAULT 0,
            cost REAL NOT NULL DEFAULT 0,
            invest_pct REAL NOT NULL DEFAULT 100
        );
        CREATE TABLE IF NOT EXISTS bot_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            bot_id INTEGER,
            user_id INTEGER NOT NULL,
            ts INTEGER NOT NULL,
            message TEXT NOT NULL
        );
    """)
    ensure_columns(db)
    db.close()


# Create / upgrade the database as soon as the app is imported, so it also
# happens under gunicorn on a host, not only when run as __main__ locally.
init_db()


# ---------- Current user and login protection ----------
def get_current_user():
    if "user_id" not in session:
        return None
    return get_db().execute(
        "SELECT * FROM users WHERE id = ?", (session["user_id"],)
    ).fetchone()


@app.context_processor
def inject_user():
    """Makes `current_user` available in every HTML template."""
    return {"current_user": get_current_user()}


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if get_current_user() is None:
            session.clear()
            flash("Please log in first.", "error")
            return redirect(url_for("login"))
        return view(*args, **kwargs)
    return wrapped


# ---------- Verification helpers ----------
def now_text():
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())


def valid_email(email):
    return len(email) <= 120 and re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email) is not None


def hash_code(user_id, code):
    text = f"{user_id}:{code}:{app.secret_key}"
    return hashlib.sha256(text.encode()).hexdigest()


def send_verification_code(user_id, email):
    """Creates a new 6-digit code, saves it (hashed) and emails it. Returns (status, detail)."""
    code = f"{secrets.randbelow(1000000):06d}"
    now = int(time.time())

    db = get_db()
    db.execute(
        """UPDATE users SET verify_code = ?, verify_expires = ?, verify_sent_at = ?,
           verify_attempts = 0 WHERE id = ?""",
        (hash_code(user_id, code), now + CODE_LIFETIME, now, user_id),
    )
    db.commit()

    subject, text, html = build_code_email(code, CODE_LIFETIME // 60)
    status, detail = send_email(email, subject, text, html)

    if status != "sent":
        # Backup for testing on your own computer: show the code in the PyCharm Run panel
        print("=" * 60)
        print(f"[BACKUP COPY] Verification code for {email}: {code}")
        print("=" * 60)

    return status, detail


def flash_send_result(result, email):
    status, detail = result
    if status == "sent":
        flash(f"We sent a 6-digit code to {email}. Check your inbox (and your spam folder).", "success")
    elif status == "not_configured":
        flash("Email sending isn't set up yet (set MAIL_ADDRESS and MAIL_APP_PASSWORD). "
              "Your code was printed in the PyCharm Run panel.", "error")
    else:
        flash(f"We couldn't send the email: {detail}. "
              "A copy of the code was printed in the PyCharm Run panel.", "error")


# ---------- Portfolio calculations ----------
def replay_trades(user_id):
    """Goes through all of a user's own trades in order and works out, per coin,
    the cost of what is still held and the profit already made from selling.
    Trades made inside bot wallets ('autobot') are not part of the user's own holdings."""
    db = get_db()
    rows = db.execute(
        """SELECT symbol, side, quantity, total FROM trades
           WHERE user_id = ? AND (source IS NULL OR source != 'autobot') ORDER BY id""",
        (user_id,),
    ).fetchall()

    book = {}
    for t in rows:
        b = book.setdefault(t["symbol"], {"qty": 0.0, "cost": 0.0, "realized": 0.0})
        if t["side"] == "buy":
            b["qty"] += t["quantity"]
            b["cost"] += t["total"]
        else:
            if b["qty"] > 0:
                avg = b["cost"] / b["qty"]
                b["realized"] += t["total"] - avg * t["quantity"]
                b["cost"] -= avg * t["quantity"]
                b["qty"] -= t["quantity"]
                if b["qty"] < 1e-9:
                    b["qty"] = 0.0
                    b["cost"] = 0.0
    return book


def build_allocation(cash, holdings, bots_value):
    """Builds the data for the allocation donut (cash + each coin + bots)."""
    items = [{"label": "Cash", "value": cash}]
    for h in holdings:
        items.append({"label": h["name"], "value": h["value"]})
    items.append({"label": "Auto-trading bots", "value": bots_value})
    items = [i for i in items if i["value"] > 0]

    total = sum(i["value"] for i in items)
    if total <= 0:
        return [], ""

    parts = []
    start = 0.0
    for index, item in enumerate(items):
        percent = item["value"] / total * 100
        color = PIE_COLORS[index % len(PIE_COLORS)]
        end = start + percent
        parts.append(f"{color} {start:.4f}% {end:.4f}%")
        item["percent"] = percent
        item["color"] = color
        start = end

    return items, "conic-gradient(" + ", ".join(parts) + ")"


def build_portfolio(user_id):
    db = get_db()
    user = db.execute("SELECT balance FROM users WHERE id = ?", (user_id,)).fetchone()
    positions = db.execute(
        "SELECT symbol, quantity FROM positions WHERE user_id = ?", (user_id,)
    ).fetchall()
    bots = db.execute(
        "SELECT symbol, cash, bot_qty FROM bots WHERE user_id = ?", (user_id,)
    ).fetchall()
    prices = get_prices()
    book = replay_trades(user_id)

    holdings = []
    holdings_value = 0.0
    unrealized = 0.0
    prices_ok = True

    for p in positions:
        info = prices.get(p["symbol"])
        quantity = p["quantity"]
        b = book.get(p["symbol"])
        avg_price = (b["cost"] / b["qty"]) if b and b["qty"] > 1e-9 else 0.0
        cost = avg_price * quantity

        if info:
            price = info["price"]
            value = quantity * price
            pnl = value - cost
            pnl_pct = (pnl / cost * 100) if cost > 0 else 0.0
            unrealized += pnl
        else:
            price = 0.0
            value = 0.0
            pnl = 0.0
            pnl_pct = 0.0
            prices_ok = False

        holdings_value += value
        holdings.append({
            "symbol": p["symbol"],
            "name": SYMBOLS.get(p["symbol"], p["symbol"]),
            "quantity": quantity,
            "avg_price": avg_price,
            "price": price,
            "value": value,
            "pnl": pnl,
            "pnl_pct": pnl_pct,
        })

    holdings.sort(key=lambda h: h["value"], reverse=True)

    # Money sitting inside bot wallets (their cash plus the coins they hold, any token)
    bots_value = 0.0
    for bot in bots:
        bots_value += bot["cash"]
        if bot["bot_qty"] > 0:
            last_price = get_price_any(bot["symbol"])
            if last_price:
                bots_value += bot["bot_qty"] * last_price
            else:
                prices_ok = False

    realized = sum(b["realized"] for b in book.values())
    cash = user["balance"]
    equity = cash + holdings_value + bots_value
    allocation, gradient = build_allocation(cash, holdings, bots_value)

    return {
        "cash": cash,
        "holdings": holdings,
        "holdings_value": holdings_value,
        "bots_value": bots_value,
        "equity": equity,
        "profit": equity - START_BALANCE,
        "unrealized": unrealized,
        "realized": realized,
        "allocation": allocation,
        "gradient": gradient,
        "prices_ok": prices_ok,
    }


def record_snapshot(user_id, equity, min_gap=0):
    """Saves the account value so it can be drawn on the 'value over time' chart."""
    db = get_db()
    now = int(time.time())
    last = db.execute(
        "SELECT id, ts FROM snapshots WHERE user_id = ? ORDER BY ts DESC LIMIT 1",
        (user_id,),
    ).fetchone()

    if last:
        if now - last["ts"] < min_gap:
            return
        if last["ts"] == now:
            db.execute("UPDATE snapshots SET equity = ? WHERE id = ?", (round(equity, 2), last["id"]))
            db.commit()
            return

    db.execute(
        "INSERT INTO snapshots (user_id, ts, equity) VALUES (?, ?, ?)",
        (user_id, now, round(equity, 2)),
    )
    db.commit()


def save_snapshot(user_id):
    data = build_portfolio(user_id)
    if data["prices_ok"]:
        record_snapshot(user_id, data["equity"])


# ---------- Manual buying and selling ----------
def apply_trade(user_id, symbol, side, quantity, price, source="manual"):
    """Buys or sells for a user's own account. Returns (ok, message)."""
    db = get_db()
    total = round(quantity * price, 2)
    if quantity <= 0 or total <= 0:
        return False, "That amount is too small."

    user = db.execute("SELECT balance FROM users WHERE id = ?", (user_id,)).fetchone()
    position = db.execute(
        "SELECT quantity FROM positions WHERE user_id = ? AND symbol = ?",
        (user_id, symbol),
    ).fetchone()
    held = position["quantity"] if position else 0.0

    if side == "buy":
        if total > user["balance"] + 1e-9:
            return False, f"Not enough cash. You need ${total:,.2f}."

        db.execute("UPDATE users SET balance = balance - ? WHERE id = ?", (total, user_id))
        if position:
            db.execute(
                "UPDATE positions SET quantity = quantity + ? WHERE user_id = ? AND symbol = ?",
                (quantity, user_id, symbol),
            )
        else:
            db.execute(
                "INSERT INTO positions (user_id, symbol, quantity) VALUES (?, ?, ?)",
                (user_id, symbol, quantity),
            )
    else:  # sell
        if quantity > held + 1e-9:
            return False, f"You only own {held:.8f} {symbol[:-4]}."

        db.execute("UPDATE users SET balance = balance + ? WHERE id = ?", (total, user_id))
        remaining = held - quantity
        if remaining < 1e-9:
            db.execute(
                "DELETE FROM positions WHERE user_id = ? AND symbol = ?", (user_id, symbol)
            )
        else:
            db.execute(
                "UPDATE positions SET quantity = ? WHERE user_id = ? AND symbol = ?",
                (remaining, user_id, symbol),
            )

    db.execute(
        """INSERT INTO trades (user_id, symbol, side, quantity, price, total, source)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (user_id, symbol, side, quantity, price, total, source),
    )
    db.commit()
    return True, f"{side.capitalize()} {quantity} {symbol[:-4]} at ${price:,.2f} (total ${total:,.2f})"


# ---------- Public pages ----------
@app.route("/")
def index():
    prices = get_prices()
    return render_template("home.html", top=list(prices.items())[:4])


@app.route("/markets")
def markets():
    return render_template("markets.html", prices=get_prices())


@app.route("/coin/<symbol>")
def coin(symbol):
    symbol = symbol.upper()
    if symbol not in SYMBOLS:
        abort(404)

    prices = get_prices()
    cash = 0.0
    held = 0.0

    if "user_id" in session:
        db = get_db()
        user = db.execute(
            "SELECT balance FROM users WHERE id = ?", (session["user_id"],)
        ).fetchone()
        if user:
            cash = user["balance"]
            position = db.execute(
                "SELECT quantity FROM positions WHERE user_id = ? AND symbol = ?",
                (session["user_id"], symbol),
            ).fetchone()
            held = position["quantity"] if position else 0.0

    return render_template(
        "coin.html",
        symbol=symbol,
        name=SYMBOLS[symbol],
        info=prices.get(symbol),
        prices=prices,
        symbols=SYMBOLS,
        intervals=INTERVALS,
        cash=cash,
        held=held,
    )


# ---------- Account pages ----------
@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        confirm = request.form.get("confirm", "")

        def fail(message):
            flash(message, "error")
            return render_template("register.html", username=username, email=email)

        if not re.fullmatch(r"[A-Za-z0-9_]{3,20}", username):
            return fail("Username must be 3-20 characters: letters, numbers or underscore.")
        if not valid_email(email):
            return fail("Please enter a valid email address.")
        if len(password) < 8:
            return fail("Password must be at least 8 characters.")
        if password != confirm:
            return fail("The two passwords don't match.")

        db = get_db()
        if db.execute("SELECT id FROM users WHERE username = ? COLLATE NOCASE", (username,)).fetchone():
            return fail("That username is already taken.")
        if db.execute("SELECT id FROM users WHERE email = ?", (email,)).fetchone():
            return fail("That email is already registered.")

        try:
            cursor = db.execute(
                """INSERT INTO users (username, password_hash, balance, email, created_at, email_verified)
                   VALUES (?, ?, ?, ?, ?, 0)""",
                (username, generate_password_hash(password), START_BALANCE, email, now_text()),
            )
            db.commit()
        except sqlite3.IntegrityError:
            return fail("That username or email is already taken.")

        user_id = cursor.lastrowid
        session["user_id"] = user_id
        session["username"] = username

        result = send_verification_code(user_id, email)
        flash_send_result(result, email)
        return redirect(url_for("verify"))

    return render_template("register.html")


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")

        db = get_db()
        user = db.execute(
            "SELECT * FROM users WHERE username = ? COLLATE NOCASE", (username,)
        ).fetchone()

        if user and check_password_hash(user["password_hash"], password):
            session["user_id"] = user["id"]
            session["username"] = user["username"]
            return redirect(url_for("portfolio"))

        flash("Wrong username or password.", "error")

    return render_template("login.html")


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("index"))


# ---------- Email verification ----------
@app.route("/verify", methods=["GET", "POST"])
@login_required
def verify():
    db = get_db()
    user = get_current_user()

    if user["email_verified"]:
        flash("Your email is already verified.", "success")
        return redirect(url_for("profile"))
    if not user["email"]:
        flash("Add your email address first.", "error")
        return redirect(url_for("profile"))

    if request.method == "POST":
        code = request.form.get("code", "").strip()
        now = int(time.time())

        if (user["verify_attempts"] or 0) >= MAX_ATTEMPTS:
            flash("Too many wrong attempts. Press Resend code to get a new one.", "error")
        elif not user["verify_code"] or (user["verify_expires"] or 0) < now:
            flash("That code has expired. Press Resend code to get a new one.", "error")
        elif hmac.compare_digest(hash_code(user["id"], code), user["verify_code"]):
            db.execute(
                """UPDATE users SET email_verified = 1, verify_code = NULL,
                   verify_expires = NULL, verify_attempts = 0 WHERE id = ?""",
                (user["id"],),
            )
            db.commit()
            flash("Email verified! You can now trade.", "success")
            return redirect(url_for("profile"))
        else:
            db.execute(
                "UPDATE users SET verify_attempts = verify_attempts + 1 WHERE id = ?", (user["id"],)
            )
            db.commit()
            flash("That code is not correct.", "error")

    return render_template("verify.html", email=user["email"])


@app.route("/verify/resend", methods=["POST"])
@login_required
def resend_code():
    user = get_current_user()
    if user["email_verified"] or not user["email"]:
        return redirect(url_for("profile"))

    wait = RESEND_COOLDOWN - (int(time.time()) - (user["verify_sent_at"] or 0))
    if wait > 0:
        flash(f"Please wait {wait} seconds before asking for a new code.", "error")
        return redirect(url_for("verify"))

    result = send_verification_code(user["id"], user["email"])
    flash_send_result(result, user["email"])
    return redirect(url_for("verify"))


# ---------- Profile ----------
@app.route("/profile", methods=["GET", "POST"])
@login_required
def profile():
    db = get_db()
    user = get_current_user()

    if request.method == "POST":
        full_name = request.form.get("full_name", "").strip()[:80]
        country = request.form.get("country", "").strip()[:60]
        email = request.form.get("email", "").strip().lower()
        old_email = user["email"] or ""

        if email and not valid_email(email):
            flash("That email address doesn't look right.", "error")
            return redirect(url_for("profile"))
        if not email and old_email:
            flash("Your email can't be empty.", "error")
            return redirect(url_for("profile"))

        email_changed = bool(email) and email != old_email
        if email_changed:
            taken = db.execute(
                "SELECT id FROM users WHERE email = ? AND id != ?", (email, user["id"])
            ).fetchone()
            if taken:
                flash("That email is already used by another account.", "error")
                return redirect(url_for("profile"))

        db.execute(
            "UPDATE users SET full_name = ?, country = ? WHERE id = ?",
            (full_name, country, user["id"]),
        )

        if email_changed:
            db.execute(
                """UPDATE users SET email = ?, email_verified = 0, verify_code = NULL
                   WHERE id = ?""",
                (email, user["id"]),
            )
            db.commit()
            result = send_verification_code(user["id"], email)
            flash_send_result(result, email)
            return redirect(url_for("verify"))

        db.commit()
        flash("Profile saved.", "success")
        return redirect(url_for("profile"))

    equity = build_portfolio(user["id"])["equity"]
    trade_count = db.execute(
        "SELECT COUNT(*) FROM trades WHERE user_id = ?", (user["id"],)
    ).fetchone()[0]
    return render_template("profile.html", user=user, equity=equity, trade_count=trade_count)


@app.route("/profile/password", methods=["POST"])
@login_required
def change_password():
    user = get_current_user()
    current = request.form.get("current", "")
    new = request.form.get("new", "")
    confirm = request.form.get("confirm", "")

    if not check_password_hash(user["password_hash"], current):
        flash("Your current password is wrong.", "error")
    elif len(new) < 8:
        flash("New password must be at least 8 characters.", "error")
    elif new != confirm:
        flash("The new passwords don't match.", "error")
    else:
        db = get_db()
        db.execute(
            "UPDATE users SET password_hash = ? WHERE id = ?",
            (generate_password_hash(new), user["id"]),
        )
        db.commit()
        flash("Password changed.", "success")

    return redirect(url_for("profile"))


# ---------- Portfolio and history ----------
@app.route("/portfolio")
@login_required
def portfolio():
    data = build_portfolio(session["user_id"])
    if data["prices_ok"]:
        record_snapshot(session["user_id"], data["equity"], min_gap=60)
    return render_template("portfolio.html", portfolio=data, start_balance=START_BALANCE)


@app.route("/history")
@login_required
def history():
    db = get_db()
    trades = db.execute(
        "SELECT * FROM trades WHERE user_id = ? ORDER BY id DESC LIMIT 100",
        (session["user_id"],),
    ).fetchall()
    return render_template("history.html", trades=trades)


# ---------- Market scanner ----------
@app.route("/scanner")
@login_required
def scanner_page():
    scan = get_scan(block_if_empty=True)
    age = int(time.time()) - scan["ts"] if scan["ts"] else None
    return render_template(
        "scanner.html",
        scan=scan,
        age=age,
        min_volume=MIN_VOLUME_USD,
        interval_minutes=SCAN_INTERVAL // 60,
        max_deep=MAX_DEEP,
    )


# ---------- Manual trading ----------
@app.route("/trade", methods=["POST"])
@login_required
def trade():
    account = get_current_user()
    if not account["email_verified"]:
        flash("Please verify your email before trading.", "error")
        return redirect(url_for("verify") if account["email"] else url_for("profile"))

    symbol = request.form.get("symbol", "")
    side = request.form.get("side", "")
    try:
        quantity = float(request.form.get("quantity", "0"))
    except ValueError:
        quantity = 0

    if symbol not in SYMBOLS:
        flash("Unknown coin.", "error")
        return redirect(url_for("markets"))

    back = redirect(url_for("coin", symbol=symbol))

    if side not in ("buy", "sell") or quantity <= 0 or not math.isfinite(quantity):
        flash("Invalid trade. Check the side and quantity.", "error")
        return back

    price = get_price(symbol, side)
    if price is None:
        flash("Could not get the live price right now. Try again in a moment.", "error")
        return back

    ok, message = apply_trade(session["user_id"], symbol, side, quantity, price)
    if ok:
        save_snapshot(session["user_id"])
    flash(message, "success" if ok else "error")
    return back


# ---------- Auto trading: pages ----------
def parse_bot_form():
    """Reads and checks the bot form. Returns (params, error_message)."""
    strategy = request.form.get("strategy", "")
    if strategy not in STRATEGIES:
        return None, "Pick a strategy."

    if strategy == "auto":
        symbol = "AUTO"       # the auto-pick bot chooses its own tokens
        timeframe = "1h"
    else:
        symbol = request.form.get("symbol", "")
        timeframe = request.form.get("timeframe", "")
        if symbol not in SYMBOLS:
            return None, "Pick a coin."
        if timeframe not in INTERVALS:
            return None, "Pick a timeframe."

    try:
        capital = float(request.form.get("capital", "0") or 0)
        invest_pct = float(request.form.get("invest_pct", "100") or 100)
        stop_loss = float(request.form.get("stop_loss", "0") or 0)
        take_profit = float(request.form.get("take_profit", "0") or 0)
    except ValueError:
        return None, "Please enter numbers in the number fields."

    if not all(math.isfinite(v) for v in (capital, invest_pct, stop_loss, take_profit)):
        return None, "Please enter numbers in the number fields."

    if not MIN_CAPITAL <= capital <= 1000000:
        return None, f"Capital must be at least ${MIN_CAPITAL:,.0f}."
    if not 10 <= invest_pct <= 100:
        return None, "Trade size must be between 10% and 100%."
    if not 0 <= stop_loss <= 50:
        return None, "Stop loss must be between 0 and 50 (0 = off)."
    if not 0 <= take_profit <= 200:
        return None, "Take profit must be between 0 and 200 (0 = off)."

    return {
        "symbol": symbol, "strategy": strategy, "timeframe": timeframe,
        "capital": capital, "invest_pct": invest_pct,
        "stop_loss": stop_loss, "take_profit": take_profit,
    }, None


def add_log(user_id, bot_id, text):
    db = get_db()
    db.execute(
        "INSERT INTO bot_logs (bot_id, user_id, ts, message) VALUES (?, ?, ?, ?)",
        (user_id and bot_id, user_id, int(time.time()), text) if False else (bot_id, user_id, int(time.time()), text),
    )
    db.commit()


@app.route("/bots")
@login_required
def bots_page():
    db = get_db()
    user = get_current_user()

    rows = db.execute(
        "SELECT * FROM bots WHERE user_id = ? ORDER BY id DESC", (user["id"],)
    ).fetchall()

    bots = []
    for b in rows:
        price = get_price_any(b["symbol"]) or 0.0
        in_position = b["bot_qty"] > 0
        value = b["cash"] + b["bot_qty"] * price
        profit = value - b["deposited"]
        roi = (profit / b["deposited"] * 100) if b["deposited"] > 0 else 0.0
        pnl_pct = ((price / b["entry_price"] - 1) * 100
                   if in_position and b["entry_price"] > 0 and price > 0 else 0.0)
        strategy = STRATEGIES.get(b["strategy"])
        bots.append({
            **dict(b),
            "coin": coin_label(b["symbol"]),
            "strategy_label": strategy["short"] if strategy else b["strategy"],
            "price": price,
            "in_position": in_position,
            "value": value,
            "profit": profit,
            "roi": roi,
            "pnl_pct": pnl_pct,
        })

    logs = db.execute(
        "SELECT * FROM bot_logs WHERE user_id = ? ORDER BY id DESC LIMIT 40", (user["id"],)
    ).fetchall()

    return render_template(
        "bots.html",
        bots=bots,
        logs=logs,
        symbols=SYMBOLS,
        strategies=STRATEGIES,
        intervals=INTERVALS,
        verified=bool(user["email_verified"]),
        max_bots=MAX_BOTS,
        free_cash=user["balance"],
        min_capital=MIN_CAPITAL,
    )


@app.route("/bots/backtest", methods=["POST"])
@login_required
def bots_backtest():
    params, error = parse_bot_form()
    if error:
        flash(error, "error")
        return redirect(url_for("bots_page"))

    if params["strategy"] == "auto":
        flash("Auto-pick bots can't be backtested yet because they choose from many tokens. "
              "Look at the Market scanner, and start with a small amount.", "error")
        return redirect(url_for("bots_page"))

    candles = get_klines(params["symbol"], params["timeframe"], 1000)
    result = run_backtest(
        candles, params["strategy"], params["capital"], params["invest_pct"],
        params["stop_loss"], params["take_profit"],
    )
    if result is None:
        flash("Could not load enough price history to test this. Try again in a moment.", "error")
        return redirect(url_for("bots_page"))

    return render_template(
        "backtest.html",
        p=params,
        r=result,
        coin=SYMBOLS[params["symbol"]],
        strategy=STRATEGIES[params["strategy"]],
    )


@app.route("/bots/create", methods=["POST"])
@login_required
def bots_create():
    user = get_current_user()
    if not user["email_verified"]:
        flash("Please verify your email before starting a bot.", "error")
        return redirect(url_for("verify") if user["email"] else url_for("profile"))

    params, error = parse_bot_form()
    if error:
        flash(error, "error")
        return redirect(url_for("bots_page"))

    db = get_db()
    count = db.execute("SELECT COUNT(*) FROM bots WHERE user_id = ?", (user["id"],)).fetchone()[0]
    if count >= MAX_BOTS:
        flash(f"You can have at most {MAX_BOTS} bots. Stop one first.", "error")
        return redirect(url_for("bots_page"))

    capital = params["capital"]
    if capital > user["balance"] + 1e-9:
        flash(f"Not enough free cash. You have ${user['balance']:,.2f} available.", "error")
        return redirect(url_for("bots_page"))

    # Move the capital from the user's cash into the bot's own wallet
    db.execute("UPDATE users SET balance = balance - ? WHERE id = ?", (capital, user["id"]))
    cursor = db.execute(
        """INSERT INTO bots (user_id, symbol, strategy, timeframe, amount_usd, stop_loss_pct,
                             take_profit_pct, active, cash, deposited, invest_pct, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?)""",
        (user["id"], params["symbol"], params["strategy"], params["timeframe"], capital,
         params["stop_loss"], params["take_profit"], capital, capital, params["invest_pct"], now_text()),
    )
    db.commit()

    short = STRATEGIES[params["strategy"]]["short"]
    add_log(user["id"], cursor.lastrowid,
            f"{coin_tag(params['symbol'])} bot started with ${capital:,.2f}: {short}, "
            f"{params['timeframe']} candles, {params['invest_pct']:.0f}% per buy.")
    flash(f"Bot started with ${capital:,.2f}. It checks the market every 5 seconds while the site is running.",
          "success")
    return redirect(url_for("bots_page"))


@app.route("/bots/<int:bot_id>/add", methods=["POST"])
@login_required
def bots_add_capital(bot_id):
    db = get_db()
    user = get_current_user()
    bot = db.execute(
        "SELECT * FROM bots WHERE id = ? AND user_id = ?", (bot_id, user["id"])
    ).fetchone()
    if bot is None:
        abort(404)

    try:
        amount = float(request.form.get("amount", "0"))
    except ValueError:
        amount = 0

    if not math.isfinite(amount):
        amount = 0

    if amount < 10:
        flash("The smallest amount you can add is $10.", "error")
    elif amount > user["balance"] + 1e-9:
        flash(f"Not enough free cash. You have ${user['balance']:,.2f} available.", "error")
    else:
        db.execute("UPDATE users SET balance = balance - ? WHERE id = ?", (amount, user["id"]))
        db.execute(
            "UPDATE bots SET cash = cash + ?, deposited = deposited + ? WHERE id = ?",
            (amount, amount, bot_id),
        )
        db.commit()
        add_log(user["id"], bot_id, f"{coin_tag(bot['symbol'])} bot: added ${amount:,.2f} of capital.")
        flash(f"Added ${amount:,.2f} to the bot.", "success")

    return redirect(url_for("bots_page"))


@app.route("/bots/<int:bot_id>/toggle", methods=["POST"])
@login_required
def bots_toggle(bot_id):
    db = get_db()
    bot = db.execute(
        "SELECT * FROM bots WHERE id = ? AND user_id = ?", (bot_id, session["user_id"])
    ).fetchone()
    if bot is None:
        abort(404)

    new_state = 0 if bot["active"] else 1
    db.execute("UPDATE bots SET active = ? WHERE id = ?", (new_state, bot_id))
    db.commit()
    add_log(session["user_id"], bot_id,
            f"{coin_tag(bot['symbol'])} bot {'resumed' if new_state else 'paused'}.")
    return redirect(url_for("bots_page"))


@app.route("/bots/<int:bot_id>/delete", methods=["POST"])
@login_required
def bots_delete(bot_id):
    """Stops the bot: sells anything it holds and returns the whole wallet to the user's cash."""
    db = get_db()
    user_id = session["user_id"]
    bot = db.execute(
        "SELECT * FROM bots WHERE id = ? AND user_id = ?", (bot_id, user_id)
    ).fetchone()
    if bot is None:
        abort(404)

    cash_back = bot["cash"]

    if bot["bot_qty"] > 0:
        price = get_price(bot["symbol"], "sell")
        if price is None:
            flash("Could not get the live price to sell the bot's coins. Try again in a moment.", "error")
            return redirect(url_for("bots_page"))

        proceeds = bot["bot_qty"] * price
        net = proceeds - proceeds * BOT_FEE
        cash_back += net
        db.execute(
            """INSERT INTO trades (user_id, symbol, side, quantity, price, total, source)
               VALUES (?, ?, 'sell', ?, ?, ?, 'autobot')""",
            (user_id, bot["symbol"], bot["bot_qty"], price, round(net, 2)),
        )

    db.execute("UPDATE users SET balance = balance + ? WHERE id = ?", (cash_back, user_id))
    db.execute("DELETE FROM bots WHERE id = ?", (bot_id,))
    db.commit()

    result = cash_back - bot["deposited"]
    add_log(user_id, None,
            f"{coin_tag(bot['symbol'])} bot stopped. ${cash_back:,.2f} returned to your cash "
            f"({result:+,.2f} USD overall).")
    save_snapshot(user_id)
    flash(f"Bot stopped. ${cash_back:,.2f} returned to your cash ({result:+,.2f} USD overall).", "success")
    return redirect(url_for("bots_page"))


# ---------- Auto trading: the bot runner ----------
def bot_buy(bot, price, reason):
    price = get_price(bot["symbol"], "buy") or price   # fresh real-time price
    db = get_db()
    tag = f"{coin_tag(bot['symbol'])} bot"

    spend = round(bot["cash"] * bot["invest_pct"] / 100, 2)
    if spend < MIN_TRADE:
        add_log(bot["user_id"], bot["id"],
                f"{tag}: wanted to buy ({reason}) but only ${bot['cash']:,.2f} is available. "
                "Add capital to keep trading.")
        return

    quantity = round((spend - spend * BOT_FEE) / price, 8)
    if quantity <= 0:
        return

    db.execute(
        """UPDATE bots SET cash = cash - ?, bot_qty = ?, entry_price = ?, cost = ?,
           trade_count = trade_count + 1 WHERE id = ?""",
        (spend, quantity, price, spend, bot["id"]),
    )
    db.execute(
        """INSERT INTO trades (user_id, symbol, side, quantity, price, total, source)
           VALUES (?, ?, 'buy', ?, ?, ?, 'autobot')""",
        (bot["user_id"], bot["symbol"], quantity, price, spend),
    )
    db.commit()
    add_log(bot["user_id"], bot["id"],
            f"{tag}: 🟢 Bought {quantity} {coin_tag(bot['symbol'])} at {price_filter(price)} "
            f"(${spend:,.2f} invested) - {reason}")
    save_snapshot(bot["user_id"])


def bot_sell(bot, price, reason):
    price = get_price(bot["symbol"], "sell") or price   # fresh real-time price
    db = get_db()
    tag = f"{coin_tag(bot['symbol'])} bot"

    quantity = bot["bot_qty"]
    if quantity <= 0:
        return

    proceeds = quantity * price
    net = proceeds - proceeds * BOT_FEE
    profit = net - bot["cost"]

    db.execute(
        """UPDATE bots SET cash = cash + ?, bot_qty = 0, entry_price = 0, cost = 0,
           realized = realized + ?, trade_count = trade_count + 1,
           symbol = CASE WHEN strategy = 'auto' THEN 'AUTO' ELSE symbol END
           WHERE id = ?""",
        (net, profit, bot["id"]),
    )
    db.execute(
        """INSERT INTO trades (user_id, symbol, side, quantity, price, total, source)
           VALUES (?, ?, 'sell', ?, ?, ?, 'autobot')""",
        (bot["user_id"], bot["symbol"], quantity, price, round(net, 2)),
    )
    db.commit()
    add_log(bot["user_id"], bot["id"],
            f"{tag}: 🔴 Sold {quantity} {coin_tag(bot['symbol'])} at {price_filter(price)} - {reason}. "
            f"Result: {profit:+,.2f} USD")
    save_snapshot(bot["user_id"])


def process_bot(bot):
    if bot["strategy"] == "auto":
        process_auto_bot(bot)
        return

    info = get_prices().get(bot["symbol"])
    if not info:
        return

    price = info["price"]
    qty = bot["bot_qty"]
    entry = bot["entry_price"]

    # 1) Stop loss and take profit are checked on every cycle
    if qty > 0 and entry > 0:
        change = (price / entry - 1) * 100
        if bot["stop_loss_pct"] > 0 and change <= -bot["stop_loss_pct"]:
            bot_sell(bot, price, f"stop loss hit ({change:+.2f}%)")
            return
        if bot["take_profit_pct"] > 0 and change >= bot["take_profit_pct"]:
            bot_sell(bot, price, f"take profit hit ({change:+.2f}%)")
            return

    # 2) The strategy looks at the latest CLOSED candle, once per candle
    candles = get_klines(bot["symbol"], bot["timeframe"], 200)
    if len(candles) < 40:
        return

    closed = candles[:-1]
    last_time = closed[-1]["time"]
    if last_time == bot["last_candle_time"]:
        return

    db = get_db()
    db.execute("UPDATE bots SET last_candle_time = ? WHERE id = ?", (last_time, bot["id"]))
    db.commit()

    strategy = STRATEGIES.get(bot["strategy"])
    if strategy is None or strategy["fn"] is None:
        return

    signal = strategy["fn"]([c["close"] for c in closed])
    if signal == "buy" and qty == 0:
        bot_buy(bot, price, f"{strategy['short']} buy signal")
    elif signal == "sell" and qty > 0:
        bot_sell(bot, price, f"{strategy['short']} sell signal")


# ----- Auto-pick bots (they choose their own tokens using the market scanner) -----
def auto_blocked(bot_id, symbol):
    return time.time() < RECENT_EXITS.get((bot_id, symbol), 0)


def auto_buy(bot, token):
    db = get_db()
    symbol = token["symbol"]

    price = get_live_quote(symbol, "buy")   # fresh real-time ask price
    if price is None:
        return

    spend = round(bot["cash"] * bot["invest_pct"] / 100, 2)
    if spend < MIN_TRADE:
        add_log(bot["user_id"], bot["id"],
                f"AUTO bot: wanted to buy {token['base']} but only ${bot['cash']:,.2f} is available. "
                "Add capital to keep trading.")
        return

    quantity = round((spend - spend * BOT_FEE) / price, 8)
    if quantity <= 0:
        return

    db.execute(
        """UPDATE bots SET symbol = ?, cash = cash - ?, bot_qty = ?, entry_price = ?, cost = ?,
           trade_count = trade_count + 1 WHERE id = ?""",
        (symbol, spend, quantity, price, spend, bot["id"]),
    )
    db.execute(
        """INSERT INTO trades (user_id, symbol, side, quantity, price, total, source)
           VALUES (?, ?, 'buy', ?, ?, ?, 'autobot')""",
        (bot["user_id"], symbol, quantity, price, spend),
    )
    db.commit()
    add_log(bot["user_id"], bot["id"],
            f"AUTO bot: 🟢 Bought {quantity} {token['base']} at {price_filter(price)} "
            f"(${spend:,.2f} invested). Picked because: {token['why']}")
    save_snapshot(bot["user_id"])


def process_auto_bot(bot):
    scan = get_scan()
    if scan["ts"] == 0:
        return  # the first market scan is not finished yet

    db = get_db()
    new_scan = scan["ts"] != bot["last_candle_time"]
    qty = bot["bot_qty"]

    # Holding a token: watch it
    if qty > 0:
        symbol = bot["symbol"]
        bid = get_live_quote(symbol, "sell")   # fresh real-time bid price
        if bid is None:
            return

        entry = bot["entry_price"]
        change = (bid / entry - 1) * 100 if entry > 0 else 0.0

        if bot["stop_loss_pct"] > 0 and change <= -bot["stop_loss_pct"]:
            RECENT_EXITS[(bot["id"], symbol)] = time.time() + 4 * 3600
            bot_sell(bot, bid, f"stop loss hit ({change:+.2f}%)")
            return
        if bot["take_profit_pct"] > 0 and change >= bot["take_profit_pct"]:
            RECENT_EXITS[(bot["id"], symbol)] = time.time() + 3600
            bot_sell(bot, bid, f"take profit hit ({change:+.2f}%)")
            return

        if new_scan:
            db.execute("UPDATE bots SET last_candle_time = ? WHERE id = ?", (scan["ts"], bot["id"]))
            db.commit()
            token = next((t for t in scan["tokens"] if t["symbol"] == symbol), None)
            if token and token["status"] == "avoid":
                RECENT_EXITS[(bot["id"], symbol)] = time.time() + 3600
                bot_sell(bot, bid, "the scanner now flags it: " + "; ".join(token["reasons"]))
            elif token and token["below_sma24"]:
                RECENT_EXITS[(bot["id"], symbol)] = time.time() + 3600
                bot_sell(bot, bid, "its uptrend weakened (price fell below its 24h average)")
        return

    # Holding cash: look for the best setup, once per new scan
    if not new_scan:
        return

    db.execute("UPDATE bots SET last_candle_time = ? WHERE id = ?", (scan["ts"], bot["id"]))
    db.commit()

    for token in scan["picks"]:
        if auto_blocked(bot["id"], token["symbol"]):
            continue
        auto_buy(bot, token)
        break


def run_bots_once():
    db = get_db()
    bots = db.execute(
        """SELECT b.* FROM bots b JOIN users u ON u.id = b.user_id
           WHERE b.active = 1 AND u.email_verified = 1"""
    ).fetchall()

    for bot in bots:
        try:
            process_bot(bot)
        except Exception as error:
            print(f"Bot {bot['id']} error: {error}")


def bot_loop():
    while True:
        try:
            with app.app_context():
                run_bots_once()
        except Exception as error:
            print(f"Bot runner error: {error}")
        time.sleep(BOT_CHECK_SECONDS)


def start_bot_runner():
    thread = threading.Thread(target=bot_loop, daemon=True)
    thread.start()
    print("Bot runner started.")


# ---------- JSON endpoints (the start of your API) ----------
@app.route("/api/prices")
def api_prices():
    return jsonify(get_prices())


@app.route("/api/klines/<symbol>")
def api_klines(symbol):
    interval = request.args.get("interval", "1h")
    candles = get_klines(symbol.upper(), interval)
    if not candles:
        return jsonify([]), 502
    return jsonify(candles)


@app.route("/api/portfolio")
@login_required
def api_portfolio():
    return jsonify(build_portfolio(session["user_id"]))


@app.route("/api/equity-history")
@login_required
def api_equity_history():
    db = get_db()
    rows = db.execute(
        """SELECT ts, equity FROM (
               SELECT ts, equity FROM snapshots WHERE user_id = ? ORDER BY ts DESC LIMIT 500
           ) ORDER BY ts ASC""",
        (session["user_id"],),
    ).fetchall()
    return jsonify([{"time": r["ts"], "value": r["equity"]} for r in rows])


_background_started = False


def start_background_jobs():
    """Starts the market scanner and the bot runner exactly once per process.
    The host must run a SINGLE gunicorn worker, or every worker would run
    its own copy of the bots and they would trade the same accounts twice."""
    global _background_started
    if _background_started:
        return
    _background_started = True
    start_scanner()
    start_bot_runner()


# On a host (gunicorn imports this module, it never runs __main__), the
# start command sets RUN_BACKGROUND_JOBS=1 so the scanner and bots start.
if os.environ.get("RUN_BACKGROUND_JOBS") == "1":
    start_background_jobs()


if __name__ == "__main__":
    init_db()
    _debug = os.environ.get("FLASK_DEBUG") == "1"
    # Flask's auto-reloader starts the program twice. Only the real server process runs the background jobs.
    if os.environ.get("WERKZEUG_RUN_MAIN") == "true" or not _debug:
        start_background_jobs()
    app.run(debug=_debug, host="0.0.0.0", port=int(os.environ.get("PORT", "5000")))