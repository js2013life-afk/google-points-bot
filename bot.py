#!/usr/bin/env python3
"""
بوت وسيط دفع (Payment Concierge) لمتجر Google Play.

العميل يرسل رابط "اطلب من شخص آخر أن يدفع" من Google Play، والبوت:
  - يحسب السعر النهائي (مع الهامش) ويعرض الدفع بـ USDT (TRC20) أو Telegram Stars.
  - للكريبتو: يعطي عنوان محفظة + مبلغ فريد بالكسور، ثم يطلب منه رقم العملية TxID،
    والأدمن يؤكد الدفع يدوياً (ثم يمكن تطويره للتحقق الآلي).
  - للنجوم: ينشئ فاتورة Telegram Stars ويتم تأكيد الدفع تلقائياً من تلجرام.
  - بعد التأكيد، الأدمن يدفع الطلب في Google Play ثم يضغط "تم الدفع في Google Play".

بدون أي مكتبات خارجية — Python 3.10+ فقط.
"""

from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

BASE_DIR = Path(__file__).resolve().parent
ENV_FILE = BASE_DIR / ".env"
DB_FILE = Path(os.environ.get("BOT_DB_FILE", BASE_DIR / "data.db"))

# ---------------------------------------------------------------------------
# أدوات مساعدة عامة
# ---------------------------------------------------------------------------

USER_MENU = {
    "keyboard": [
        [{"text": "🛒 طلب جديد"}, {"text": "📦 طلباتي"}],
        [{"text": "ℹ️ المساعدة"}],
    ],
    "resize_keyboard": True,
}

STATUS_LABELS = {
    "awaiting_tx": "⏳ بانتظار تحويل USDT",
    "pending_payment": "⏳ بانتظار الدفع بالنجوم",
    "pending_review": "🔍 قيد مراجعة التحويل",
    "paid": "✅ تم الدفع — جاري تنفيذ الطلب",
    "completed": "🎉 مكتمل",
    "rejected": "❌ مرفوض / مسترجع",
    "expired": "⌛ منتهي الصلاحية",
    "cancelled": "🗑 ملغي",
}

AR_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩٫", "0123456789.")


def ensure_utf8_stdout() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


def load_env_file() -> None:
    """قراءة ملف .env البسيط (KEY=VALUE) بدون مكتبات خارجية."""
    if not ENV_FILE.exists():
        return
    for raw_line in ENV_FILE.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def now_ts() -> int:
    return int(time.time())


def fmt_ts(ts: int) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")


def parse_amount(text: str) -> float | None:
    text = text.translate(AR_DIGITS).replace(",", ".").strip()
    text = text.replace("$", "").strip()
    try:
        value = float(text)
    except ValueError:
        return None
    if not math.isfinite(value) or value <= 0:
        return None
    return round(value, 2)


def is_valid_payment_link(text: str) -> bool:
    text = text.strip()
    if len(text) > 1000:
        return False
    try:
        parsed = urlparse(text)
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    host = (parsed.hostname or "").lower()
    return (
        host == "google.com"
        or host.endswith(".google.com")
        or host == "g.co"
        or host.endswith(".g.co")
    )


def is_valid_txid(text: str) -> bool:
    return bool(re.fullmatch(r"[A-Za-z0-9:_-]{20,140}", text.strip()))


def order_ref(order_id: int) -> str:
    return f"ORD-{order_id:04d}"


def parse_order_ref(text: str) -> int | None:
    text = text.strip().upper()
    m = re.fullmatch(r"(?:ORD-)?(\d{1,12})", text)
    if not m:
        return None
    return int(m.group(1))


# ---------------------------------------------------------------------------
# الإعدادات
# ---------------------------------------------------------------------------


class Config:
    def __init__(self) -> None:
        def env(name: str, default: str = "") -> str:
            return os.environ.get(name, default).strip()

        self.token = env("TG_TOKEN")
        self.admin_ids = {
            int(x) for x in re.split(r"[,\s]+", env("ADMIN_IDS")) if x.isdigit()
        }
        self.wallet = env("WALLET_TRC20")
        self.network = env("USDT_NETWORK", "TRC20") or "TRC20"
        self.commission_percent = float(env("COMMISSION_PERCENT", "20") or 0)
        self.fixed_fee = float(env("FIXED_FEE_USD", "0") or 0)
        self.min_usd = float(env("MIN_USD", "1") or 1)
        self.max_usd = float(env("MAX_USD", "500") or 500)
        self.stars_per_usd = float(env("STARS_PER_USD", "75") or 75)
        self.timeout_min = int(env("ORDER_TIMEOUT_MINUTES", "30") or 30)
        # وضع الاستضافة (webhook) — اختياري؛ إذا WEBHOOK_URL فاضي يستخدم polling
        self.webhook_url = env("WEBHOOK_URL").rstrip("/")
        self.webhook_secret = env("WEBHOOK_SECRET")
        self.port = int(env("PORT", "8080") or 8080)


# ---------------------------------------------------------------------------
# قاعدة البيانات (SQLite)
# ---------------------------------------------------------------------------


