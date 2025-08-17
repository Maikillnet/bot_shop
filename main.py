import asyncio
import os
import json
import uuid
from dataclasses import dataclass
from datetime import datetime, UTC, timedelta
from typing import Optional, List, Tuple

import aiosqlite
import aiohttp
from aiogram import Bot, Dispatcher, F, Router
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    Message, CallbackQuery,
    InputMediaPhoto, InputMediaVideo
)
from aiogram.utils.keyboard import InlineKeyboardBuilder
from aiogram.client.default import DefaultBotProperties
from aiogram.exceptions import TelegramBadRequest
from dotenv import load_dotenv

# ==========================
# Config
# ==========================
load_dotenv()
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",") if x}
STORE_NAME = os.getenv("STORE_NAME", "Shop")
CURRENCY = os.getenv("CURRENCY", "RUB")

# YooKassa
YOOKASSA_SHOP_ID = os.getenv("YOOKASSA_SHOP_ID", "")
YOOKASSA_SECRET_KEY = os.getenv("YOOKASSA_SECRET_KEY", "")

if not BOT_TOKEN:
    raise SystemExit("BOT_TOKEN не указан")

DB = "shop.db"

# ==========================
# Status map (в БД — коды, пользователю — русский)
# ==========================
STATUS_MAP = {
    "pending": "Ожидает модератора",
    "shipping": "Доставляется",
    "ready": "Готов к получению",
    "done": "Выполнен",
    "cancelled": "Отменён",
}
ORDER_FLOW = ["pending", "shipping", "ready", "done"]

def human_status(code: str) -> str:
    return STATUS_MAP.get(code, code)

# ==========================
# Utils
# ==========================
def price_to_cents(s: str) -> int:
    s = (s or "").replace(",", ".").strip()
    return int(round(float(s) * 100))

def cents_to_price(c: int) -> str:
    return f"{c/100:.2f} {CURRENCY}"

def is_admin(uid: int) -> bool:
    return uid in ADMIN_IDS

async def safe_edit(message, text: str, reply_markup=None, parse_mode: Optional[ParseMode]=None):
    try:
        if getattr(message, "text", None) is not None:
            await message.edit_text(text, reply_markup=reply_markup, parse_mode=parse_mode)
        elif getattr(message, "caption", None) is not None or getattr(message, "photo", None) or getattr(message, "video", None):
            await message.edit_caption(text, reply_markup=reply_markup, parse_mode=parse_mode)
        else:
            await message.answer(text, reply_markup=reply_markup, parse_mode=parse_mode)
    except TelegramBadRequest:
        await message.answer(text, reply_markup=reply_markup, parse_mode=parse_mode)

# ==========================
# YooKassa helpers (СБП)
# ==========================
API_BASE = "https://api.yookassa.ru/v3"

async def yk_create_payment(session: aiohttp.ClientSession, amount_rub: str, description: str, return_url: str) -> dict:
    """
    Создаёт платёж по СБП. Возвращает JSON ответа YooKassa.
    """
    payload = {
        "amount": {"value": amount_rub, "currency": "RUB"},
        "capture": True,
        "description": description,
        "confirmation": {
            "type": "redirect",
            "return_url": return_url
        },
        "payment_method_data": {"type": "sbp"}
    }
    headers = {
        "Idempotence-Key": str(uuid.uuid4()),
        "Content-Type": "application/json"
    }
    async with session.post(
        f"{API_BASE}/payments",
        json=payload,
        headers=headers,
        auth=aiohttp.BasicAuth(YOOKASSA_SHOP_ID, YOOKASSA_SECRET_KEY)
    ) as r:
        r.raise_for_status()
        return await r.json()

async def yk_get_payment(session: aiohttp.ClientSession, payment_id: str) -> dict:
    async with session.get(
        f"{API_BASE}/payments/{payment_id}",
        auth=aiohttp.BasicAuth(YOOKASSA_SHOP_ID, YOOKASSA_SECRET_KEY)
    ) as r:
        r.raise_for_status()
        return await r.json()

# ==========================
# DB schema + миграции
# ==========================
SCHEMA = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS products(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    category TEXT NOT NULL,
    price_cents INTEGER NOT NULL,
    stock INTEGER NOT NULL DEFAULT 0,
    description TEXT,
    photo_file_id TEXT,
    video_file_id TEXT,
    is_active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cart_items(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    product_id INTEGER NOT NULL,
    qty INTEGER NOT NULL,
    UNIQUE(user_id, product_id)
);

CREATE TABLE IF NOT EXISTS orders(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    items_json TEXT NOT NULL,
    total_cents INTEGER NOT NULL,
    name TEXT,
    phone TEXT,
    address TEXT,
    payment_method TEXT,      -- 'cod' | 'crypto' | 'sbp'
    note TEXT,
    created_at TEXT NOT NULL,
    status TEXT NOT NULL,
    cancelled_at TEXT,        -- timestamp отмены (UTC ISO) или NULL
    yk_payment_id TEXT,       -- id платежа YooKassa (для СБП)
    is_paid INTEGER NOT NULL DEFAULT 0 -- 1 если оплачено
);

CREATE TABLE IF NOT EXISTS pages(
    key TEXT PRIMARY KEY,     -- 'delivery' | 'wholesale' | 'about' | 'contacts'
    content TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS settings(
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

async def _ensure_columns(db: aiosqlite.Connection):
    cur = await db.execute("PRAGMA table_info(orders)")
    cols = [row[1] for row in await cur.fetchall()]
    if "cancelled_at" not in cols:
        try:
            await db.execute("ALTER TABLE orders ADD COLUMN cancelled_at TEXT")
        except Exception:
            pass
    if "yk_payment_id" not in cols:
        try:
            await db.execute("ALTER TABLE orders ADD COLUMN yk_payment_id TEXT")
        except Exception:
            pass
    if "is_paid" not in cols:
        try:
            await db.execute("ALTER TABLE orders ADD COLUMN is_paid INTEGER NOT NULL DEFAULT 0")
        except Exception:
            pass
    await db.commit()

async def init_db():
    async with aiosqlite.connect(DB) as db:
        await db.executescript(SCHEMA)
        await _ensure_columns(db)
        for k, v in {
            "delivery": "✈️ <b>Условия доставки</b>\n— По городу: в день заказа.\n— По России СДЭК: 2–4 дня.\n\nЕсть примерочное вскрытие, гарантия 14 дней.",
            "wholesale": "📦 <b>Оптовый прайс</b>\nНапишите менеджеру: @Nikita_Kozmin\n\nОт 5 единиц — скидки.",
            "about": f"❓ <b>О магазине</b>\n{STORE_NAME} — продаём гаджеты 2+ года. Работаем официально, выдаём чек.",
            "contacts": "📬 <b>Контакты</b>\nМенеджер: @Nikita_Kozmin\nТелефон: +7 (909) 063-38-18"
        }.items():
            await db.execute("INSERT OR IGNORE INTO pages(key,content) VALUES(?,?)", (k, v))
        await db.execute(
            "INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)",
            ("start_text", f"👋 Добро пожаловать в {STORE_NAME}!\nМы продаём наушники AirPods и часы Watch.\n\n✅ Даём гарантию.\nВыбирай категорию — или сразу в корзину.")
        )
        await db.commit()

# ==========================
# DAL
# ==========================
@dataclass
class Product:
    id: int
    title: str
    category: str
    price_cents: int
    stock: int
    description: Optional[str]
    photo_file_id: Optional[str]
    video_file_id: Optional[str]
    is_active: int

async def get_cart_count(uid: int) -> int:
    async with aiosqlite.connect(DB) as db:
        cur = await db.execute("SELECT COALESCE(SUM(qty),0) FROM cart_items WHERE user_id=?", (uid,))
        return (await cur.fetchone())[0] or 0

async def get_categories_with_counts() -> List[Tuple[str,int]]:
    async with aiosqlite.connect(DB) as db:
        cur = await db.execute("""
            SELECT category, COUNT(*) FROM products
            WHERE is_active=1
            GROUP BY category ORDER BY category
        """)
        return await cur.fetchall()

async def search_products(q: str) -> List[Product]:
    q = f"%{q}%"
    async with aiosqlite.connect(DB) as db:
        cur = await db.execute("""
            SELECT id,title,category,price_cents,stock,description,photo_file_id,video_file_id,is_active
            FROM products
            WHERE is_active=1 AND (title LIKE ? OR description LIKE ? OR category LIKE ?)
            ORDER BY id DESC
        """, (q,q,q))
        rows = await cur.fetchall()
    return [Product(*r) for r in rows]

async def products_by_category(cat: str) -> List[Product]:
    async with aiosqlite.connect(DB) as db:
        cur = await db.execute("""
            SELECT id,title,category,price_cents,stock,description,photo_file_id,video_file_id,is_active
            FROM products WHERE is_active=1 AND category=? ORDER BY id DESC
        """, (cat,))
        rows = await cur.fetchall()
    return [Product(*r) for r in rows]

async def get_product(pid: int) -> Optional[Product]:
    async with aiosqlite.connect(DB) as db:
        cur = await db.execute("""
            SELECT id,title,category,price_cents,stock,description,photo_file_id,video_file_id,is_active
            FROM products WHERE id=?
        """, (pid,))
        r = await cur.fetchone()
    return Product(*r) if r else None

async def add_product(data: dict) -> int:
    async with aiosqlite.connect(DB) as db:
        cur = await db.execute("""
            INSERT INTO products(title,category,price_cents,stock,description,photo_file_id,video_file_id,is_active,created_at)
            VALUES(?,?,?,?,?,?,?,1,?)
        """, (data["title"], data["category"], data["price_cents"], data["stock"],
              data.get("description"), data.get("photo_file_id"), data.get("video_file_id"),
              datetime.now(UTC).isoformat()))
        await db.commit()
        return cur.lastrowid

async def upd_product(pid: int, **fields):
    if not fields: return
    keys = ", ".join(f"{k}=?" for k in fields.keys())
    vals = list(fields.values()) + [pid]
    async with aiosqlite.connect(DB) as db:
        await db.execute(f"UPDATE products SET {keys} WHERE id=?", vals)
        await db.commit()

async def toggle_product(pid: int):
    async with aiosqlite.connect(DB) as db:
        await db.execute("UPDATE products SET is_active=1-is_active WHERE id=?", (pid,))
        await db.commit()

async def del_product(pid: int):
    async with aiosqlite.connect(DB) as db:
        await db.execute("DELETE FROM products WHERE id=?", (pid,))
        await db.commit()

# Cart
async def cart_add(uid:int, pid:int, qty:int=1):
    async with aiosqlite.connect(DB) as db:
        try:
            await db.execute("INSERT INTO cart_items(user_id,product_id,qty) VALUES(?,?,?)", (uid,pid,qty))
        except aiosqlite.IntegrityError:
            await db.execute("UPDATE cart_items SET qty=qty+? WHERE user_id=? AND product_id=?", (qty,uid,pid))
        await db.commit()

async def cart_items(uid:int):
    async with aiosqlite.connect(DB) as db:
        cur = await db.execute("""
            SELECT c.product_id, c.qty, p.title, p.price_cents, p.stock
            FROM cart_items c JOIN products p ON p.id=c.product_id
            WHERE c.user_id=?
        """, (uid,))
        return await cur.fetchall()

async def cart_set(uid:int, pid:int, qty:int):
    async with aiosqlite.connect(DB) as db:
        if qty<=0:
            await db.execute("DELETE FROM cart_items WHERE user_id=? AND product_id=?", (uid,pid))
        else:
            await db.execute("UPDATE cart_items SET qty=? WHERE user_id=? AND product_id=?", (qty,uid,pid))
        await db.commit()

async def cart_clear(uid:int):
    async with aiosqlite.connect(DB) as db:
        await db.execute("DELETE FROM cart_items WHERE user_id=?", (uid,))
        await db.commit()

# Orders & pages & settings
async def create_order(uid:int, items:list, total:int, name:str, phone:str, address:str, pay:str, note:str) -> int:
    async with aiosqlite.connect(DB) as db:
        cur = await db.execute("""
            INSERT INTO orders(user_id,items_json,total_cents,name,phone,address,payment_method,note,created_at,status,cancelled_at,yk_payment_id,is_paid)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,NULL,0)
        """, (uid, json.dumps(items, ensure_ascii=False), total, name, phone, address, pay, note,
              datetime.now(UTC).isoformat(), "pending", None))
        oid = cur.lastrowid
        # уменьшить остатки
        for it in items:
            await db.execute("UPDATE products SET stock=MAX(stock-?,0) WHERE id=?", (it["qty"], it["product_id"]))
        await db.execute("DELETE FROM cart_items WHERE user_id=?", (uid,))
        await db.commit()
        return oid

async def set_order_payment_id(oid:int, yk_payment_id:str):
    async with aiosqlite.connect(DB) as db:
        await db.execute("UPDATE orders SET yk_payment_id=? WHERE id=?", (yk_payment_id, oid))
        await db.commit()

async def mark_order_paid(oid:int):
    async with aiosqlite.connect(DB) as db:
        await db.execute("UPDATE orders SET is_paid=1 WHERE id=?", (oid,))
        await db.commit()

async def get_order_payment(oid:int) -> Tuple[Optional[str], Optional[int], Optional[int]]:
    async with aiosqlite.connect(DB) as db:
        cur = await db.execute("SELECT yk_payment_id, user_id, total_cents FROM orders WHERE id=?", (oid,))
        row = await cur.fetchone()
    return (row[0], row[1], row[2]) if row else (None, None, None)

async def get_user_orders(uid:int, limit:int=20) -> List[tuple]:
    async with aiosqlite.connect(DB) as db:
        cur = await db.execute("""
            SELECT id, total_cents, payment_method, status, created_at, cancelled_at, note, is_paid
            FROM orders WHERE user_id=? ORDER BY id DESC
        """, (uid,))
        rows = await cur.fetchall()

    now = datetime.now(UTC)
    filtered = []
    for (oid, total, pay, status, created, cancelled_at, note, is_paid) in rows:
        if status == "cancelled" and cancelled_at:
            try:
                t = datetime.fromisoformat(cancelled_at)
            except Exception:
                t = now
            if (now - t) > timedelta(minutes=30):
                continue
        filtered.append((oid, total, pay, status, created, cancelled_at, note, is_paid))
        if len(filtered) >= limit:
            break
    return filtered

async def get_page(key:str) -> str:
    async with aiosqlite.connect(DB) as db:
        cur = await db.execute("SELECT content FROM pages WHERE key=?", (key,))
        r = await cur.fetchone()
        return r[0] if r else "—"

async def set_page(key:str, content:str):
    async with aiosqlite.connect(DB) as db:
        await db.execute("""
            INSERT INTO pages(key,content) VALUES(?,?)
            ON CONFLICT(key) DO UPDATE SET content=excluded.content
        """, (key,content))
        await db.commit()

async def get_setting(key: str, default: Optional[str] = None) -> Optional[str]:
    async with aiosqlite.connect(DB) as db:
        cur = await db.execute("SELECT value FROM settings WHERE key=?", (key,))
        row = await cur.fetchone()
        return row[0] if row else default

async def set_setting(key: str, value: str):
    async with aiosqlite.connect(DB) as db:
        await db.execute("""
            INSERT INTO settings(key,value) VALUES(?,?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value
        """, (key, value))
        await db.commit()

# ----- Orders for admin -----
async def admin_list_orders(offset:int=0, limit:int=10):
    async with aiosqlite.connect(DB) as db:
        cur = await db.execute("""SELECT id, user_id, total_cents, payment_method, status, created_at
                                  FROM orders
                                  WHERE status != 'cancelled'
                                  ORDER BY id DESC LIMIT ? OFFSET ?""", (limit, offset))
        return await cur.fetchall()

async def admin_get_order(oid:int):
    async with aiosqlite.connect(DB) as db:
        cur = await db.execute("""SELECT id, user_id, items_json, total_cents, name, phone, address,
                                         payment_method, note, created_at, status, cancelled_at, is_paid
                                  FROM orders WHERE id=?""", (oid,))
        return await cur.fetchone()

async def admin_set_order_status(oid:int, status:str):
    async with aiosqlite.connect(DB) as db:
        await db.execute("UPDATE orders SET status=? WHERE id=?", (status, oid))
        await db.commit()

async def admin_cancel_order(oid:int, reason:str):
    now_iso = datetime.now(UTC).isoformat()
    async with aiosqlite.connect(DB) as db:
        cur = await db.execute("SELECT note FROM orders WHERE id=?", (oid,))
        row = await cur.fetchone()
        prev = row[0] if row else None
        new_note = (prev or "").strip()
        addon = f"[Отмена: {reason}]"
        new_note = f"{new_note}\n{addon}" if new_note else addon
        await db.execute("UPDATE orders SET status='cancelled', note=?, cancelled_at=? WHERE id=?",
                         (new_note, now_iso, oid))
        await db.commit()

# ==========================
# Keyboards
# ==========================
def kb_home(cart_cnt:int=0):
    kb = InlineKeyboardBuilder()
    kb.button(text="📁 Категории", callback_data="cats")
    kb.button(text=f"🛒 Корзина ({cart_cnt})", callback_data="cart")
    kb.button(text="🔎 Поиск", callback_data="search")
    kb.button(text="🧾 История заказов", callback_data="orders")
    kb.button(text="✈️ Условия доставки", callback_data="page:delivery")
    kb.button(text="📄 Оптовый прайс", callback_data="page:wholesale")
    kb.button(text="❓ О магазине", callback_data="page:about")
    kb.button(text="📬 Контакты", callback_data="page:contacts")
    kb.adjust(2,1,1,2,2)
    return kb.as_markup()

def kb_categories(cats: List[Tuple[str,int]]):
    kb = InlineKeyboardBuilder()
    for cat, cnt in cats:
        kb.button(text=f"📂 {cat} ({cnt})", callback_data=f"cat:{cat}")
    kb.button(text="⬅️ Назад", callback_data="home")
    kb.adjust(1,1)
    return kb.as_markup()

def kb_products_list(items: List[Product], page:int, per:int, cat:str):
    start = page*per
    view = items[start:start+per]
    kb = InlineKeyboardBuilder()
    for p in view:
        kb.button(text=f"{p.title} • {cents_to_price(p.price_cents)}", callback_data=f"prod:{p.id}")
    nav = []
    if page>0: nav.append(("⬅️", f"plist:{cat}:{page-1}"))
    if start+per < len(items): nav.append(("➡️", f"plist:{cat}:{page+1}"))
    for t,d in nav: kb.button(text=t, callback_data=d)
    kb.button(text="⬅️ Категории", callback_data="cats")
    kb.adjust(1, len(nav) or 1, 1)
    return kb.as_markup()

def kb_product(p: Product):
    kb = InlineKeyboardBuilder()
    kb.button(text="🧺 В корзину", callback_data=f"cart:add:{p.id}")
    kb.button(text="🛒 Корзина", callback_data="cart")
    kb.button(text="⬅️ К категории", callback_data=f"cat:{p.category}")
    kb.adjust(1,1,1)
    return kb.as_markup()

def kb_cart(items, page=0, per=5):
    start = page*per
    view = items[start:start+per]
    kb = InlineKeyboardBuilder()
    for (pid, qty, title, price_cents, stock) in view:
        kb.button(text="➖", callback_data=f"cart:dec:{pid}")
        kb.button(text=f"{title} x{qty}", callback_data="noop")
        kb.button(text="➕", callback_data=f"cart:inc:{pid}")
    if page>0: kb.button(text="⬅️", callback_data=f"cart:page:{page-1}")
    if start+per < len(items): kb.button(text="➡️", callback_data=f"cart:page:{page+1}")
    kb.button(text="🧹 Очистить", callback_data="cart:clear")
    kb.button(text="✅ Оформить", callback_data="checkout:start")
    kb.button(text="⬅️ Меню", callback_data="home")
    kb.adjust(3, 2, 2, 1)
    return kb.as_markup()

def kb_payments():
    kb = InlineKeyboardBuilder()
    kb.button(text="🚚 При получении", callback_data="pay:cod")
    kb.button(text="🏦 СБП (YooKassa)", callback_data="pay:sbp")
    kb.button(text="🌐 Crypto", callback_data="pay:crypto")
    kb.button(text="⬅️ Назад", callback_data="checkout:back")
    kb.adjust(1,1,1,1)
    return kb.as_markup()

def kb_admin():
    kb = InlineKeyboardBuilder()
    kb.button(text="➕ Добавить товар", callback_data="admin:add")
    kb.button(text="📦 Список товаров", callback_data="admin:list:0")
    kb.button(text="📝 Страницы (доставка/опт/о нас/контакты)", callback_data="admin:pages")
    kb.button(text="⚙️ Настройки/тексты", callback_data="admin:settings")
    kb.button(text="📬 Заказы", callback_data="admin:orders:0")
    kb.adjust(2,2,1,1,1)
    return kb.as_markup()

def kb_admin_page_keys():
    kb = InlineKeyboardBuilder()
    for k,t in [("delivery","✈️ Условия доставки"),("wholesale","📄 Оптовый прайс"),
                ("about","❓ О магазине"),("contacts","📬 Контакты")]:
        kb.button(text=t, callback_data=f"admin:editpage:{k}")
    kb.button(text="⬅️ Админ", callback_data="admin:home")
    kb.adjust(1,1,1,1,1)
    return kb.as_markup()

def kb_admin_product(pid:int, active:int):
    kb = InlineKeyboardBuilder()
    kb.button(text="✏️ Название", callback_data=f"admin:edit:title:{pid}")
    kb.button(text="💰 Цена", callback_data=f"admin:edit:price:{pid}")
    kb.button(text="📦 Остаток", callback_data=f"admin:edit:stock:{pid}")
    kb.button(text="🏷 Категория", callback_data=f"admin:edit:cat:{pid}")
    kb.button(text="📝 Описание", callback_data=f"admin:edit:desc:{pid}")
    kb.button(text="🔁 Вкл/Выкл", callback_data=f"admin:toggle:{pid}")
    kb.button(text="🗑 Удалить", callback_data=f"admin:delete:{pid}")
    kb.button(text="⬅️ К списку", callback_data="admin:list:0")
    kb.adjust(2,2,2,2)
    return kb.as_markup()

def kb_sbp(payment_url: str, oid: int):
    kb = InlineKeyboardBuilder()
    kb.button(text="💳 Оплатить по СБП", url=payment_url)
    kb.button(text="🔁 Проверить оплату", callback_data=f"sbp:check:{oid}")
    kb.button(text="⬅️ Меню", callback_data="home")
    kb.adjust(1,1,1)
    return kb.as_markup()

# ==========================
# FSM
# ==========================
class Add(StatesGroup):
    category = State()
    title = State()
    price = State()
    stock = State()
    description = State()
    media = State()
    confirm = State()

class Search(StatesGroup):
    query = State()

class EditProduct(StatesGroup):
    title = State()
    price = State()
    stock = State()
    category = State()
    description = State()

class Checkout(StatesGroup):
    name = State()
    phone = State()
    address = State()
    note = State()
    pay = State()

class PageEdit(StatesGroup):
    key = State()
    content = State()

class SettingEdit(StatesGroup):
    key = State()
    value = State()

class OrderCancel(StatesGroup):
    oid = State()
    reason = State()

# ==========================
# Routers
# ==========================
pub = Router()
adm = Router()

# ===== Public
@pub.message(CommandStart())
async def start(m: Message, bot: Bot):
    cnt = await get_cart_count(m.from_user.id)
    start_text = await get_setting("start_text",
        f"👋 Добро пожаловать в {STORE_NAME}!\nМы продаём наушники AirPods и часы Watch.\n\n✅ Даём гарантию.\nВыбирай категорию — или сразу в корзину.")
    await m.answer(start_text, reply_markup=kb_home(cnt))

@pub.message(Command("admin"))
async def admin_entry(m: Message):
    if not is_admin(m.from_user.id): return
    await m.answer("Админ-панель:", reply_markup=kb_admin())

@pub.callback_query(F.data == "home")
async def cb_home(c: CallbackQuery):
    cnt = await get_cart_count(c.from_user.id)
    await safe_edit(c.message, f"Главное меню {STORE_NAME}:", reply_markup=kb_home(cnt), parse_mode=ParseMode.HTML)
    await c.answer()

@pub.callback_query(F.data == "cats")
async def cb_cats(c: CallbackQuery):
    cats = await get_categories_with_counts()
    if not cats:
        await safe_edit(c.message, "Категории пусты. Попросите администратора добавить товары.",
                        reply_markup=kb_home(await get_cart_count(c.from_user.id)))
        return
    await safe_edit(c.message, "Выберите категорию:", reply_markup=kb_categories(cats))
    await c.answer()

@pub.callback_query(F.data.startswith("cart:add:"))
async def cb_cart_add(c: CallbackQuery):
    pid = int(c.data.split(":")[2])
    p = await get_product(pid)
    if not p or not p.is_active:
        await c.answer("Товар недоступен", show_alert=True)
        return
    if p.stock <= 0:
        await c.answer("Нет в наличии", show_alert=True)
        return
    await cart_add(c.from_user.id, pid, 1)
    await c.answer("Добавлено в корзину! ✅")

@pub.callback_query(F.data.startswith("cat:"))
async def cb_cat(c: CallbackQuery):
    cat = c.data.split(":",1)[1]
    items = await products_by_category(cat)
    if not items:
        await c.answer("Пока пусто", show_alert=True); return
    await safe_edit(c.message, f"{cat}", reply_markup=kb_products_list(items, page=0, per=8, cat=cat))
    await c.answer()

@pub.callback_query(F.data.startswith("plist:"))
async def cb_plist(c: CallbackQuery):
    _, cat, page = c.data.split(":")
    page = int(page)
    items = await products_by_category(cat)
    await safe_edit(c.message, f"{cat}", reply_markup=kb_products_list(items, page=page, per=8, cat=cat))
    await c.answer()

@pub.callback_query(F.data.startswith("prod:"))
async def cb_prod(c: CallbackQuery):
    pid = int(c.data.split(":")[1])
    p = await get_product(pid)
    if not p or not p.is_active:
        await c.answer("Недоступно", show_alert=True); return
    caption = (f"<b>{p.title}</b>\n"
               f"Категория: {p.category}\n"
               f"Цена: {cents_to_price(p.price_cents)}\n"
               f"⚠️ Осталось: {p.stock}\n\n"
               f"{p.description or ''}")
    try:
        if p.video_file_id:
            await c.message.edit_media(InputMediaVideo(media=p.video_file_id, caption=caption, parse_mode=ParseMode.HTML),
                                       reply_markup=kb_product(p))
        elif p.photo_file_id:
            await c.message.edit_media(InputMediaPhoto(media=p.photo_file_id, caption=caption, parse_mode=ParseMode.HTML),
                                       reply_markup=kb_product(p))
        else:
            await safe_edit(c.message, caption, reply_markup=kb_product(p), parse_mode=ParseMode.HTML)
    except Exception:
        if p.video_file_id:
            await c.message.answer_video(p.video_file_id, caption=caption, parse_mode=ParseMode.HTML, reply_markup=kb_product(p))
        elif p.photo_file_id:
            await c.message.answer_photo(p.photo_file_id, caption=caption, parse_mode=ParseMode.HTML, reply_markup=kb_product(p))
        else:
            await c.message.answer(caption, parse_mode=ParseMode.HTML, reply_markup=kb_product(p))
    await c.answer()

# Поиск
class _Search(StatesGroup):
    query = State()

@pub.callback_query(F.data=="search")
async def cb_search(c: CallbackQuery, state:FSMContext):
    await state.set_state(_Search.query)
    await safe_edit(c.message, "🔎 Отправьте текстовый поисковый запрос…")
    await c.answer()

@pub.message(_Search.query)
async def on_search(m: Message, state:FSMContext):
    if not m.text:
        await m.answer("Нужен текстовый запрос 🙂", reply_markup=kb_home(await get_cart_count(m.from_user.id)))
        await state.clear()
        return
    q = (m.text or "").strip()
    if not q:
        await m.answer("Запрос пустой.", reply_markup=kb_home(await get_cart_count(m.from_user.id)))
        await state.clear()
        return
    res = await search_products(q)
    if not res:
        await m.answer("Ничего не найдено.", reply_markup=kb_home(await get_cart_count(m.from_user.id)))
        await state.clear(); return
    kb = InlineKeyboardBuilder()
    for p in res[:50]:
        kb.button(text=f"{p.title} • {cents_to_price(p.price_cents)}", callback_data=f"prod:{p.id}")
    kb.button(text="⬅️ Меню", callback_data="home")
    kb.adjust(1)
    await m.answer(f"Найдено: {len(res)}", reply_markup=kb.as_markup())
    await state.clear()

# Корзина
@pub.callback_query(F.data=="cart")
async def cb_cart(c: CallbackQuery):
    items = await cart_items(c.from_user.id)
    if not items:
        await c.answer("Корзина пуста", show_alert=True); return
    total = sum(q*price for _,q,_,price,_ in items)
    text = f"🛒 Корзина • позиций: {len(items)} • сумма: {cents_to_price(total)}"
    await safe_edit(c.message, text, reply_markup=kb_cart(items))
    await c.answer()

@pub.callback_query(F.data.startswith("cart:inc:"))
async def cb_cart_inc(c: CallbackQuery):
    pid = int(c.data.split(":")[2])
    for (p,q,_,_,_) in await cart_items(c.from_user.id):
        if p==pid:
            await cart_set(c.from_user.id, pid, q+1); break
    await cb_cart(c)

@pub.callback_query(F.data.startswith("cart:dec:"))
async def cb_cart_dec(c: CallbackQuery):
    pid = int(c.data.split(":")[2])
    for (p,q,_,_,_) in await cart_items(c.from_user.id):
        if p==pid:
            await cart_set(c.from_user.id, pid, q-1); break
    await cb_cart(c)

@pub.callback_query(F.data.startswith("cart:page:"))
async def cb_cart_page(c: CallbackQuery):
    items = await cart_items(c.from_user.id)
    try:
        page = int(c.data.split(":")[2])
    except Exception:
        page = 0
    total = sum(q*price for _,q,_,price,_ in items)
    text = f"🛒 Корзина • позиций: {len(items)} • сумма: {cents_to_price(total)}"
    await safe_edit(c.message, text, reply_markup=kb_cart(items, page=page))
    await c.answer()

@pub.callback_query(F.data=="cart:clear")
async def cb_cart_clear(c: CallbackQuery):
    await cart_clear(c.from_user.id)
    await safe_edit(c.message, "Корзина очищена.", reply_markup=kb_home(0))
    await c.answer()

# Оформление заказа
@pub.callback_query(F.data=="checkout:start")
async def checkout_start(c: CallbackQuery, state:FSMContext):
    items = await cart_items(c.from_user.id)
    if not items:
        await c.answer("Корзина пуста", show_alert=True); return
    await safe_edit(c.message, "🧾 Оформление заказа.\nВаше имя:")
    await state.set_state(Checkout.name); await c.answer()

@pub.message(Checkout.name)
async def checkout_name(m: Message, state:FSMContext):
    await state.update_data(name=(m.text or "").strip())
    await m.answer("Телефон (с кодом страны):")
    await state.set_state(Checkout.phone)

@pub.message(Checkout.phone)
async def checkout_phone(m: Message, state:FSMContext):
    await state.update_data(phone=(m.text or "").strip())
    await m.answer("Адрес доставки (улица, дом, город) или укажите «самовывоз»:")
    await state.set_state(Checkout.address)

@pub.message(Checkout.address)
async def checkout_address(m: Message, state:FSMContext):
    await state.update_data(address=(m.text or "").strip())
    await m.answer("Комментарий к заказу (опционально, либо «—»):")
    await state.set_state(Checkout.note)

@pub.message(Checkout.note)
async def checkout_note(m: Message, state:FSMContext):
    note = None if (m.text or "").strip()=="—" else (m.text or "").strip()
    await state.update_data(note=note)
    await m.answer("Выберите способ оплаты:", reply_markup=kb_payments())
    await state.set_state(Checkout.pay)

@pub.callback_query(Checkout.pay, F.data.startswith("pay:"))
async def checkout_pay(c: CallbackQuery, state:FSMContext, bot: Bot):
    pay = c.data.split(":")[1]  # cod | crypto | sbp
    data = await state.get_data()
    uid = c.from_user.id
    items = await cart_items(uid)
    if not items:
        await safe_edit(c.message, "Корзина пуста.", reply_markup=kb_home(0)); await state.clear(); return
    total = sum(q*price for _,q,_,price,_ in items)
    items_compact = [{"product_id": pid, "title": title, "qty": qty, "sum_cents": qty*price}
                     for (pid, qty, title, price, _) in items]

    oid = await create_order(uid, items_compact, total,
                       data.get("name",""), data.get("phone",""), data.get("address",""),
                       pay, data.get("note"))

    if pay == "sbp":
        if not (YOOKASSA_SHOP_ID and YOOKASSA_SECRET_KEY):
            await safe_edit(c.message, "❗️ СБП временно недоступен. Попробуйте другой способ оплаты.",
                            reply_markup=kb_home(await get_cart_count(uid)))
            await c.answer()
            return

        me = await bot.get_me()
        return_url = f"https://t.me/{me.username}"
        async with aiohttp.ClientSession() as session:
            try:
                resp = await yk_create_payment(session, f"{total/100:.2f}", f"Заказ #{oid}", return_url)
            except Exception as e:
                await safe_edit(c.message, f"Ошибка при создании платежа: {e}", reply_markup=kb_home(await get_cart_count(uid)))
                await c.answer()
                return

        payment_id = resp.get("id")
        confirmation = (resp.get("confirmation") or {})
        confirmation_url = confirmation.get("confirmation_url")

        if payment_id:
            await set_order_payment_id(oid, payment_id)

        text = (f"🧾 Заказ #{oid} на сумму <b>{cents_to_price(total)}</b>\n\n"
                "Оплатите по СБП по кнопке ниже. После оплаты нажмите «Проверить оплату».")
        await safe_edit(c.message, text, reply_markup=kb_sbp(confirmation_url, oid), parse_mode=ParseMode.HTML)
        # уведомим админа о новом заказе (ещё не оплачен)
        for aid in ADMIN_IDS:
            try:
                await bot.send_message(aid, f"🧾 Новый заказ #{oid} (СБП). Ожидает оплаты.")
            except Exception:
                pass
        await state.clear()
        await c.answer()
        return

    # остальные способы: просто создаём заказ как раньше
    text_lines = [
        f"🧾 <b>Новый заказ #{oid}</b>",
        *(f"• {it['title']} x{it['qty']} = {cents_to_price(it['sum_cents'])}" for it in items_compact),
        f"\nИтого: <b>{cents_to_price(total)}</b>",
        f"Оплата: {'Оплата при получении' if pay=='cod' else 'Crypto'}",
        f"Клиент: {data.get('name')}",
        f"Телефон: {data.get('phone')}",
        f"Адрес: {data.get('address')}",
        f"Комментарий: {data.get('note') or '—'}",
        f"User ID: {uid}"
    ]
    for aid in ADMIN_IDS:
        try:
            await bot.send_message(aid, "\n".join(text_lines), parse_mode=ParseMode.HTML)
        except Exception:
            pass
    await state.clear()
    await safe_edit(c.message, "✅ Заказ оформлен и передан администрации. Ожидайте, с вами свяжутся.",
                    reply_markup=kb_home(await get_cart_count(uid)))
    await c.answer()

@pub.callback_query(F.data.startswith("sbp:check:"))
async def sbp_check(c: CallbackQuery, bot: Bot):
    try:
        oid = int(c.data.split(":")[2])
    except Exception:
        await c.answer("Некорректный запрос", show_alert=True); return

    yk_id, owner_uid, total = await get_order_payment(oid)
    if not yk_id:
        await c.answer("Платёж не найден", show_alert=True); return
    if owner_uid != c.from_user.id and not is_admin(c.from_user.id):
        await c.answer("Недостаточно прав", show_alert=True); return

    async with aiohttp.ClientSession() as session:
        try:
            info = await yk_get_payment(session, yk_id)
        except Exception as e:
            await c.answer(f"Ошибка проверки: {e}", show_alert=True); return

    status = info.get("status")
    if status == "succeeded":
        await mark_order_paid(oid)
        await safe_edit(c.message,
                        f"✅ Оплата по СБП получена для заказа #{oid} на сумму <b>{cents_to_price(total)}</b>.\n"
                        "Спасибо! Мы скоро свяжемся с вами.",
                        reply_markup=kb_home(await get_cart_count(c.from_user.id)),
                        parse_mode=ParseMode.HTML)
        # уведомим админов
        for aid in ADMIN_IDS:
            try:
                await bot.send_message(aid, f"💸 Заказ #{oid} оплачен по СБП.")
            except Exception:
                pass
        await c.answer()
    else:
        await c.answer(f"Статус: {status}. Если уже оплатили — попробуйте через минуту.", show_alert=True)

@pub.callback_query(F.data=="checkout:back")
async def checkout_back(c: CallbackQuery, state:FSMContext):
    await state.clear()
    await safe_edit(c.message, "Оформление отменено.", reply_markup=kb_home(await get_cart_count(c.from_user.id)))
    await c.answer()

# История заказов
@pub.callback_query(F.data=="orders")
async def cb_orders(c: CallbackQuery):
    rows = await get_user_orders(c.from_user.id, 20)
    if not rows:
        await c.answer("История пуста", show_alert=True); return
    lines = ["📜 <b>История заказов</b>"]
    now = datetime.now(UTC)
    for (oid, total, pay, status, created, cancelled_at, note, is_paid) in rows:
        human_pay = "При получении" if pay=="cod" else ("СБП" if pay=="sbp" else "Crypto")
        status_txt = human_status(status)
        if is_paid:
            status_txt += " (оплачен)"
        if status == "cancelled":
            reason = ""
            if note:
                parts = [x for x in (note or "").split("\n") if x.strip()]
                last = parts[-1] if parts else ""
                reason = f" ({last.replace('[Отмена: ','').rstrip(']')})" if last.startswith("[Отмена: ") else ""
            status_txt = f"{status_txt}{reason}"
            if cancelled_at:
                try:
                    t = datetime.fromisoformat(cancelled_at)
                    left = max(0, int((timedelta(minutes=30) - (now - t)).total_seconds()))
                    mins = left // 60
                    status_txt += f" • исчезнет через ~{mins} мин"
                except Exception:
                    pass
        lines.append(f"#{oid} • {cents_to_price(total)} • {human_pay} • {status_txt} • {created[:16]}")
    await safe_edit(c.message, "\n".join(lines), reply_markup=kb_home(await get_cart_count(c.from_user.id)), parse_mode=ParseMode.HTML)
    await c.answer()

# Страницы (публичные)
@pub.callback_query(F.data.startswith("page:"))
async def cb_page(c: CallbackQuery):
    key = c.data.split(":")[1]
    text = await get_page(key)
    await safe_edit(c.message, text, reply_markup=kb_home(await get_cart_count(c.from_user.id)), parse_mode=ParseMode.HTML)
    await c.answer()

# ===== Admin: панель, страницы, тексты =====
@adm.callback_query(F.data=="admin:home")
async def adm_home(c: CallbackQuery):
    if not is_admin(c.from_user.id): return
    await safe_edit(c.message, "Админ-панель:", reply_markup=kb_admin()); await c.answer()

@adm.callback_query(F.data=="admin:pages")
async def adm_pages(c: CallbackQuery):
    if not is_admin(c.from_user.id): return
    await safe_edit(c.message, "Выбери страницу для редактирования:", reply_markup=kb_admin_page_keys()); await c.answer()

@adm.callback_query(F.data.startswith("admin:editpage:"))
async def adm_editpage(c: CallbackQuery, state:FSMContext):
    if not is_admin(c.from_user.id): return
    key = c.data.split(":")[2]
    current = await get_page(key)
    await state.set_state(PageEdit.content)
    await state.update_data(key=key)
    kb = InlineKeyboardBuilder(); kb.button(text="⬅️ Назад", callback_data="admin:pages_back")
    await safe_edit(c.message, f"Текущий текст:\n\n{current}\n\nПросто пришлите новый (HTML разрешён).", reply_markup=kb.as_markup())
    await c.answer()

@adm.callback_query(F.data=="admin:pages_back")
async def adm_pages_back(c: CallbackQuery, state:FSMContext):
    await state.clear(); await adm_pages(c)

@adm.message(PageEdit.content)
async def adm_page_save(m: Message, state:FSMContext):
    data = await state.get_data()
    key = data.get("key")
    await set_page(key, m.html_text or m.text)
    await state.clear()
    await m.answer("✅ Страница обновлена.", reply_markup=kb_admin())

@adm.callback_query(F.data=="admin:settings")
async def adm_settings(c: CallbackQuery):
    if not is_admin(c.from_user.id): return
    kb = InlineKeyboardBuilder()
    kb.button(text="✏️ Стартовый текст (/start)", callback_data="admin:editsetting:start_text")
    kb.button(text="⬅️ Админ", callback_data="admin:home")
    kb.adjust(1,1)
    await safe_edit(c.message, "Что правим?", reply_markup=kb.as_markup()); await c.answer()

@adm.callback_query(F.data.startswith("admin:editsetting:"))
async def adm_edit_setting(c: CallbackQuery, state: FSMContext):
    if not is_admin(c.from_user.id): return
    key = c.data.split(":")[2]
    current = await get_setting(key, "—")
    await state.set_state(SettingEdit.value)
    await state.update_data(key=key)
    kb = InlineKeyboardBuilder(); kb.button(text="⬅️ Назад", callback_data="admin:settings_back")
    await safe_edit(c.message, f"Текущий текст:\n\n{current}\n\nПросто пришлите новый (HTML разрешён).", reply_markup=kb.as_markup()); await c.answer()

@adm.callback_query(F.data=="admin:settings_back")
async def adm_settings_back(c: CallbackQuery, state:FSMContext):
    await state.clear(); await adm_settings(c)

@adm.message(SettingEdit.value)
async def adm_save_setting(m: Message, state: FSMContext):
    data = await state.get_data()
    key = data.get("key")
    await set_setting(key, m.html_text or m.text)
    await state.clear()
    await m.answer("✅ Сохранено", reply_markup=kb_admin())

# ===== Admin: товары (добавление/редактирование) =====
@adm.callback_query(F.data=="admin:add")
async def adm_add(c: CallbackQuery, state:FSMContext):
    if not is_admin(c.from_user.id): return
    await state.set_state(Add.category)
    await safe_edit(c.message, "Категория (например: AirPods 2 «бюджет»):"); await c.answer()

@adm.message(Add.category)
async def adm_add_cat(m: Message, state:FSMContext):
    await state.update_data(category=(m.text or "").strip())
    await m.answer("Название товара:")
    await state.set_state(Add.title)

@adm.message(Add.title)
async def adm_add_title(m: Message, state:FSMContext):
    await state.update_data(title=(m.text or "").strip())
    await m.answer("Цена (напр. 1990.00):")
    await state.set_state(Add.price)

@adm.message(Add.price)
async def adm_add_price(m: Message, state:FSMContext):
    try:
        pc = price_to_cents(m.text or "")
    except Exception:
        await m.answer("Неверная цена. Пример: 1990.00"); return
    await state.update_data(price_cents=pc)
    await m.answer("Остаток на складе (целое):")
    await state.set_state(Add.stock)

@adm.message(Add.stock)
async def adm_add_stock(m: Message, state:FSMContext):
    if not (m.text or "").isdigit():
        await m.answer("Введите целое число."); return
    await state.update_data(stock=int(m.text))
    await m.answer("Описание (или «—»):")
    await state.set_state(Add.description)

@adm.message(Add.description)
async def adm_add_desc(m: Message, state:FSMContext):
    desc = None if (m.text or "").strip()=="—" else (m.html_text or m.text)
    await state.update_data(description=desc)
    await m.answer("Пришлите фото <b>или</b> видео товара одним сообщением. Потом можно будет добавить второе.", parse_mode=ParseMode.HTML)
    await state.set_state(Add.media)

@adm.message(Add.media, F.photo)
async def adm_add_photo(m: Message, state:FSMContext):
    await state.update_data(photo_file_id=m.photo[-1].file_id)
    data = await state.get_data()
    await m.answer(f"Проверь:\n{data['title']} • {cents_to_price(data['price_cents'])}\nОстаток: {data['stock']}\n\nОтправь /confirm или /cancel")
    await state.set_state(Add.confirm)

@adm.message(Add.media, F.video)
async def adm_add_video(m: Message, state:FSMContext):
    await state.update_data(video_file_id=m.video.file_id)
    data = await state.get_data()
    await m.answer(f"Проверь:\n{data['title']} • {cents_to_price(data['price_cents'])}\nОстаток: {data['stock']}\n\nОтправь /confirm или /cancel")
    await state.set_state(Add.confirm)

@adm.message(Add.media)
async def adm_need_media(m: Message):
    await m.answer("Это не фото/видео. Пришлите медиа.")

@adm.message(Add.confirm, Command("confirm"))
async def adm_confirm(m: Message, state:FSMContext):
    pid = await add_product(await state.get_data())
    await state.clear()
    await m.answer(f"✅ Товар добавлен (id={pid})", reply_markup=kb_admin())

@adm.message(Add.confirm, Command("cancel"))
async def adm_cancel(m: Message, state:FSMContext):
    await state.clear()
    await m.answer("Отменено.", reply_markup=kb_admin())

@adm.callback_query(F.data.startswith("admin:list:"))
async def adm_list(c: CallbackQuery):
    if not is_admin(c.from_user.id): return
    page = int(c.data.split(":")[2]); per=6
    async with aiosqlite.connect(DB) as db:
        cur = await db.execute("""SELECT id,title,price_cents,is_active FROM products ORDER BY id DESC LIMIT ? OFFSET ?""", (per, page*per))
        rows = await cur.fetchall()
    kb = InlineKeyboardBuilder()
    for pid, title, price, active in rows:
        flag = "🟢" if active else "🔴"
        kb.button(text=f"{flag} {title} • {cents_to_price(price)}", callback_data=f"admin:open:{pid}")
    if page>0: kb.button(text="⬅️", callback_data=f"admin:list:{page-1}")
    if len(rows)==per: kb.button(text="➡️", callback_data=f"admin:list:{page+1}")
    kb.button(text="⬅️ Админ", callback_data="admin:home")
    kb.adjust(1,2,1)
    await safe_edit(c.message, "Товары:", reply_markup=kb.as_markup()); await c.answer()

@adm.callback_query(F.data.startswith("admin:open:"))
async def adm_open(c: CallbackQuery):
    if not is_admin(c.from_user.id): return
    pid = int(c.data.split(":")[2])
    p = await get_product(pid)
    if not p: await c.answer("Не найдено", show_alert=True); return
    text = (f"<b>{p.title}</b> #{p.id}\nКатегория: {p.category}\nЦена: {cents_to_price(p.price_cents)}\n"
            f"Остаток: {p.stock}\nСтатус: {'🟢' if p.is_active else '🔴'}\n\n{p.description or ''}")
    try:
        if p.video_file_id:
            await c.message.edit_media(InputMediaVideo(media=p.video_file_id, caption=text, parse_mode=ParseMode.HTML),
                                       reply_markup=kb_admin_product(p.id, p.is_active))
        elif p.photo_file_id:
            await c.message.edit_media(InputMediaPhoto(media=p.photo_file_id, caption=text, parse_mode=ParseMode.HTML),
                                       reply_markup=kb_admin_product(p.id, p.is_active))
        else:
            await safe_edit(c.message, text, reply_markup=kb_admin_product(p.id, p.is_active), parse_mode=ParseMode.HTML)
    except Exception:
        if p.video_file_id:
            await c.message.answer_video(p.video_file_id, caption=text, parse_mode=ParseMode.HTML, reply_markup=kb_admin_product(p.id, p.is_active))
        elif p.photo_file_id:
            await c.message.answer_photo(p.photo_file_id, caption=text, parse_mode=ParseMode.HTML, reply_markup=kb_admin_product(p.id, p.is_active))
        else:
            await c.message.answer(text, parse_mode=ParseMode.HTML, reply_markup=kb_admin_product(p.id, p.is_active))
    await c.answer()

# == точечные редакторы полей товара ==
async def _start_product_edit(c: CallbackQuery, state: FSMContext, field: str, prompt: str, pid: int):
    await state.update_data(pid=pid)
    await safe_edit(c.message, f"{prompt}\n\nОтправь новое значение или /cancel")
    await state.set_state(getattr(EditProduct, field))
    await c.answer()

@adm.callback_query(F.data.startswith("admin:edit:title:"))
async def adm_edit_title(c: CallbackQuery, state:FSMContext):
    pid = int(c.data.split(":")[3])
    await _start_product_edit(c, state, "title", "✏️ Введите новое название:", pid)

@adm.message(EditProduct.title, Command("cancel"))
async def adm_edit_title_cancel(m: Message, state:FSMContext):
    await state.clear(); await m.answer("Отменено.", reply_markup=kb_admin())

@adm.message(EditProduct.title)
async def adm_edit_title_save(m: Message, state:FSMContext):
    data = await state.get_data(); pid = data.get("pid")
    title = (m.text or "").strip()
    if not title:
        await m.answer("Пустое название. Попробуйте ещё раз или /cancel"); return
    await upd_product(pid, title=title)
    await state.clear()
    await m.answer("✅ Название обновлено.", reply_markup=kb_admin())

@adm.callback_query(F.data.startswith("admin:edit:price:"))
async def adm_edit_price(c: CallbackQuery, state:FSMContext):
    pid = int(c.data.split(":")[3])
    await _start_product_edit(c, state, "price", "💰 Введите новую цену (пример: 1990.00):", pid)

@adm.message(EditProduct.price, Command("cancel"))
async def adm_edit_price_cancel(m: Message, state:FSMContext):
    await state.clear(); await m.answer("Отменено.", reply_markup=kb_admin())

@adm.message(EditProduct.price)
async def adm_edit_price_save(m: Message, state:FSMContext):
    data = await state.get_data(); pid = data.get("pid")
    try:
        pc = price_to_cents(m.text or "")
    except Exception:
        await m.answer("❌ Неверная цена. Пример: 1990.00"); return
    await upd_product(pid, price_cents=pc)
    await state.clear()
    await m.answer("✅ Цена обновлена.", reply_markup=kb_admin())

@adm.callback_query(F.data.startswith("admin:edit:stock:"))
async def adm_edit_stock(c: CallbackQuery, state:FSMContext):
    pid = int(c.data.split(":")[3])
    await _start_product_edit(c, state, "stock", "📦 Введите новый остаток (целое число):", pid)

@adm.message(EditProduct.stock, Command("cancel"))
async def adm_edit_stock_cancel(m: Message, state:FSMContext):
    await state.clear(); await m.answer("Отменено.", reply_markup=kb_admin())

@adm.message(EditProduct.stock)
async def adm_edit_stock_save(m: Message, state:FSMContext):
    data = await state.get_data(); pid = data.get("pid")
    txt = (m.text or "").strip()
    if not txt.isdigit():
        await m.answer("❌ Нужно целое число."); return
    await upd_product(pid, stock=int(txt))
    await state.clear()
    await m.answer("✅ Остаток обновлён.", reply_markup=kb_admin())

@adm.callback_query(F.data.startswith("admin:edit:cat:"))
async def adm_edit_cat(c: CallbackQuery, state:FSMContext):
    pid = int(c.data.split(":")[3])
    await _start_product_edit(c, state, "category", "🏷 Введите новую категорию:", pid)

@adm.message(EditProduct.category, Command("cancel"))
async def adm_edit_cat_cancel(m: Message, state:FSMContext):
    await state.clear(); await m.answer("Отменено.", reply_markup=kb_admin())

@adm.message(EditProduct.category)
async def adm_edit_cat_save(m: Message, state:FSMContext):
    data = await state.get_data(); pid = data.get("pid")
    cat = (m.text or "").strip()
    if not cat:
        await m.answer("❌ Пустая категория."); return
    await upd_product(pid, category=cat)
    await state.clear()
    await m.answer("✅ Категория обновлена.", reply_markup=kb_admin())

@adm.callback_query(F.data.startswith("admin:edit:desc:"))
async def adm_edit_desc(c: CallbackQuery, state:FSMContext):
    pid = int(c.data.split(":")[3])
    await _start_product_edit(c, state, "description", "📝 Введите новое описание (HTML разрешён). Или «—» чтобы очистить:", pid)

@adm.message(EditProduct.description, Command("cancel"))
async def adm_edit_desc_cancel(m: Message, state:FSMContext):
    await state.clear(); await m.answer("Отменено.", reply_markup=kb_admin())

@adm.message(EditProduct.description)
async def adm_edit_desc_save(m: Message, state:FSMContext):
    data = await state.get_data(); pid = data.get("pid")
    val = (m.html_text or m.text or "").strip()
    if val == "—":
        val = None
    await upd_product(pid, description=val)
    await state.clear()
    await m.answer("✅ Описание обновлено.", reply_markup=kb_admin())

@adm.callback_query(F.data.startswith("admin:toggle:"))
async def adm_toggle(c: CallbackQuery):
    if not is_admin(c.from_user.id): return
    await toggle_product(int(c.data.split(":")[2])); await adm_open(c)

@adm.callback_query(F.data.startswith("admin:delete:"))
async def adm_delete(c: CallbackQuery):
    if not is_admin(c.from_user.id): return
    await del_product(int(c.data.split(":")[2]))
    await safe_edit(c.message, "Удалено.", reply_markup=kb_admin()); await c.answer()

# ===== Admin: заказы =====
@adm.callback_query(F.data.startswith("admin:orders:"))
async def adm_orders(c: CallbackQuery):
    if not is_admin(c.from_user.id): return
    page = int(c.data.split(":")[2]); per=10
    rows = await admin_list_orders(offset=page*per, limit=per)
    kb = InlineKeyboardBuilder()
    for oid, uid, total, pay, status, created in rows:
        kb.button(text=f"#{oid} • {cents_to_price(total)} • {human_status(status)}", callback_data=f"admin:order:{oid}")
    if page>0: kb.button(text="⬅️", callback_data=f"admin:orders:{page-1}")
    if len(rows)==per: kb.button(text="➡️", callback_data=f"admin:orders:{page+1}")
    kb.button(text="⬅️ Админ", callback_data="admin:home")
    kb.adjust(1,2,1)
    await safe_edit(c.message, "Последние заказы:", reply_markup=kb.as_markup()); await c.answer()

@adm.callback_query(F.data.startswith("admin:order:"))
async def adm_order_open(c: CallbackQuery):
    if not is_admin(c.from_user.id): return
    oid = int(c.data.split(":")[2])
    row = await admin_get_order(oid)
    if not row:
        await c.answer("Заказ не найден", show_alert=True); return
    (oid, uid, items_json, total, name, phone, address, pay, note, created, status, cancelled_at, is_paid) = row
    items = json.loads(items_json)
    lines = [f"🧾 <b>Заказ #{oid}</b> • {created[:16]}",
             *(f"• {it['title']} x{it['qty']} = {cents_to_price(it['sum_cents'])}" for it in items),
             f"\nИтого: <b>{cents_to_price(total)}</b>",
             f"Оплата: {'При получении' if pay=='cod' else ('СБП' if pay=='sbp' else 'Crypto')}",
             f"Статус: <b>{human_status(status)}</b>{' • оплачен' if is_paid else ''}",
             f"Клиент: {name} | {phone}",
             f"Адрес: {address}",
             f"Комментарий: {note or '—'}",
             f"User ID: {uid}"]
    kb = InlineKeyboardBuilder()
    for st in ORDER_FLOW:
        kb.button(text=human_status(st), callback_data=f"admin:orderstatus:{oid}:{st}")
    kb.button(text="❌ Отменить с причиной", callback_data=f"admin:ordercancel:{oid}")
    kb.button(text="⬅️ Назад к списку", callback_data="admin:orders:0")
    kb.adjust(2,2,1,1)
    await safe_edit(c.message, "\n".join(lines), reply_markup=kb.as_markup(), parse_mode=ParseMode.HTML); await c.answer()

@adm.callback_query(F.data.startswith("admin:orderstatus:"))
async def adm_order_status(c: CallbackQuery):
    if not is_admin(c.from_user.id): return
    _, _, oid, st = c.data.split(":")
    await admin_set_order_status(int(oid), st)
    await c.answer("Статус обновлён ✅")
    await adm_order_open(c)

@adm.callback_query(F.data.startswith("admin:ordercancel:"))
async def adm_order_cancel_start(c: CallbackQuery, state: FSMContext):
    if not is_admin(c.from_user.id): return
    oid = int(c.data.split(":")[2])
    await state.set_state(OrderCancel.reason)
    await state.update_data(oid=oid)
    await safe_edit(c.message, f"Укажи причину отмены для заказа #{oid}.\nОтправь текст или /cancel", reply_markup=None)
    await c.answer()

@adm.message(OrderCancel.reason, Command("cancel"))
async def adm_order_cancel_abort(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("Отмена отменена 🙂", reply_markup=kb_admin())

@adm.message(OrderCancel.reason)
async def adm_order_cancel_save(m: Message, state: FSMContext, bot: Bot):
    data = await state.get_data()
    oid = int(data.get("oid"))
    reason = (m.text or "").strip()
    if not reason:
        await m.answer("Причина пустая. Напиши, почему отменяем, или /cancel"); return

    await admin_cancel_order(oid, reason)

    async with aiosqlite.connect(DB) as db:
        cur = await db.execute("SELECT user_id FROM orders WHERE id=?", (oid,))
        row = await cur.fetchone()
        uid = row[0] if row else None

    if uid:
        try:
            await bot.send_message(uid, f"❌ Ваш заказ #{oid} отменён администратором.\nПричина: {reason}\n\nЗапись будет скрыта из истории через 30 минут.")
        except Exception:
            pass

    await state.clear()
    await m.answer(f"Заказ #{oid} отменён и скрыт в списке заказов.", reply_markup=kb_admin())

# ==========================
# App
# ==========================
async def main():
    await init_db()
    bot = Bot(
        BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML)
    )
    dp = Dispatcher()
    dp.include_router(pub)
    dp.include_router(adm)
    print("Running…")
    await dp.start_polling(bot)

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        print("Stopped")