def db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with db() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                username TEXT DEFAULT '',
                full_name TEXT DEFAULT '',
                method TEXT NOT NULL,              -- 'crypto' | 'stars'
                usd_amount REAL NOT NULL,          -- قيمة الشراء في Google Play
                total_usd REAL NOT NULL,           -- السعر النهائي بعد الهامش
                pay_amount REAL NOT NULL DEFAULT 0,-- مبلغ USDT المطلوب (مبالغ فريدة)
                stars INTEGER NOT NULL DEFAULT 0,  -- عدد النجوم
                network TEXT DEFAULT '',
                wallet TEXT DEFAULT '',
                link TEXT NOT NULL,                -- رابط طلب الدفع من Google Play
                status TEXT NOT NULL,
                txid TEXT DEFAULT '',
                charge_id TEXT DEFAULT '',         -- telegram_payment_charge_id للنجوم
                reject_reason TEXT DEFAULT '',
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL,
                expires_at INTEGER NOT NULL DEFAULT 0
            )
            """
        )


def create_order(
    user: dict, usd: float, link: str, method: str, status: str, cfg: Config
) -> sqlite3.Row:
    base = round(usd * (1 + cfg.commission_percent / 100) + cfg.fixed_fee, 2)
    stars = math.ceil(base * cfg.stars_per_usd) if method == "stars" else 0
    ts = now_ts()
    with db() as conn:
        cur = conn.execute(
            """
            INSERT INTO orders
                (user_id, username, full_name, method, usd_amount, total_usd,
                 network, wallet, link, status, created_at, updated_at, expires_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                user.get("id", 0),
                user.get("username", "") or "",
                " ".join(
                    x
                    for x in (user.get("first_name", ""), user.get("last_name", ""))
                    if x
                ),
                method,
                usd,
                base,
                cfg.network if method == "crypto" else "",
                cfg.wallet if method == "crypto" else "",
                link,
                status,
                ts,
                ts,
                ts + cfg.timeout_min * 60,
            ),
        )
        oid = cur.lastrowid
        if method == "crypto":
            # كسور فريدة لكل طلب (0.01 .. 0.97) لتمييز التحويلات
            cents = ((oid * 37) % 97 + 1) / 100
            pay_amount = round(base + cents, 2)
            conn.execute(
                "UPDATE orders SET pay_amount = ? WHERE id = ?", (pay_amount, oid)
            )
        else:
            conn.execute("UPDATE orders SET stars = ? WHERE id = ?", (stars, oid))
    return get_order(oid)


def get_order(order_id: int) -> sqlite3.Row | None:
    with db() as conn:
        return conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()


def list_orders(**where) -> list[sqlite3.Row]:
    clauses = " AND ".join(f"{k} = ?" for k in where)
    sql = "SELECT * FROM orders"
    if clauses:
        sql += f" WHERE {clauses}"
    sql += " ORDER BY id DESC"
    with db() as conn:
        return conn.execute(sql, tuple(where.values())).fetchall()


def update_order(order_id: int, **fields) -> None:
    if not fields:
        return
    fields["updated_at"] = now_ts()
    sets = ", ".join(f"{k} = ?" for k in fields)
    with db() as conn:
        conn.execute(
            f"UPDATE orders SET {sets} WHERE id = ?",
            (*fields.values(), order_id),
        )


# ---------------------------------------------------------------------------
# عميل Telegram Bot API
# ---------------------------------------------------------------------------


class TelegramError(RuntimeError):
    pass


class Telegram:
    def __init__(self, token: str) -> None:
        self.api = f"https://api.telegram.org/bot{token}"

    def call(self, method: str, http_timeout: int = 45, **params):
        data = json.dumps(params).encode("utf-8")
        req = urllib.request.Request(
            f"{self.api}/{method}",
            data=data,
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=http_timeout) as resp:
            payload = json.load(resp)
        if not payload.get("ok"):
            raise TelegramError(payload.get("description", "Telegram API error"))
        return payload["result"]

    def get_me(self) -> dict:
        return self.call("getMe")

    def get_updates(self, offset: int | None, timeout: int = 30) -> list[dict]:
        params: dict = {"timeout": timeout, "allowed_updates": [
            "message", "callback_query", "pre_checkout_query"
        ]}
        if offset is not None:
            params["offset"] = offset
        return self.call("getUpdates", http_timeout=timeout + 15, **params)

    def send_message(self, chat_id: int, text: str, **extra) -> None:
        self.call("sendMessage", chat_id=chat_id, text=text, **extra)

    def edit_message(self, chat_id: int, message_id: int, text: str, **extra) -> None:
        try:
            self.call(
                "editMessageText", chat_id=chat_id, message_id=message_id, text=text, **extra
            )
        except Exception:
            pass  # تجاهل "message is not modified" أو رسالة قديمة

    def answer_callback(self, callback_id: str, text: str = "", alert: bool = False) -> None:
        params: dict = {"callback_query_id": callback_id}
        if text:
            params["text"] = text
            params["show_alert"] = alert
        try:
            self.call("answerCallbackQuery", **params)
        except Exception:
            pass

    def send_invoice(
        self,
        chat_id: int,
        title: str,
        description: str,
        payload: str,
        stars: int,
    ) -> None:
        # Telegram Stars: currency = XTR و provider_token فارغ
        self.call(
            "sendInvoice",
            chat_id=chat_id,
            title=title,
            description=description,
            payload=payload,
            provider_token="",
            currency="XTR",
            prices=[{"label": "قيمة الخدمة", "amount": stars}],
        )

    def answer_pre_checkout(self, query_id: str, ok: bool, error: str = "") -> None:
        params = {"pre_checkout_query_id": query_id, "ok": ok}
        if not ok and error:
            params["error_message"] = error
        self.call("answerPreCheckoutQuery", **params)

    def refund_stars(self, user_id: int, charge_id: str) -> None:
        self.call(
            "refundStarPayment",
            user_id=user_id,
            telegram_payment_charge_id=charge_id,
        )


# ---------------------------------------------------------------------------
# البوت
# ---------------------------------------------------------------------------


class Bot:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.tg = Telegram(cfg.token)
        # حالات المستخدمين المؤقتة: {user_id: {"step": ..., "data": {...}}}
        self.states: dict[int, dict] = {}

    # ------------------------- تنسيقات -------------------------

    def order_text(self, o: sqlite3.Row) -> str:
        method = (
            "⭐ Telegram Stars"
            if o["method"] == "stars"
            else f"💰 USDT ({o['network']})"
        )
        pay = f"{o['stars']} ⭐" if o["method"] == "stars" else f"{o['pay_amount']:.2f} USDT"
        uname = f"@{o['username']}" if o["username"] else "بدون يوزرنيم"
        lines = [
            f"🧾 الطلب: {order_ref(o['id'])}",
            f"👤 العميل: {o['full_name'] or 'بدون اسم'} ({uname}) — ID: {o['user_id']}",
            f"💵 قيمة الشراء: ${o['usd_amount']:.2f}",
            f"💳 طريقة الدفع: {method}",
            f"💰 المطلوب: {pay}",
            f"🔗 رابط الطلب: {o['link']}",
        ]
        if o["txid"]:
            lines.append(f"🧾 TxID: {o['txid']}")
        if o["reject_reason"]:
            lines.append(f"📝 سبب الرفض: {o['reject_reason']}")
        lines.append(f"📌 الحالة: {STATUS_LABELS.get(o['status'], o['status'])}")
        lines.append(f"🕒 {fmt_ts(o['created_at'])}")
        return "\n".join(lines)

    def compact_order_line(self, o: sqlite3.Row) -> str:
        pay = f"{o['stars']} ⭐" if o["method"] == "stars" else f"{o['pay_amount']:.2f} USDT"
        return (
            f"{order_ref(o['id'])} — ${o['usd_amount']:.2f} — {pay}\n"
            f"   {STATUS_LABELS.get(o['status'], o['status'])}"
        )

    # ------------------------- إشعارات -------------------------

    def notify_admins(self, text: str, reply_markup: dict | None = None) -> None:
        for aid in self.cfg.admin_ids:
            try:
                if reply_markup:
                    self.tg.send_message(aid, text, reply_markup=reply_markup)
                else:
                    self.tg.send_message(aid, text)
            except Exception as exc:
                print(f"⚠️ فشل إشعار الأدمن {aid}: {exc}")

    def notify_admins_review(self, o: sqlite3.Row) -> None:
        oid = o["id"]
        kb = {
            "inline_keyboard": [
                [
                    {"text": "✅ تأكيد الدفع", "callback_data": f"adm:confirm:{oid}"},
                    {"text": "❌ رفض", "callback_data": f"adm:reject:{oid}"},
                ]
            ]
        }
        self.notify_admins(
            f"🆕 طلب بانتظار مراجعة التحويل\n\n{self.order_text(o)}", kb
        )

    def notify_admins_paid(self, o: sqlite3.Row, via: str) -> None:
        oid = o["id"]
        kb = {
            "inline_keyboard": [
                [
                    {
                        "text": "💳 تم الدفع في Google Play",
                        "callback_data": f"adm:complete:{oid}",
                    }
                ],
                [
                    {
                        "text": "↩️ استرجاع وإلغاء",
                        "callback_data": f"adm:refund:{oid}",
                    }
                ],
            ]
        }
        self.notify_admins(
            f"💳 طلب مدفوع ({via}) — جاهز للتنفيذ\n\n{self.order_text(o)}", kb
        )

    # ------------------------- بدء طلب جديد -------------------------

    def start_new_order(self, chat_id: int, uid: int) -> None:
        self.states[uid] = {"step": "amount", "data": {}}
        self.tg.send_message(
            chat_id,
            "🛒 طلب جديد\n\n"
            f"أرسل قيمة الشراء في Google Play بالدولار الأمريكي (مثال: 10)\n"
            f"الحد الأدنى ${self.cfg.min_usd:.0f} — الحد الأعلى ${self.cfg.max_usd:.0f}\n\n"
            "أرسل /cancel للإلغاء.",
        )

    def ask_link(self, chat_id: int) -> None:
        self.tg.send_message(
            chat_id,
            "🔗 الحين أرسل لك **رابط طلب الدفع** للطلب:\n\n"
            "كيف تجيبه من Google Play:\n"
            "1) افتح Google Play واختر المنتج/العملية.\n"
            "2) اختر طريقة الدفع ثم «اطلب من شخص آخر أن يدفع» (Ask someone else to pay).\n"
            "3) انسخ الرابط وأرسله هنا.\n\n"
            "أرسل /cancel للإلغاء.".replace("**", ""),
        )

    def ask_method(self, chat_id: int) -> None:
        kb = {
            "inline_keyboard": [
                [
                    {"text": "💰 USDT (TRC20)", "callback_data": "method:crypto"},
                    {"text": "⭐ Telegram Stars", "callback_data": "method:stars"},
                ]
            ]
        }
        self.tg.send_message(chat_id, "💳 اختر طريقة الدفع:", reply_markup=kb)

    # ------------------------- معالجة نصوص الحالات -------------------------

    def handle_state_text(self, msg: dict, uid: int, chat_id: int, text: str) -> None:
        state = self.states.get(uid)
        if not state:
            return
        step = state["step"]
        data = state["data"]

        if step == "amount":
            value = parse_amount(text)
            if value is None or value < self.cfg.min_usd or value > self.cfg.max_usd:
                self.tg.send_message(
                    chat_id,
                    f"⚠️ أدخل مبلغاً صحيحاً بين ${self.cfg.min_usd:.0f} و ${self.cfg.max_usd:.0f}.",
                )
                return
            data["usd"] = value
            state["step"] = "link"
            self.ask_link(chat_id)

        elif step == "link":
            if not is_valid_payment_link(text):
                self.tg.send_message(
                    chat_id,
                    "⚠️ الرابط غير صالح. لازم يكون رابط https من Google Play (نطاق google.com).\n"
                    "جرّب مرة ثانية أو أرسل /cancel.",
                )
                return
            data["link"] = text
            state["step"] = "method"
            self.ask_method(chat_id)

        elif step == "txid":
            if not is_valid_txid(text):
                self.tg.send_message(
                    chat_id,
                    "⚠️ رقم العملية (TxID) غير صالح. انسخه من محفظتك أو من المستكشف وأرسله مرة ثانية.",
                )
                return
            oid = data["order_id"]
            order = get_order(oid)
            if not order or order["status"] != "awaiting_tx":
                self.states.pop(uid, None)
                self.tg.send_message(chat_id, "⚠️ هذا الطلب لم يعد بانتظار التحويل.")
                return
            update_order(oid, txid=text.strip(), status="pending_review")
            self.states.pop(uid, None)
            self.tg.send_message(
                chat_id,
                "⏳ تم استلام رقم العملية، وجاري التحقق من التحويل.\n"
                "بنبلغك أول ما يتم التأكيد.",
            )
            self.notify_admins_review(get_order(oid))

        elif step == "method":
            self.tg.send_message(
                chat_id, "👆 اختر طريقة الدفع من الأزرار فوق، أو أرسل /cancel للإلغاء."
            )

    # ------------------------- اختيار طريقة الدفع -------------------------

    def on_method_choice(self, uid: int, chat_id: int, method: str,
                         cb_id: str, mid: int | None) -> None:
        state = self.states.get(uid)
        if not state or state["step"] != "method":
            self.tg.answer_callback(cb_id, "انتهت صلاحية هذه الخطوة.", alert=True)
            return
        user = state["data"].get("user") or {}
        if user.get("id") != uid:
            pass

        data = state["data"]
        usd = data["usd"]
        link = data["link"]
        user_obj = {"id": uid, **data.get("user", {})}

        if method == "crypto":
            if not self.cfg.wallet:
                self.tg.answer_callback(
                    cb_id, "الدفع بالكريبتو غير متاح حالياً، اختر النجوم.", alert=True
                )
                return
            self.states.pop(uid, None)
            o = create_order(user_obj, usd, link, "crypto", "awaiting_tx", self.cfg)
            self.tg.answer_callback(cb_id, "تم إنشاء الطلب")
            if mid and chat_id:
                self.tg.edit_message(
                    chat_id, mid, "💳 اخترت الدفع بـ USDT — تم إنشاء الطلب."
                )
            self.tg.send_message(
                chat_id,
                f"🧾 تم إنشاء الطلب {order_ref(o['id'])}\n\n"
                f"💵 قيمة الشراء: ${o['usd_amount']:.2f}\n"
                f"💰 المبلغ المطلوب بالضبط: {o['pay_amount']:.2f} USDT\n"
                f"🌐 الشبكة: {o['network']}\n"
                f"📬 العنوان:\n{o['wallet']}\n\n"
                f"⚠️ أرسل المبلغ بالضبط ({o['pay_amount']:.2f} USDT) لأن الكسور تميّز طلبك.\n"
                f"⏳ صلاحية الطلب: {self.cfg.timeout_min} دقيقة.\n\n"
                "بعد التحويل أرسل لي **رقم العملية (TxID)** هنا.".replace("**", ""),
            )
            self.states[uid] = {"step": "txid", "data": {"order_id": o["id"]}}

        elif method == "stars":
            self.states.pop(uid, None)
            o = create_order(user_obj, usd, link, "stars", "pending_payment", self.cfg)
            self.tg.answer_callback(cb_id, "جاري إنشاء الفاتورة...")
            if mid and chat_id:
                self.tg.edit_message(
                    chat_id, mid, f"⭐ اخترت الدفع بالنجوم — الطلب {order_ref(o['id'])}"
                )
            try:
                self.tg.send_invoice(
                    chat_id=chat_id,
                    title=f"تفعيل عملية Google Play — {order_ref(o['id'])}",
                    description=(
                        f"سداد قيمة شراء من Google Play بقيمة ${o['usd_amount']:.2f}.\n"
                        f"الطلب {order_ref(o['id'])} — {self.cfg.timeout_min} دقيقة صلاحية."
                    ),
                    payload=f"order:{o['id']}",
                    stars=int(o["stars"]),
                )
            except Exception as exc:
                update_order(o["id"], status="cancelled", reject_reason="فشل إنشاء الفاتورة")
                self.tg.send_message(chat_id, f"⚠️ تعذر إنشاء فاتورة النجوم: {exc}")
        else:
            self.tg.answer_callback(cb_id, "طريقة غير معروفة", alert=True)

    # ------------------------- أوامر المستخدم -------------------------

    def cmd_start(self, chat_id: int, user: dict) -> None:
        name = user.get("first_name") or "صديقي"
        self.tg.send_message(
            chat_id,
            f"هلا {name}! 👋\n"
            "أنا وسيط دفع لمتجر Google Play: تدفع لي، وأنا أسدد قيمة شراءك.\n\n"
            "اضغط «🛒 طلب جديد» للبدء.",
            reply_markup=USER_MENU,
        )

    def cmd_help(self, chat_id: int) -> None:
        self.tg.send_message(
            chat_id,
            "ℹ️ كيف يعمل البوت:\n\n"
            "1) اضغط 🛒 طلب جديد وأرسل قيمة الشراء بالدولار.\n"
            "2) أرسل رابط طلب الدفع من Google Play (Ask someone else to pay).\n"
            "3) اختر الدفع بـ USDT أو Telegram Stars.\n"
            "4) بعد ما نتأكد من الدفع، ننفذ العملية ونبلغك.\n\n"
            "أوامر: /orders طلباتي — /id آيديك — /cancel إلغاء العملية الحالية.\n"
            "ملاحظة: نحن وسيط مستقل وغير تابعين لشركة Google.",
        )

    def cmd_id(self, chat_id: int, user: dict) -> None:
        uname = f"@{user['username']}" if user.get("username") else "بدون يوزرنيم"
        name = " ".join(
            x for x in (user.get("first_name", ""), user.get("last_name", "")) if x
        ) or "بدون اسم"
        self.tg.send_message(
            chat_id,
            f"🆔 آيدي المستخدم: {user.get('id', 0)}\n"
            f"🆔 آيدي المحادثة: {chat_id}\n"
            f"📛 اليوزرنيم: {uname}\n"
            f"👤 الاسم: {name}",
        )

    def cmd_orders(self, chat_id: int, uid: int) -> None:
        with db() as conn:
            rows = conn.execute(
                "SELECT * FROM orders WHERE user_id = ? ORDER BY id DESC LIMIT 5", (uid,)
            ).fetchall()
        if not rows:
            self.tg.send_message(chat_id, "ما عندك أي طلبات بعد.")
            return
        self.tg.send_message(
            chat_id, "📦 آخر طلباتك:\n\n" + "\n\n".join(self.compact_order_line(r) for r in rows)
        )

    def cmd_cancel(self, chat_id: int, uid: int) -> None:
        if uid in self.states:
            self.states.pop(uid, None)
            self.tg.send_message(chat_id, "🗑 تم إلغاء العملية الحالية.", reply_markup=USER_MENU)
        else:
            self.tg.send_message(chat_id, "ما فيه عملية جارية حالياً.", reply_markup=USER_MENU)

    # ------------------------- أوامر الأدمن -------------------------

    def is_admin(self, uid: int) -> bool:
        return uid in self.cfg.admin_ids

    def cmd_admin(self, chat_id: int) -> None:
        self.tg.send_message(
            chat_id,
            "🛠 أوامر الأدمن:\n"
            "/pending — الطلبات التي تحتاج إجراء\n"
            "/order ORD-0001 — تفاصيل طلب\n"
            "/reject ORD-0001 [السبب] — رفض/استرجاع طلب\n"
            "/done ORD-0001 — تأكيد تنفيذ الطلب في Google Play\n"
            "/stats — إحصائيات",
        )

    def cmd_pending(self, chat_id: int) -> None:
        with db() as conn:
            rows = conn.execute(
                "SELECT * FROM orders WHERE status IN ('pending_review','paid') ORDER BY id DESC LIMIT 15"
            ).fetchall()
        if not rows:
            self.tg.send_message(chat_id, "✅ ما فيه طلبات معلّقة.")
            return
        self.tg.send_message(
            chat_id, "\n\n".join(self.order_text(r) for r in rows)
        )

    def cmd_order(self, chat_id: int, args: list[str]) -> None:
        if not args:
            self.tg.send_message(chat_id, "اكتب رقم الطلب مثال: /order ORD-0001")
            return
        oid = parse_order_ref(args[0])
        order = get_order(oid) if oid else None
        if not order:
            self.tg.send_message(chat_id, "❌ الطلب غير موجود.")
            return
        self.tg.send_message(chat_id, self.order_text(order))

    def cmd_stats(self, chat_id: int) -> None:
        with db() as conn:
            rows = conn.execute(
                "SELECT status, COUNT(*) AS c FROM orders GROUP BY status"
            ).fetchall()
            total = conn.execute("SELECT COUNT(*) AS c FROM orders").fetchone()["c"]
            revenue = conn.execute(
                "SELECT COALESCE(SUM(total_usd), 0) AS s FROM orders WHERE status = 'completed'"
            ).fetchone()["s"]
        lines = ["📊 إحصائيات الطلبات:"]
        for r in rows:
            lines.append(f"- {STATUS_LABELS.get(r['status'], r['status'])}: {r['c']}")
        lines.append(f"الإجمالي: {total}")
        lines.append(f"إجمالي قيمة الطلبات المكتملة: ${revenue:.2f}")
        self.tg.send_message(chat_id, "\n".join(lines))

    def cmd_reject(self, chat_id: int, args: list[str]) -> None:
        if not args:
            self.tg.send_message(chat_id, "الاستخدام: /reject ORD-0001 [السبب]")
            return
        oid = parse_order_ref(args[0])
        order = get_order(oid) if oid else None
        if not order:
            self.tg.send_message(chat_id, "❌ الطلب غير موجود.")
            return
        reason = " ".join(args[1:]) or "لم يتم التحقق من الدفع"
        self.admin_reject(order, reason, by="الأدمن", edit=None)

    def cmd_done(self, chat_id: int, args: list[str]) -> None:
        if not args:
            self.tg.send_message(chat_id, "الاستخدام: /done ORD-0001")
            return
        oid = parse_order_ref(args[0])
        order = get_order(oid) if oid else None
        if not order:
            self.tg.send_message(chat_id, "❌ الطلب غير موجود.")
            return
        if order["status"] != "paid":
            self.tg.send_message(chat_id, "⚠️ الطلب مو بحالة «تم الدفع».")
            return
        self.admin_complete(order, by="الأدمن", edit=None)

    # ------------------------- إجراءات الأدمن (أزرار) -------------------------

    def admin_confirm(self, order: sqlite3.Row, by: str, edit: tuple | None) -> None:
        if order["status"] != "pending_review":
            return
        oid = order["id"]
        update_order(oid, status="paid")
        fresh = get_order(oid)
        try:
            self.tg.send_message(
                fresh["user_id"],
                f"✅ تم تأكيد دفعتك للطلب {order_ref(oid)}.\n"
                "جاري تنفيذ العملية في Google Play ونبلغك فوراً.",
            )
        except Exception as exc:
            print(f"⚠️ تعذر إشعار العميل: {exc}")
        if edit:
            kb = {
                "inline_keyboard": [
                    [
                        {
                            "text": "💳 تم الدفع في Google Play",
                            "callback_data": f"adm:complete:{oid}",
                        }
                    ],
                    [
                        {
                            "text": "↩️ استرجاع وإلغاء",
                            "callback_data": f"adm:refund:{oid}",
                        }
                    ],
                ]
            }
            self.tg.edit_message(
                edit[0], edit[1],
                f"✅ تم تأكيد الدفع بواسطة {by}\n\n{self.order_text(fresh)}",
                reply_markup=kb,
            )
        else:
            self.notify_admins_paid(fresh, via=f"تأكيد {by}")

    def admin_complete(self, order: sqlite3.Row, by: str, edit: tuple | None) -> None:
        if order["status"] != "paid":
            return
        oid = order["id"]
        update_order(oid, status="completed")
        fresh = get_order(oid)
        try:
            self.tg.send_message(
                fresh["user_id"],
                f"🎉 تم تنفيذ طلبك {order_ref(oid)} في Google Play بنجاح!\n"
                "شكراً لثقتك فينا 🌹",
            )
        except Exception as exc:
            print(f"⚠️ تعذر إشعار العميل: {exc}")
        markup = {"inline_keyboard": []}
        if edit:
            self.tg.edit_message(
                edit[0], edit[1],
                f"🎉 تم التنفيذ في Google Play بواسطة {by}\n\n{self.order_text(fresh)}",
                reply_markup=markup,
            )

    def admin_reject(self, order: sqlite3.Row, reason: str, by: str,
                     edit: tuple | None) -> None:
        oid = order["id"]
        if order["status"] not in (
            "awaiting_tx", "pending_payment", "pending_review", "paid"
        ):
            if edit:
                self.tg.edit_message(edit[0], edit[1], self.order_text(order),
                                     reply_markup={"inline_keyboard": []})
            return
        refunded = False
        if order["method"] == "stars" and order["status"] == "paid" and order["charge_id"]:
            try:
                self.tg.refund_stars(order["user_id"], order["charge_id"])
                refunded = True
            except Exception as exc:
                print(f"⚠️ فشل استرجاع النجوم: {exc}")
        update_order(oid, status="rejected", reject_reason=reason)
        fresh = get_order(oid)
        msg = (
            f"❌ نعتذر، طلبك {order_ref(oid)} لم يكتمل.\n"
            f"السبب: {reason}\n"
        )
        if order["method"] == "stars" and refunded:
            msg += "↩️ تم استرجاع النجوم إلى حسابك تلقائياً."
        elif order["method"] == "crypto" and order["status"] in ("pending_review", "paid"):
            msg += "إذا كان المبلغ قد خُصم منك نتواصل معك للاسترجاع."
        try:
            self.tg.send_message(fresh["user_id"], msg)
        except Exception as exc:
            print(f"⚠️ تعذر إشعار العميل: {exc}")
        if edit:
            self.tg.edit_message(
                edit[0], edit[1],
                f"❌ تم الرفض بواسطة {by}\n\n{self.order_text(fresh)}",
                reply_markup={"inline_keyboard": []},
            )

    # ------------------------- Callbacks -------------------------

    def handle_callback(self, cq: dict) -> None:
        cb_id = cq.get("id", "")
        uid = cq.get("from", {}).get("id", 0)
        data = cq.get("data", "")
        msg = cq.get("message") or {}
        chat_id = msg.get("chat", {}).get("id")
        mid = msg.get("message_id")
        from_user = cq.get("from", {})
        by = "@" + from_user["username"] if from_user.get("username") else from_user.get("first_name", "أدمن")

        if data.startswith("method:"):
            self.on_method_choice(uid, chat_id, data.split(":", 1)[1], cb_id, mid)
            return

        if data.startswith("adm:"):
            if not self.is_admin(uid):
                self.tg.answer_callback(cb_id, "غير مصرح لك.", alert=True)
                return
            parts = data.split(":", 2)
            if len(parts) < 3:
                self.tg.answer_callback(cb_id)
                return
            action, ref = parts[1], parts[2]
            oid = parse_order_ref(ref)
            order = get_order(oid) if oid else None
            if not order:
                self.tg.answer_callback(cb_id, "الطلب غير موجود.", alert=True)
                return
            edit = (chat_id, mid) if chat_id and mid else None
            self.tg.answer_callback(cb_id)
            if action == "confirm":
                if order["status"] != "pending_review":
                    self.tg.answer_callback(cb_id, "الطلب مو بانتظار المراجعة.", alert=True)
                    return
                self.admin_confirm(order, by, edit)
            elif action == "complete":
                if order["status"] != "paid":
                    self.tg.answer_callback(cb_id, "الطلب مو بحالة «تم الدفع».", alert=True)
                    return
                self.admin_complete(order, by, edit)
            elif action == "reject":
                self.admin_reject(order, "لم يتم التحقق من الدفع", by, edit)
            elif action == "refund":
                self.admin_reject(order, "إلغاء من الإدارة", by, edit)
            return

        self.tg.answer_callback(cb_id)

    # ------------------------- Telegram Stars -------------------------

    def handle_pre_checkout(self, pq: dict) -> None:
        qid = pq.get("id", "")
        payload = pq.get("invoice_payload", "")
        ok = False
        error = "انتهت صلاحية الطلب، أنشئ طلباً جديداً."
        if payload.startswith("order:"):
            oid = parse_order_ref(payload.split(":", 1)[1])
            order = get_order(oid) if oid else None
            if order and order["status"] == "pending_payment" and \
                    pq.get("currency") == "XTR" and \
                    int(pq.get("total_amount", -1)) == int(order["stars"]):
                ok = True
        self.tg.answer_pre_checkout(qid, ok, error)

    def handle_successful_payment(self, msg: dict, sp: dict) -> None:
        chat_id = msg["chat"]["id"]
        payload = sp.get("invoice_payload", "")
        oid = parse_order_ref(payload.split(":", 1)[1]) if payload.startswith("order:") else None
        order = get_order(oid) if oid else None
        if not order or order["method"] != "stars":
            return
        if order["status"] == "paid":
            return  # تكرار تحديث؟ نتجاهل
        charge_id = sp.get("telegram_payment_charge_id", "")
        stars = int(sp.get("total_amount", order["stars"]))
        update_order(order["id"], status="paid", charge_id=charge_id, stars=stars)
        fresh = get_order(order["id"])
        self.tg.send_message(
            chat_id,
            f"✅ تم استلام دفعك ({stars} ⭐) للطلب {order_ref(order['id'])}.\n"
            "جاري تنفيذ العملية في Google Play ونبلغك فوراً.",
        )
        self.notify_admins_paid(fresh, via="Telegram Stars")

    # ------------------------- توجيه التحديثات -------------------------

    def handle_message(self, msg: dict) -> None:
        chat = msg.get("chat") or {}
        chat_id = chat.get("id")
        user = msg.get("from") or {}
        uid = user.get("id")
        if not chat_id or not uid:
            return
        # نجيب معلومات المستخدم لتخزينها مع الطلب
        if "successful_payment" in msg:
            self.handle_successful_payment(msg, msg["successful_payment"])
            return
        text = (msg.get("text") or "").strip()
        if not text:
            self.tg.send_message(chat_id, "أرسل نصاً أو استخدم الأزرار 👇", reply_markup=USER_MENU)
            return

        if text.startswith("/"):
            parts = text.split()
            cmd = parts[0][1:].split("@")[0].lower()
            args = parts[1:]
            if cmd == "start":
                self.states.pop(uid, None)
                self.cmd_start(chat_id, user)
            elif cmd == "help":
                self.cmd_help(chat_id)
            elif cmd == "orders":
                self.cmd_orders(chat_id, uid)
            elif cmd == "id":
                self.cmd_id(chat_id, user)
            elif cmd == "cancel":
                self.cmd_cancel(chat_id, uid)
            elif self.is_admin(uid) and cmd == "admin":
                self.cmd_admin(chat_id)
            elif self.is_admin(uid) and cmd == "pending":
                self.cmd_pending(chat_id)
            elif self.is_admin(uid) and cmd == "stats":
                self.cmd_stats(chat_id)
            elif self.is_admin(uid) and cmd == "order":
                self.cmd_order(chat_id, args)
            elif self.is_admin(uid) and cmd == "reject":
                self.cmd_reject(chat_id, args)
            elif self.is_admin(uid) and cmd == "done":
                self.cmd_done(chat_id, args)
            else:
                self.cmd_help(chat_id)
            return

        if text == "🛒 طلب جديد":
            self.start_new_order(chat_id, uid)
            return
        if text == "📦 طلباتي":
            self.cmd_orders(chat_id, uid)
            return
        if text == "ℹ️ المساعدة":
            self.cmd_help(chat_id)
            return

        state = self.states.get(uid)
        if state:
            # نخزن بيانات المستخدم مع الحالة قبل المعالجة
            state["data"]["user"] = {
                "first_name": user.get("first_name", ""),
                "last_name": user.get("last_name", ""),
                "username": user.get("username", ""),
            }
            self.handle_state_text(msg, uid, chat_id, text)
            return

        self.tg.send_message(
            chat_id,
            "افهم إنك تبغى تطلب خدمة 😊 اضغط «🛒 طلب جديد» أو /help.",
            reply_markup=USER_MENU,
        )

    def handle_update(self, update: dict) -> None:
        if "message" in update:
            self.handle_message(update["message"])
        elif "callback_query" in update:
            self.handle_callback(update["callback_query"])
        elif "pre_checkout_query" in update:
            self.handle_pre_checkout(update["pre_checkout_query"])

    # ------------------------- انتهاء صلاحية الطلبات -------------------------

    def expire_orders(self) -> None:
        ts = now_ts()
        with db() as conn:
            rows = conn.execute(
                "SELECT * FROM orders WHERE status IN ('awaiting_tx','pending_payment') "
                "AND expires_at > 0 AND expires_at < ?",
                (ts,),
            ).fetchall()
        for o in rows:
            update_order(o["id"], status="expired")
            try:
                self.tg.send_message(
                    o["user_id"],
                    f"⌛ انتهت صلاحية الطلب {order_ref(o['id'])}.\n"
                    "إذا تبغى تكمل، اضغط «🛒 طلب جديد».",
                )
            except Exception:
                pass

    # ------------------------- الحلقة الرئيسية -------------------------

    def print_startup_banner(self) -> None:
        me = self.tg.get_me()
        print(f"✅ يعمل الآن: @{me.get('username')}")
        if not self.cfg.admin_ids:
            print("⚠️ تحذير: ADMIN_IDS فاضي — ما راح توصلك إشعارات الطلبات!")
        if not self.cfg.wallet:
            print("ℹ️ ملاحظة: WALLET_TRC20 غير مضبوط — الدفع بالكريبتو معطّل حالياً.")

    def run(self) -> None:
        if self.cfg.webhook_url:
            self.run_webhook()
        else:
            self.run_polling()

    def run_polling(self) -> None:
        self.print_startup_banner()
        print("📡 الوضع: polling — اضغط Ctrl+C للإيقاف")

        offset = None
        while True:
            try:
                updates = self.tg.get_updates(offset, timeout=30)
                for update in updates:
                    offset = update["update_id"] + 1
                    try:
                        self.handle_update(update)
                    except Exception as exc:
                        print(f"⚠️ خطأ في معالجة تحديث: {exc}")
                try:
                    self.expire_orders()
                except Exception as exc:
                    print(f"⚠️ خطأ في فحص انتهاء الطلبات: {exc}")
            except urllib.error.HTTPError as exc:
                body = ""
                try:
                    body = exc.read().decode("utf-8", errors="replace")
                except Exception:
                    pass
                if exc.code == 409:
                    print("❌ تعارض (409): البوت شغّال من مكان ثاني، أو فيه webhook مفعّل.")
                elif exc.code == 401:
                    print("❌ التوكن غير صحيح (401). تأكد من TG_TOKEN في ملف .env")
                else:
                    print(f"⚠️ خطأ HTTP {exc.code}: {body or exc.reason}")
                time.sleep(3)
            except Exception as exc:
                print(f"⚠️ خطأ شبكة: {exc} — إعادة المحاولة بعد 3 ثوانٍ")
                time.sleep(3)

    # ------------------------- وضع الاستضافة (Webhook) -------------------------

    def run_webhook(self) -> None:
        self.print_startup_banner()
        endpoint = f"{self.cfg.webhook_url}/webhook"
        params: dict = {
            "url": endpoint,
            "allowed_updates": ["message", "callback_query", "pre_checkout_query"],
            "drop_pending_updates": False,
        }
        if self.cfg.webhook_secret:
            params["secret_token"] = self.cfg.webhook_secret
        self.tg.call("setWebhook", **params)
        print(f"📡 الوضع: webhook على {endpoint} (منفذ {self.cfg.port})")

        # فحص انتهاء صلاحية الطلبات كل 60 ثانية
        def expiry_loop() -> None:
            while True:
                time.sleep(60)
                try:
                    self.expire_orders()
                except Exception as exc:
                    print(f"⚠️ خطأ في فحص انتهاء الطلبات: {exc}")

        threading.Thread(target=expiry_loop, daemon=True).start()

        bot_self = self
        expected_secret = self.cfg.webhook_secret

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args) -> None:  # تقليل الضجيج
                pass

            def _plain(self, code: int, text: str) -> None:
                body = text.encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:  # فحص الصحة (Render يطلبه)
                self._plain(200, "ok")

            def do_POST(self) -> None:
                if self.path.rstrip("/") != "/webhook":
                    self._plain(404, "not found")
                    return
                if expected_secret:
                    got = self.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
                    if got != expected_secret:
                        self._plain(401, "unauthorized")
                        return
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    length = 0
                raw = self.rfile.read(length) if length > 0 else b""
                # نرد 200 فوراً ثم نعالج في الخلفية (تلجرام يتوقع رداً سريعاً)
                self._plain(200, "ok")
                try:
                    update = json.loads(raw.decode("utf-8"))
                except Exception:
                    return

                def process() -> None:
                    try:
                        bot_self.handle_update(update)
                    except Exception as exc:
                        print(f"⚠️ خطأ في معالجة تحديث: {exc}")

                threading.Thread(target=process, daemon=True).start()

        server = ThreadingHTTPServer(("0.0.0.0", self.cfg.port), Handler)
        try:
            server.serve_forever()
        finally:
            server.server_close()


def main() -> int:
    ensure_utf8_stdout()
    load_env_file()
    cfg = Config()
    if not cfg.token or ":" not in cfg.token:
        print("❌ لم يتم العثور على توكن صالح.")
        print("   افتح ملف .env ووضع TG_TOKEN=<التوكن من @BotFather>")
        return 1
    init_db()
    try:
        Bot(cfg).run()
    except KeyboardInterrupt:
        print("\n👋 تم إيقاف البوت.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
