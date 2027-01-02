import asyncio
import base64
import contextlib
import html
import json
import logging
import os
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

import aiosqlite
from aiohttp import web, ClientSession, ClientTimeout
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import CommandStart
from aiogram.types import (
    Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton,
    BufferedInputFile, BotCommand,
)

# ═══════════════════════════════════════════════════════════
#                        CONFIG
# ═══════════════════════════════════════════════════════════
IMAGE_BOT_TOKEN = os.getenv("IMAGE_BOT_TOKEN") or os.getenv("BOT_TOKEN")
PARTNER_BOT_TOKEN = os.getenv("PARTNER_BOT_TOKEN")
XROCKET_API_KEY = os.getenv("XROCKET_API_KEY")
CF_ACCOUNT_ID = os.getenv("CF_ACCOUNT_ID")
CF_API_TOKEN = os.getenv("CF_API_TOKEN")

TURSO_URL = os.getenv("TURSO_URL")
TURSO_TOKEN = os.getenv("TURSO_TOKEN")
DB_PATH = os.getenv("DB_PATH", "orders.db")  # fallback для локальной разработки

PRICE_USDT = float(os.getenv("PRICE_USDT", "5"))
REFERRAL_PERCENT = float(os.getenv("REFERRAL_PERCENT", "20"))
MIN_WITHDRAW = float(os.getenv("MIN_WITHDRAW", "1"))
FREE_TRIAL = int(os.getenv("FREE_TRIAL", "1"))
PORT = int(os.getenv("PORT", "10000"))
RENDER_URL = os.getenv("RENDER_EXTERNAL_URL", "")
SHOW_PROMPT = os.getenv("SHOW_PROMPT", "1") == "1"
RATE_LIMIT_COUNT = int(os.getenv("RATE_LIMIT_COUNT", "3"))
RATE_LIMIT_WINDOW = int(os.getenv("RATE_LIMIT_WINDOW", "30"))

ADMIN_IDS: set[str] = set()
for var in ("ADMIN_IDS", "ADMIN_ID", "ADMIN_ID_2"):
    for item in os.getenv(var, "").replace(" ", ",").split(","):
        if item.strip():
            ADMIN_IDS.add(item.strip())

for name, val in [
    ("IMAGE_BOT_TOKEN", IMAGE_BOT_TOKEN), ("PARTNER_BOT_TOKEN", PARTNER_BOT_TOKEN),
    ("XROCKET_API_KEY", XROCKET_API_KEY), ("CF_ACCOUNT_ID", CF_ACCOUNT_ID),
    ("CF_API_TOKEN", CF_API_TOKEN),
]:
    if not val:
        raise ValueError(f"Не задано: {name}")

XROCKET_BASE = "https://pay.api.xrocket.exchange/api/v1"

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(name)s | %(message)s")
log = logging.getLogger("aura")

def is_admin(user_id: int) -> bool:
    return str(user_id) in ADMIN_IDS

def now_iso() -> str:
    return datetime.now(timezone.utc).replace(tzinfo=None).strftime("%Y-%m-%dT%H:%M:%S")

def price_str() -> str:
    return f"{PRICE_USDT:g}"

# ═══════════════════════════════════════════════════════════
#                        BOTS
# ═══════════════════════════════════════════════════════════
image_bot = Bot(IMAGE_BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
partner_bot = Bot(PARTNER_BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
image_dp = Dispatcher()
partner_dp = Dispatcher()

# ═══════════════════════════════════════════════════════════
#                DATABASE (Turso + локальный fallback)
# ═══════════════════════════════════════════════════════════
class DB:
    """
    Абстракция над БД.
    - Если заданы TURSO_URL + TURSO_TOKEN → данные хранятся в облаке (переживают рестарт)
    - Иначе → локальный SQLite (только для разработки, на Render теряется)
    """

    def __init__(self):
        self._client = None       # Turso client
        self._local = None        # aiosqlite connection
        self._lock = asyncio.Lock()
        self._is_turso = False

    async def connect(self):
        if TURSO_URL and TURSO_TOKEN:
            from libsql_client import create_client
            self._client = await create_client(TURSO_URL, auth_token=TURSO_TOKEN)
            self._is_turso = True
            log.info("✅ DB: Turso (persistent) — %s", TURSO_URL[:45])
        else:
            self._local = await aiosqlite.connect(DB_PATH)
            self._local.row_factory = aiosqlite.Row
            await self._local.execute("PRAGMA journal_mode=WAL")
            await self._local.execute("PRAGMA synchronous=NORMAL")
            await self._local.execute("PRAGMA busy_timeout=5000")
            await self._local.execute("PRAGMA foreign_keys=ON")
            log.warning("⚠️ DB: локальный SQLite (%s) — данные НЕ сохранятся на Render!", DB_PATH)

        await self._init_schema()

    async def close(self):
        if self._is_turso and self._client:
            await self._client.close()
        elif self._local:
            await self._local.close()

    async def _init_schema(self):
        schema = [
            """CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                referrer_id INTEGER,
                balance REAL DEFAULT 0.0,
                xrocket_username TEXT,
                wallet_address TEXT,
                preferred_style TEXT DEFAULT 'auto',
                free_gens INTEGER DEFAULT 0,
                created_at TEXT
            )""",
            """CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                invoice_id TEXT UNIQUE,
                prompt TEXT,
                style TEXT DEFAULT 'auto',
                status TEXT DEFAULT 'pending',
                generated INTEGER DEFAULT 0,
                created_at TEXT,
                paid_at TEXT
            )""",
            "CREATE INDEX IF NOT EXISTS idx_orders_status ON orders(status)",
            "CREATE INDEX IF NOT EXISTS idx_orders_user ON orders(user_id)",
            """CREATE TABLE IF NOT EXISTS payments (
                invoice_id TEXT PRIMARY KEY,
                user_id INTEGER,
                amount REAL,
                created_at TEXT
            )""",
            """CREATE TABLE IF NOT EXISTS referral_earnings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                referrer_id INTEGER,
                from_user_id INTEGER,
                invoice_id TEXT,
                amount REAL,
                created_at TEXT
            )""",
            """CREATE TABLE IF NOT EXISTS image_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                prompt TEXT,
                eng_prompt TEXT,
                style TEXT,
                file_id TEXT,
                created_at TEXT
            )""",
            "CREATE INDEX IF NOT EXISTS idx_history_user ON image_history(user_id)",
            """CREATE TABLE IF NOT EXISTS payouts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                amount REAL,
                xrocket_username TEXT,
                wallet_address TEXT,
                status TEXT DEFAULT 'pending',
                created_at TEXT,
                processed_at TEXT,
                error TEXT
            )""",
            """CREATE TABLE IF NOT EXISTS broadcasts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                admin_id INTEGER,
                text TEXT,
                sent_count INTEGER DEFAULT 0,
                failed_count INTEGER DEFAULT 0,
                deleted INTEGER DEFAULT 0,
                created_at TEXT
            )""",
            """CREATE TABLE IF NOT EXISTS broadcast_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                broadcast_id INTEGER,
                user_id INTEGER,
                message_id INTEGER
            )""",
            "CREATE INDEX IF NOT EXISTS idx_bm_broadcast ON broadcast_messages(broadcast_id)",
        ]
        for stmt in schema:
            await self.execute(stmt)

    async def execute(self, sql: str, params: tuple = ()) -> int:
        """Возвращает количество затронутых строк (rowcount)."""
        async with self._lock:
            if self._is_turso:
                rs = await self._client.execute(sql, list(params))
                return rs.rows_affected if hasattr(rs, "rows_affected") else 0
            else:
                cur = await self._local.execute(sql, params)
                await self._local.commit()
                return cur.rowcount

    async def fetchone(self, sql: str, params: tuple = ()):
        async with self._lock:
            if self._is_turso:
                rs = await self._client.execute(sql, list(params))
                if rs.rows:
                    return dict(zip(rs.columns, rs.rows[0]))
                return None
            else:
                async with self._local.execute(sql, params) as cur:
                    return await cur.fetchone()

    async def fetchall(self, sql: str, params: tuple = ()):
        async with self._lock:
            if self._is_turso:
                rs = await self._client.execute(sql, list(params))
                return [dict(zip(rs.columns, r)) for r in rs.rows]
            else:
                async with self._local.execute(sql, params) as cur:
                    return await cur.fetchall()

    async def insert_returning_id(self, sql: str, params: tuple = ()) -> int:
        """INSERT ... RETURNING id — работает и в Turso и в SQLite 3.35+"""
        row = await self.fetchone(sql, params)
        return row["id"] if row else 0

db = DB()

# ═══════════════════════════════════════════════════════════
#              STATE + RATE LIMIT
# ═══════════════════════════════════════════════════════════
class StateManager:
    TTL = 600
    def __init__(self):
        self._s: dict[int, tuple[str, float]] = {}

    def set(self, uid: int, state: str):
        self._s[uid] = (state, time.time() + self.TTL)

    def get(self, uid: int) -> Optional[str]:
        v = self._s.get(uid)
        if not v:
            return None
        if v[1] < time.time():
            self._s.pop(uid, None)
            return None
        return v[0]

    def pop(self, uid: int):
        self._s.pop(uid, None)

states = StateManager()

class RateLimiter:
    def __init__(self, count: int, window: int):
        self.count = count
        self.window = window
        self._buckets: dict[int, list[float]] = {}

    def allow(self, uid: int) -> bool:
        now = time.time()
        arr = [t for t in self._buckets.get(uid, []) if now - t < self.window]
        if len(arr) >= self.count:
            self._buckets[uid] = arr
            return False
        arr.append(now)
        self._buckets[uid] = arr
        return True

rate_limiter = RateLimiter(RATE_LIMIT_COUNT, RATE_LIMIT_WINDOW)

# ═══════════════════════════════════════════════════════════
#                    xROCKET CLIENT
# ═══════════════════════════════════════════════════════════
def _rocket_headers():
    return {"Authorization": f"Bearer {XROCKET_API_KEY}", "Content-Type": "application/json"}

async def create_invoice(amount: float, prompt: str) -> dict:
    payload = {
        "priceAmount": f"{amount:g}",
        "priceCurrency": "USDT",
        "numPayments": 1,
        "payCurrencies": ["USDT"],
        "description": f"AURA AI: {prompt[:60]}",
        "expiresIn": 3600000,
    }
    async with ClientSession(timeout=ClientTimeout(total=20)) as s:
        async with s.post(f"{XROCKET_BASE}/invoices", json=payload, headers=_rocket_headers()) as r:
            text = await r.text()
            if r.status != 201:
                raise RuntimeError(f"invoice HTTP {r.status}: {text[:250]}")
            return await r.json()

async def check_payment(invoice_id: str) -> bool:
    async with ClientSession(timeout=ClientTimeout(total=15)) as s:
        async with s.get(
            f"{XROCKET_BASE}/invoice/payments",
            headers=_rocket_headers(),
            params={"invoiceId": invoice_id},
        ) as r:
            if r.status != 200:
                return False
            data = await r.json()
            return any(p.get("status") in ("paid", "completed") for p in data.get("items", []))

async def rocket_payout(target: str, target_type: str, amount: float, client_payout_id: str) -> dict:
    payload = {
        "clientPayoutId": client_payout_id,
        "target": target,
        "targetType": target_type,
        "asset": "USDT",
        "amount": f"{amount:g}",
        "description": "AURA Partners — реф. выплата",
    }
    async with ClientSession(timeout=ClientTimeout(total=30)) as s:
        async with s.post(f"{XROCKET_BASE}/payouts", json=payload, headers=_rocket_headers()) as r:
            text = await r.text()
            log.info("xRocket payout %s: %s", r.status, text[:300])
            if r.status != 201:
                raise RuntimeError(f"payout HTTP {r.status}: {text[:250]}")
            return await r.json()

# ═══════════════════════════════════════════════════════════
#                    CLOUDFLARE AI
# ═══════════════════════════════════════════════════════════
SYSTEM_PROMPT = (
    "You are an expert visual prompt engineer for AI image generation with deep knowledge "
    "of pop culture, comics, anime, games, movies, history and internet memes.\n\n"
    "The user gives a short name, character, object or idea (often in Russian).\n\n"
    "1) Identify exactly who or what it is — a specific fictional character, historical figure, "
    "object, place or concept.\n"
    "2) Write a highly detailed English image-generation prompt.\n\n"
    "The prompt must describe, in this order:\n"
    "- Subject identity: exact name, franchise if any\n"
    "- Physical appearance: face, hair, eyes, expression, age, build, skin tone\n"
    "- Costume or clothing: materials, colors, patterns, accessories, weapons, props\n"
    "- Pose and action: what the subject is doing, gesture, body language\n"
    "- Setting: environment, location, era, weather, time of day\n"
    "- Lighting: key light, rim light, shadows, color temperature, atmosphere\n"
    "- Camera: angle, lens, depth of field, focus, composition\n"
    "- Art style: realistic, anime, cinematic, painterly, 3D render, etc.\n"
    "- Quality tags: sharp focus, highly detailed, 8K, masterpiece\n\n"
    "Rules:\n"
    "- Length: 100 to 150 words\n"
    "- One single paragraph, no line breaks\n"
    "- Output ONLY the prompt text\n"
    "- No explanations, no quotes, no markdown, no numbering\n"
    "- Use vivid, concrete, visual language\n"
)

STYLES = {
    "auto": ("🤖 Авто", ""),
    "realistic": ("📷 Фотореализм", "Photorealistic, hyper-detailed, 8K, professional photography, natural lighting."),
    "anime": ("🌸 Аниме", "Anime style, vibrant colors, dynamic pose, studio quality, cel shading."),
    "cinematic": ("🎬 Кино", "Cinematic movie poster, dramatic lighting, epic composition, film grain, anamorphic lens."),
    "3d": ("🧊 3D-рендер", "3D render, Pixar/Octane style, subsurface scattering, soft studio lighting."),
    "cyberpunk": ("🌃 Киберпанк", "Cyberpunk aesthetic, neon lights, rain, holographic reflections, futuristic city."),
    "dark": ("🌑 Дарк-фэнтези", "Dark fantasy, gothic, moody, atmospheric, epic, oil painting texture."),
}

EXAMPLES = [
    ("🦸 Доктор Дум", "doctor doom"),
    ("🌆 Киберпанк-Токио", "cyberpunk tokyo at night"),
    ("🐉 Древний дракон", "ancient red dragon flying over mountains"),
    ("🎭 Джокер", "joker from DC comics"),
    ("🌸 Аниме-девушка", "anime girl with pink hair and katana"),
    ("🚀 Космонавт", "cosmonaut floating near saturn"),
]

async def enhance_prompt(user_prompt: str, style: str) -> str:
    style_suffix = STYLES.get(style, ("", ""))[1]
    sys_prompt = SYSTEM_PROMPT + (f"\nAdditional style requirement: {style_suffix}" if style_suffix else "")
    url = f"https://api.cloudflare.com/client/v4/accounts/{CF_ACCOUNT_ID}/ai/run/@cf/meta/llama-3.3-70b-instruct-fp8-fast"
    payload = {
        "messages": [
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "max_tokens": 500,
        "temperature": 0.5,
    }
    try:
        async with ClientSession(timeout=ClientTimeout(total=60)) as s:
            async with s.post(url, json=payload, headers={"Authorization": f"Bearer {CF_API_TOKEN}"}) as r:
                if r.status != 200:
                    return user_prompt
                data = await r.json()
                res = ((data.get("result") or {}).get("response") or "").strip().strip('"')
                return res[:2400] if len(res) > 15 else user_prompt
    except Exception as e:
        log.warning("enhance_prompt failed: %s", e)
        return user_prompt

async def generate_image(user_prompt: str, style: str) -> tuple[bytes, str]:
    eng = await enhance_prompt(user_prompt, style)
    url = f"https://api.cloudflare.com/client/v4/accounts/{CF_ACCOUNT_ID}/ai/run/@cf/black-forest-labs/flux-1-schnell"
    async with ClientSession(timeout=ClientTimeout(total=120)) as s:
        async with s.post(
            url, json={"prompt": eng[:2048], "steps": 8},
            headers={"Authorization": f"Bearer {CF_API_TOKEN}"},
        ) as r:
            text = await r.text()
            if r.status != 200:
                raise RuntimeError(f"Flux HTTP {r.status}: {text[:250]}")
            data = json.loads(text)
            if not data.get("success"):
                raise RuntimeError(f"Flux error: {data.get('errors')}")
            return base64.b64decode(data["result"]["image"]), eng

def build_caption(user_prompt: str, eng: str, style: str) -> str:
    style_label = STYLES.get(style, ("🤖 Авто", ""))[0]
    cap = (
        f"✨ <b>AURA AI</b> · {style_label}\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"<i>{html.escape(user_prompt[:150])}</i>"
    )
    if SHOW_PROMPT:
        cap += f"\n\n<blockquote>🧠 {html.escape(eng[:700])}</blockquote>"
    return cap

# ═══════════════════════════════════════════════════════════
#                    CORE LOGIC
# ═══════════════════════════════════════════════════════════
async def ensure_user(user_id: int, username: str, referrer_id: Optional[int] = None):
    row = await db.fetchone("SELECT user_id FROM users WHERE user_id=?", (user_id,))
    if row:
        await db.execute("UPDATE users SET username=? WHERE user_id=?", (username, user_id))
    else:
        await db.execute(
            "INSERT INTO users (user_id, username, referrer_id, free_gens, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (user_id, username, referrer_id, FREE_TRIAL, now_iso()),
        )

async def generate_and_send(user_id: int, prompt: str, style: str) -> bool:
    loading = None
    try:
        loading = await image_bot.send_message(
            user_id,
            f"🎨 <b>Рисую...</b>\n<i>{html.escape(prompt[:80])}</i>"
        )
        img_bytes, eng = await generate_image(prompt, style)
        photo = BufferedInputFile(img_bytes, filename="aura.png")

        hist_id = await db.insert_returning_id(
            "INSERT INTO image_history (user_id, prompt, eng_prompt, style, created_at) "
            "VALUES (?, ?, ?, ?, ?) RETURNING id",
            (user_id, prompt, eng, style, now_iso()),
        )

        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="🔄 Ещё вариант", callback_data=f"regen:{hist_id}")
        ]])
        sent = await image_bot.send_photo(
            user_id, photo=photo,
            caption=build_caption(prompt, eng, style),
            reply_markup=kb,
        )
        await db.execute(
            "UPDATE image_history SET file_id=? WHERE id=?",
            (sent.photo[-1].file_id, hist_id),
        )
        with contextlib.suppress(Exception):
            await loading.delete()
        return True
    except Exception as e:
        log.exception("generate_and_send failed for %s", user_id)
        if loading:
            with contextlib.suppress(Exception):
                await loading.edit_text(
                    f"⚠️ <b>Не получилось сгенерировать</b>\n<code>{html.escape(str(e))[:300]}</code>"
                )
        return False

async def credit_referral(user_id: int, invoice_id: str):
    row = await db.fetchone("SELECT referrer_id FROM users WHERE user_id=?", (user_id,))
    if not row or not row["referrer_id"]:
        return
    ref = row["referrer_id"]
    bonus = round(PRICE_USDT * REFERRAL_PERCENT / 100, 2)
    await db.execute("UPDATE users SET balance = balance + ? WHERE user_id=?", (bonus, ref))
    await db.execute(
        "INSERT INTO referral_earnings (referrer_id, from_user_id, invoice_id, amount, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (ref, user_id, invoice_id, bonus, now_iso()),
    )
    with contextlib.suppress(Exception):
        await partner_bot.send_message(
            ref,
            f"💼 <b>AURA Partners · Бонус</b>\n"
            f"━━━━━━━━━━━━━━━━━━\n\n"
            f"🎉 Твой реферал оплатил генерацию\n\n"
            f"💰 <b>+{bonus:.2f} USDT</b>\n"
            f"📊 Ставка: {REFERRAL_PERCENT:g}%",
        )

async def process_paid_order(order_id: int):
    row = await db.fetchone("SELECT * FROM orders WHERE id=?", (order_id,))
    if not row or row["generated"] == 1:
        return

    affected = await db.execute(
        "UPDATE orders SET generated=1 WHERE id=? AND generated=0", (order_id,)
    )
    if affected != 1:
        return

    user_id = row["user_id"]
    invoice_id = row["invoice_id"]
    prompt = row["prompt"]
    style = row["style"] or "auto"

    pay_affected = await db.execute(
        "INSERT OR IGNORE INTO payments (invoice_id, user_id, amount, created_at) VALUES (?, ?, ?, ?)",
        (invoice_id, user_id, PRICE_USDT, now_iso()),
    )
    if pay_affected == 1:
        await credit_referral(user_id, invoice_id)
        await db.execute("UPDATE orders SET status='paid', paid_at=? WHERE id=?", (now_iso(), order_id))

    ok = await generate_and_send(user_id, prompt, style)
    if not ok:
        await db.execute("UPDATE users SET free_gens = free_gens + 1 WHERE user_id=?", (user_id,))
        await db.execute("UPDATE orders SET status='failed' WHERE id=?", (order_id,))
        with contextlib.suppress(Exception):
            await image_bot.send_message(
                user_id,
                "⚠️ <b>Оплата прошла, но генерация сорвалась</b>\n\n"
                "🎁 Возвращаю <b>+1 бесплатную генерацию</b>.\n"
                "Просто отправь запрос ещё раз.",
            )

async def try_process_order(order_id: int) -> tuple[bool, str]:
    affected = await db.execute(
        "UPDATE orders SET status='checking' WHERE id=? AND status='pending'", (order_id,)
    )
    if affected != 1:
        row = await db.fetchone("SELECT status FROM orders WHERE id=?", (order_id,))
        st = row["status"] if row else "unknown"
        return st == "paid", st

    row = await db.fetchone("SELECT invoice_id FROM orders WHERE id=?", (order_id,))
    if not row:
        return False, "not_found"

    try:
        paid = await check_payment(row["invoice_id"])
    except Exception as e:
        log.warning("check_payment failed for order %s: %s", order_id, e)
        await db.execute("UPDATE orders SET status='pending' WHERE id=?", (order_id,))
        raise

    if not paid:
        await db.execute("UPDATE orders SET status='pending' WHERE id=?", (order_id,))
        return False, "not_paid"

    await db.execute("UPDATE orders SET status='paid', paid_at=? WHERE id=?", (now_iso(), order_id))
    await process_paid_order(order_id)
    return True, "paid"

# ═══════════════════════════════════════════════════════════
#                    SUBMIT FLOW
# ═══════════════════════════════════════════════════════════
async def submit_prompt_flow(uid: int, prompt: str):
    if not rate_limiter.allow(uid):
        await image_bot.send_message(
            uid, f"⏳ <b>Слишком часто</b>\nЛимит: {RATE_LIMIT_COUNT} / {RATE_LIMIT_WINDOW} сек."
        )
        return

    row = await db.fetchone("SELECT free_gens, preferred_style FROM users WHERE user_id=?", (uid,))
    if not row:
        await ensure_user(uid, f"user_{uid}")
        row = await db.fetchone("SELECT free_gens, preferred_style FROM users WHERE user_id=?", (uid,))

    free = row["free_gens"] if row else 0
    style = (row["preferred_style"] if row else "auto") or "auto"

    if is_admin(uid):
        await generate_and_send(uid, prompt, style)
        return

    if free > 0:
        await db.execute("UPDATE users SET free_gens = free_gens - 1 WHERE user_id=?", (uid,))
        await generate_and_send(uid, prompt, style)
        return

    status = await image_bot.send_message(uid, "⏳ <b>Создаю счёт...</b>")
    try:
        invoice = await create_invoice(PRICE_USDT, prompt)
        invoice_id = str(invoice["id"])
        pay_link = invoice["links"]["telegramBotLink"]
        order_id = await db.insert_returning_id(
            "INSERT INTO orders (user_id, invoice_id, prompt, style, status, created_at) "
            "VALUES (?, ?, ?, ?, 'pending', ?) RETURNING id",
            (uid, invoice_id, prompt, style, now_iso()),
        )
    except Exception as e:
        await status.edit_text(f"❌ <b>Ошибка счёта</b>\n<code>{html.escape(str(e))[:200]}</code>")
        return

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"💎 Оплатить {price_str()} USDT", url=pay_link)],
        [InlineKeyboardButton(text="🔄 Проверить оплату", callback_data=f"chk:{order_id}")],
    ])
    await status.edit_text(
        f"🖼 <b>Твой запрос</b>\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"<i>{html.escape(prompt[:150])}</i>\n\n"
        f"🎨 Стиль: <b>{STYLES.get(style, ('🤖 Авто',))[0]}</b>\n"
        f"💎 К оплате: <b>{price_str()} USDT</b>\n\n"
        f"✅ <b>Оплату ловлю сам</b> — картинка придёт автоматически.\n"
        f"<i>Кнопку жать не обязательно.</i>",
        reply_markup=kb,
    )

# ═══════════════════════════════════════════════════════════
#                IMAGE BOT — UI
# ═══════════════════════════════════════════════════════════
def image_welcome_kb():
    rows = []
    for i in range(0, len(EXAMPLES), 2):
        if i + 1 < len(EXAMPLES):
            rows.append([
                InlineKeyboardButton(text=EXAMPLES[i][0], callback_data=f"ex:{i}"),
                InlineKeyboardButton(text=EXAMPLES[i + 1][0], callback_data=f"ex:{i + 1}"),
            ])
        else:
            rows.append([InlineKeyboardButton(text=EXAMPLES[i][0], callback_data=f"ex:{i}")])
    rows.append([
        InlineKeyboardButton(text="🎨 Стиль", callback_data="pick_style"),
        InlineKeyboardButton(text="🖼 Галерея", callback_data="show_history"),
    ])
    rows.append([
        InlineKeyboardButton(text="✨ Как это работает", callback_data="how"),
        InlineKeyboardButton(text="👥 Партнёрам", callback_data="partner"),
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)

def build_welcome(uid: int, free: int, style: str) -> str:
    style_label = STYLES.get(style, ("🤖 Авто", ""))[0]
    badge = ""
    if is_admin(uid):
        badge = "\n\n👑 <b>У тебя безлимит (админ)</b>"
    elif free > 0:
        badge = f"\n\n🎁 <b>Бесплатных генераций: {free}</b>"

    return (
        "✨ <b>AURA AI</b>\n"
        "<i>Искусство по одному слову</i>\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
        "🖌️ <b>Напиши кого или что нарисовать</b>\n"
        "   <i>«доктор дум», «киберпанк-Токио», «дракон»...</i>\n\n"
        f"💎 <b>{price_str()} USDT</b>  ·  ⚡ <b>~15 сек</b>  ·  🎨 <b>FLUX Pro</b>\n"
        f"🎨 Текущий стиль: <b>{style_label}</b>"
        f"{badge}\n\n"
        "👇 <b>Попробуй готовое:</b>"
    )

async def send_welcome(chat_id: int, uid: int, username: str, referrer_id: Optional[int] = None):
    await ensure_user(uid, username, referrer_id)
    row = await db.fetchone("SELECT free_gens, preferred_style FROM users WHERE user_id=?", (uid,))
    free = row["free_gens"] if row else 0
    style = (row["preferred_style"] if row else "auto") or "auto"
    await image_bot.send_message(
        chat_id, build_welcome(uid, free, style), reply_markup=image_welcome_kb()
    )

@image_dp.message(CommandStart())
async def image_start(message: Message):
    args = message.text.split()
    referrer_id = None
    if len(args) > 1 and args[1].startswith("ref_"):
        try:
            referrer_id = int(args[1].replace("ref_", ""))
        except ValueError:
            pass
    if referrer_id == message.from_user.id:
        referrer_id = None
    await send_welcome(
        message.chat.id, message.from_user.id,
        message.from_user.username or f"user_{message.from_user.id}",
        referrer_id,
    )

@image_dp.callback_query(F.data.startswith("ex:"))
async def cb_example(callback: CallbackQuery):
    idx = int(callback.data.split(":")[1])
    if idx < 0 or idx >= len(EXAMPLES):
        await callback.answer("Не найдено", show_alert=True)
        return
    _, prompt = EXAMPLES[idx]
    await callback.answer("🎨 Запускаю...")
    await submit_prompt_flow(callback.from_user.id, prompt)

@image_dp.callback_query(F.data == "pick_style")
async def cb_pick_style(callback: CallbackQuery):
    kb = []
    for key, (label, _) in STYLES.items():
        kb.append([InlineKeyboardButton(text=label, callback_data=f"setstyle:{key}")])
    kb.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="back_welcome")])
    await callback.message.edit_text(
        "🎨 <b>Выбери стиль по умолчанию</b>\n\n"
        "<i>Он будет применяться ко всем твоим генерациям.</i>",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=kb),
    )
    await callback.answer()

@image_dp.callback_query(F.data.startswith("setstyle:"))
async def cb_set_style(callback: CallbackQuery):
    style = callback.data.split(":")[1]
    if style not in STYLES:
        await callback.answer("Неизвестный стиль", show_alert=True)
        return
    await db.execute("UPDATE users SET preferred_style=? WHERE user_id=?", (style, callback.from_user.id))
    await callback.answer(f"✅ Стиль: {STYLES[style][0]}")
    await callback.message.edit_text(
        f"✅ <b>Стиль установлен</b>\n\n{STYLES[style][0]}",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="⬅️ Назад", callback_data="back_welcome")]
        ]),
    )

@image_dp.callback_query(F.data == "back_welcome")
async def cb_back_welcome(callback: CallbackQuery):
    row = await db.fetchone("SELECT free_gens, preferred_style FROM users WHERE user_id=?", (callback.from_user.id,))
    free = row["free_gens"] if row else 0
    style = (row["preferred_style"] if row else "auto") or "auto"
    await callback.message.edit_text(
        build_welcome(callback.from_user.id, free, style),
        reply_markup=image_welcome_kb(),
    )
    await callback.answer()

@image_dp.callback_query(F.data == "show_history")
async def cb_history(callback: CallbackQuery):
    rows = await db.fetchall(
        "SELECT id, prompt, style FROM image_history WHERE user_id=? ORDER BY id DESC LIMIT 10",
        (callback.from_user.id,),
    )
    if not rows:
        await callback.answer("📭 История пуста", show_alert=True)
        return
    kb = []
    for r in rows:
        emoji = STYLES.get(r["style"] or "auto", ("✨",))[0].split()[0]
        label = f"{emoji} {r['prompt'][:28]}"
        kb.append([InlineKeyboardButton(text=label, callback_data=f"hist:{r['id']}")])
    kb.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="back_welcome")])
    await callback.message.edit_text(
        "🖼 <b>Твоя галерея</b>\n\n"
        "<i>Тапни — пришлю картинку снова.</i>",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=kb),
    )
    await callback.answer()

@image_dp.callback_query(F.data.startswith("hist:"))
async def cb_hist_send(callback: CallbackQuery):
    hist_id = int(callback.data.split(":")[1])
    row = await db.fetchone(
        "SELECT file_id, prompt, style, eng_prompt FROM image_history WHERE id=? AND user_id=?",
        (hist_id, callback.from_user.id),
    )
    if not row or not row["file_id"]:
        await callback.answer("Не найдено", show_alert=True)
        return
    await callback.message.answer_photo(
        row["file_id"],
        caption=build_caption(row["prompt"], row["eng_prompt"] or "", row["style"] or "auto"),
    )
    await callback.answer()

@image_dp.callback_query(F.data.startswith("regen:"))
async def cb_regen(callback: CallbackQuery):
    hist_id = int(callback.data.split(":")[1])
    row = await db.fetchone(
        "SELECT prompt FROM image_history WHERE id=? AND user_id=?",
        (hist_id, callback.from_user.id),
    )
    if not row:
        await callback.answer("Не найдено", show_alert=True)
        return
    await callback.answer("🔄 Запускаю ещё раз...")
    await submit_prompt_flow(callback.from_user.id, row["prompt"])

@image_dp.callback_query(F.data == "how")
async def cb_how(callback: CallbackQuery):
    await callback.message.edit_text(
        "✨ <b>Как работает AURA AI</b>\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
        "1️⃣ Ты пишешь пару слов\n"
        "2️⃣ <b>Llama 3.3</b> распознаёт персонажа и составляет детальный промпт\n"
        "3️⃣ <b>FLUX</b> рисует картинку за ~15 секунд\n"
        "4️⃣ Оплата в <b>USDT</b> через xRocket\n\n"
        "🎁 <b>Первая генерация — бесплатно</b>\n"
        "✅ Оплату ловлю автоматически — ничего нажимать не надо",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="⬅️ Назад", callback_data="back_welcome")]
        ]),
    )
    await callback.answer()

@image_dp.callback_query(F.data == "partner")
async def cb_partner(callback: CallbackQuery):
    me = await partner_bot.get_me()
    await callback.message.edit_text(
        "💼 <b>AURA Partners</b>\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
        f"💰 <b>{REFERRAL_PERCENT:g}%</b> с каждого платежа\n"
        "👥 Приглашай друзей по реф-ссылке\n"
        "💳 Выводи на xRocket или USDT-кошелёк\n\n"
        "👇 Открой кабинет и забери свою ссылку:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="💼 Открыть кабинет", url=f"https://t.me/{me.username}")],
            [InlineKeyboardButton(text="⬅️ Назад", callback_data="back_welcome")],
        ]),
    )
    await callback.answer()

@image_dp.callback_query(F.data.startswith("chk:"))
async def cb_check_payment(callback: CallbackQuery):
    order_id = int(callback.data.split(":")[1])
    await callback.answer("🔄 Проверяю...")
    try:
        paid, _ = await try_process_order(order_id)
    except Exception as e:
        await callback.message.answer(f"❌ <code>{html.escape(str(e))[:200]}</code>")
        return
    if paid:
        with contextlib.suppress(Exception):
            await callback.message.edit_text("✅ <b>Оплата получена</b> — картинка летит в чат 🎨")
    else:
        await callback.message.answer(
            "⏳ <b>Оплата ещё не поступила</b>\n<i>Я сам пришлю картинку, как только она придёт.</i>"
        )

@image_dp.message(F.text & ~F.text.startswith("/"))
async def image_prompt(message: Message):
    uid = message.from_user.id
    prompt = message.text.strip()
    if len(prompt) < 2:
        await message.answer("⚠️ Напиши хотя бы 2 символа.")
        return
    await ensure_user(uid, message.from_user.username or f"user_{uid}")
    await submit_prompt_flow(uid, prompt)

# ═══════════════════════════════════════════════════════════
#                PARTNER BOT — UI
# ═══════════════════════════════════════════════════════════
def partner_menu_kb(uid: int):
    kb = [
        [InlineKeyboardButton(text="🔗 Моя ссылка", callback_data="p_ref"),
         InlineKeyboardButton(text="📊 Статистика", callback_data="p_stats")],
        [InlineKeyboardButton(text="👥 Рефералы", callback_data="p_refs"),
         InlineKeyboardButton(text="⚙️ Реквизиты", callback_data="p_details")],
        [InlineKeyboardButton(text="💸 Вывести", callback_data="p_withdraw")],
    ]
    if is_admin(uid):
        kb.append([InlineKeyboardButton(text="🛡 Админ-панель", callback_data="a_menu")])
    return InlineKeyboardMarkup(inline_keyboard=kb)

def build_partner_welcome(uid: int) -> str:
    admin_note = ""
    if is_admin(uid):
        admin_note = "\n\n🛡 <i>Тебе доступна админ-панель</i>"
    return (
        "💼 <b>AURA Partners</b>\n"
        "<i>Зарабатывай, приглашая друзей</i>\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
        f"💰 <b>{REFERRAL_PERCENT:g}%</b> с каждого платежа\n"
        f"👥 Приглашай по реф-ссылке\n"
        f"💳 Вывод на xRocket / USDT-кошелёк\n"
        f"📈 Минимум к выводу: <b>{MIN_WITHDRAW:g} USDT</b>"
        f"{admin_note}\n\n"
        "👇 <b>Выбери раздел:</b>"
    )

@partner_dp.message(CommandStart())
async def partner_start(message: Message):
    uid = message.from_user.id
    await ensure_user(uid, message.from_user.username or f"user_{uid}")
    await message.answer(build_partner_welcome(uid), reply_markup=partner_menu_kb(uid))

@partner_dp.callback_query(F.data == "p_ref")
async def p_ref(callback: CallbackQuery):
    me = await image_bot.get_me()
    link = f"https://t.me/{me.username}?start=ref_{callback.from_user.id}"
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text="📤 Поделиться",
            url=f"https://t.me/share/url?url={link}&text=Сделай картинку в AURA AI!",
        )],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="p_menu")],
    ])
    await callback.message.edit_text(
        "🔗 <b>Твоя партнёрская ссылка</b>\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
        f"<code>{link}</code>\n\n"
        f"Каждый, кто зайдёт по ней и оплатит картинку, принесёт тебе <b>{REFERRAL_PERCENT:g}%</b>.",
        reply_markup=kb,
    )
    await callback.answer()

@partner_dp.callback_query(F.data == "p_stats")
async def p_stats(callback: CallbackQuery):
    uid = callback.from_user.id
    user = await db.fetchone("SELECT balance FROM users WHERE user_id=?", (uid,))
    balance = user["balance"] if user else 0.0
    ref_count = (await db.fetchone(
        "SELECT COUNT(*) AS c FROM users WHERE referrer_id=?", (uid,)
    ))["c"]
    earned = (await db.fetchone(
        "SELECT COALESCE(SUM(amount), 0) AS s FROM referral_earnings WHERE referrer_id=?", (uid,)
    ))["s"]
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад", callback_data="p_menu")]])
    await callback.message.edit_text(
        "📊 <b>Статистика</b>\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
        f"👥 Рефералов: <b>{ref_count}</b>\n"
        f"💵 Всего заработано: <b>{earned:.2f} USDT</b>\n"
        f"💰 Доступно к выводу: <b>{balance:.2f} USDT</b>\n"
        f"📈 Ставка: <b>{REFERRAL_PERCENT:g}%</b>",
        reply_markup=kb,
    )
    await callback.answer()

@partner_dp.callback_query(F.data == "p_refs")
async def p_refs(callback: CallbackQuery):
    rows = await db.fetchall(
        "SELECT user_id, username, created_at FROM users "
        "WHERE referrer_id=? ORDER BY user_id DESC LIMIT 20",
        (callback.from_user.id,),
    )
    if not rows:
        text = "👥 <b>У тебя пока нет рефералов</b>\n\n<i>Поделись ссылкой, чтобы начать зарабатывать.</i>"
    else:
        text = "👥 <b>Твои рефералы</b>\n━━━━━━━━━━━━━━━━━━\n\n"
        for r in rows:
            uname = html.escape(r["username"] or f"user_{r['user_id']}")
            text += f"• @{uname} · <code>{r['user_id']}</code> · {r['created_at'][:10]}\n"
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад", callback_data="p_menu")]])
    await callback.message.edit_text(text, reply_markup=kb)
    await callback.answer()

@partner_dp.callback_query(F.data == "p_details")
async def p_details(callback: CallbackQuery):
    user = await db.fetchone(
        "SELECT xrocket_username, wallet_address FROM users WHERE user_id=?",
        (callback.from_user.id,),
    )
    xr = user["xrocket_username"] if user and user["xrocket_username"] else "не указан"
    wa = user["wallet_address"] if user and user["wallet_address"] else "не указан"
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✏️ Изменить xRocket", callback_data="p_set_xr")],
        [InlineKeyboardButton(text="✏️ Изменить кошелёк", callback_data="p_set_wallet")],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="p_menu")],
    ])
    await callback.message.edit_text(
        "⚙️ <b>Реквизиты для выплат</b>\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
        f"💎 xRocket: <code>{html.escape(xr)}</code>\n"
        f"🔗 Кошелёк: <code>{html.escape(wa)}</code>\n\n"
        "<i>Для автовыплаты через xRocket укажи username без @.</i>",
        reply_markup=kb,
    )
    await callback.answer()

@partner_dp.callback_query(F.data == "p_set_xr")
async def p_set_xr(callback: CallbackQuery):
    states.set(callback.from_user.id, "await_xr")
    await callback.message.answer("💎 <b>Напиши свой xRocket username</b> (без @):")
    await callback.answer()

@partner_dp.callback_query(F.data == "p_set_wallet")
async def p_set_wallet(callback: CallbackQuery):
    states.set(callback.from_user.id, "await_wallet")
    await callback.message.answer("🔗 <b>Напиши адрес кошелька</b> (например, USDT TRC-20):")
    await callback.answer()

@partner_dp.callback_query(F.data == "p_withdraw")
async def p_withdraw(callback: CallbackQuery):
    uid = callback.from_user.id
    user = await db.fetchone(
        "SELECT balance, xrocket_username, wallet_address FROM users WHERE user_id=?", (uid,)
    )
    if not user:
        await callback.answer("Сначала /start", show_alert=True)
        return
    balance, xr, wa = user["balance"], user["xrocket_username"], user["wallet_address"]
    if balance < MIN_WITHDRAW:
        await callback.answer(f"Минимум к выводу: {MIN_WITHDRAW:g} USDT", show_alert=True)
        return
    if not xr and not wa:
        await callback.answer("Сначала укажи реквизиты в «⚙️ Реквизиты»", show_alert=True)
        return

    affected = await db.execute(
        "UPDATE users SET balance = balance - ? WHERE user_id=? AND balance >= ?",
        (balance, uid, balance),
    )
    if affected != 1:
        await callback.answer("Баланс изменился. Попробуй снова.", show_alert=True)
        return
    await db.execute(
        "INSERT INTO payouts (user_id, amount, xrocket_username, wallet_address, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (uid, balance, xr or "", wa or "", now_iso()),
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад", callback_data="p_menu")]])
    await callback.message.edit_text(
        "✅ <b>Заявка на вывод создана</b>\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
        f"💸 Сумма: <b>{balance:.2f} USDT</b>\n"
        f"💎 xRocket: <code>{html.escape(xr or '—')}</code>\n"
        f"🔗 Кошелёк: <code>{html.escape(wa or '—')}</code>\n\n"
        "<i>Админ обработает в ближайшее время.</i>",
        reply_markup=kb,
    )
    await callback.answer("✅")

@partner_dp.callback_query(F.data == "p_menu")
async def p_menu(callback: CallbackQuery):
    await callback.message.edit_text(
        build_partner_welcome(callback.from_user.id),
        reply_markup=partner_menu_kb(callback.from_user.id),
    )
    await callback.answer()

# ═══════════════════════════════════════════════════════════
#                ADMIN PANEL
# ═══════════════════════════════════════════════════════════
def admin_menu_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📊 Статистика", callback_data="a_stats")],
        [InlineKeyboardButton(text="💸 Очередь выплат", callback_data="a_queue")],
        [InlineKeyboardButton(text="📢 Рассылка", callback_data="a_broadcast")],
        [InlineKeyboardButton(text="🎁 Выдать бесплатные", callback_data="a_grant")],
        [InlineKeyboardButton(text="💰 Изменить баланс", callback_data="a_balance")],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="p_menu")],
    ])

@partner_dp.callback_query(F.data == "a_menu")
async def a_menu(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔", show_alert=True)
        return
    await callback.message.edit_text(
        "🛡 <b>Админ-панель</b>\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
        "Выбери действие:",
        reply_markup=admin_menu_kb(),
    )
    await callback.answer()

@partner_dp.callback_query(F.data == "a_stats")
async def a_stats(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔", show_alert=True)
        return
    users = (await db.fetchone("SELECT COUNT(*) AS c FROM users"))["c"]
    orders = (await db.fetchone("SELECT COUNT(*) AS c FROM orders"))["c"]
    paid = (await db.fetchone("SELECT COUNT(*) AS c FROM payments"))["c"]
    revenue = (await db.fetchone("SELECT COALESCE(SUM(amount),0) AS s FROM payments"))["s"]
    pending = (await db.fetchone("SELECT COALESCE(SUM(amount),0) AS s FROM payouts WHERE status='pending'"))["s"]
    await callback.message.edit_text(
        "📊 <b>Статистика</b>\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
        f"👤 Юзеров: <b>{users}</b>\n"
        f"🧾 Заказов: <b>{orders}</b>\n"
        f"💳 Оплачено: <b>{paid}</b>\n"
        f"💰 Выручка: <b>{revenue:.2f} USDT</b>\n"
        f"💸 К выводу: <b>{pending:.2f} USDT</b>",
        reply_markup=admin_menu_kb(),
    )
    await callback.answer()

@partner_dp.callback_query(F.data == "a_queue")
async def a_queue(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔", show_alert=True)
        return
    payouts = await db.fetchall(
        "SELECT id, user_id, amount, xrocket_username, wallet_address "
        "FROM payouts WHERE status='pending' ORDER BY id"
    )
    if not payouts:
        await callback.message.edit_text(
            "📋 <b>Очередь выплат пуста</b>",
            reply_markup=admin_menu_kb(),
        )
        await callback.answer()
        return

    text = "💸 <b>Очередь выплат</b>\n━━━━━━━━━━━━━━━━━━\n\n"
    kb = []
    for p in payouts:
        u = await db.fetchone("SELECT username FROM users WHERE user_id=?", (p["user_id"],))
        uname = u["username"] if u else str(p["user_id"])
        target = p["xrocket_username"] or p["wallet_address"] or "—"
        text += (
            f"🔹 <b>#{p['id']}</b> · <b>{p['amount']:.2f} USDT</b>\n"
            f"   👤 @{html.escape(uname)} · <code>{p['user_id']}</code>\n"
            f"   💎 <code>{html.escape(target)}</code>\n\n"
        )
        kb.append([InlineKeyboardButton(
            text=f"✅ Выплатить #{p['id']} ({p['amount']:.2f})",
            callback_data=f"a_pay:{p['id']}",
        )])
    kb.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="a_menu")])
    await callback.message.edit_text(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=kb))
    await callback.answer()

@partner_dp.callback_query(F.data.startswith("a_pay:"))
async def a_pay(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔", show_alert=True)
        return
    payout_id = int(callback.data.split(":")[1])
    affected = await db.execute(
        "UPDATE payouts SET status='processing' WHERE id=? AND status='pending'", (payout_id,)
    )
    if affected != 1:
        await callback.answer("Уже обработано", show_alert=True)
        return
    row = await db.fetchone(
        "SELECT user_id, amount, xrocket_username, wallet_address FROM payouts WHERE id=?",
        (payout_id,),
    )
    if not row:
        await callback.answer("Не найдено", show_alert=True)
        return
    uid, amount = row["user_id"], row["amount"]
    xr, wa = row["xrocket_username"], row["wallet_address"]
    target = xr.lstrip("@") if xr else wa
    target_type = "telegram_username" if xr else "crypto_address"

    try:
        if not target:
            raise RuntimeError("Нет реквизитов")
        result = await rocket_payout(
            target=target, target_type=target_type, amount=amount,
            client_payout_id=f"aura_{payout_id}_{uid}",
        )
        await db.execute(
            "UPDATE payouts SET status='done', processed_at=? WHERE id=?",
            (now_iso(), payout_id),
        )
        await callback.message.edit_text(
            f"✅ <b>Выплата #{payout_id} выполнена</b>\n"
            f"━━━━━━━━━━━━━━━━━━\n\n"
            f"💸 Сумма: <b>{amount:.2f} USDT</b>\n"
            f"🎯 Получатель: <code>{html.escape(target)}</code>\n"
            f"📡 Ответ API: <code>{html.escape(str(result)[:180])}</code>",
            reply_markup=admin_menu_kb(),
        )
        await callback.answer("Выплачено!")
        with contextlib.suppress(Exception):
            await partner_bot.send_message(
                uid,
                f"💸 <b>Выплата выполнена</b>\n\n"
                f"<b>{amount:.2f} USDT</b> → <code>{html.escape(target)}</code>",
            )
    except Exception as e:
        await db.execute(
            "UPDATE payouts SET status='pending', error=? WHERE id=?",
            (str(e)[:200], payout_id),
        )
        await callback.message.edit_text(
            f"❌ <b>Ошибка выплаты #{payout_id}</b>\n<code>{html.escape(str(e))[:300]}</code>",
            reply_markup=admin_menu_kb(),
        )
        await callback.answer("Ошибка!", show_alert=True)

# ─── BROADCAST ───
@partner_dp.callback_query(F.data == "a_broadcast")
async def a_broadcast(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔", show_alert=True)
        return

    kb = [[InlineKeyboardButton(text="✉️ Новая рассылка", callback_data="a_bcast_new")]]
    rows = await db.fetchall(
        "SELECT id, sent_count, created_at FROM broadcasts "
        "WHERE deleted=0 ORDER BY id DESC LIMIT 5"
    )
    text = "📢 <b>Рассылка</b>\n━━━━━━━━━━━━━━━━━━\n\n"
    if not rows:
        text += "Пока нет активных рассылок."
    else:
        text += "Последние рассылки (тапни, чтобы удалить у всех):\n\n"
        for r in rows:
            date = r["created_at"][:16].replace("T", " ")
            kb.append([InlineKeyboardButton(
                text=f"🗑 Удалить #{r['id']} · {r['sent_count']} сообщ. · {date}",
                callback_data=f"a_bcast_del:{r['id']}",
            )])
    kb.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="a_menu")])
    await callback.message.edit_text(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=kb))
    await callback.answer()

@partner_dp.callback_query(F.data == "a_bcast_new")
async def a_bcast_new(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔", show_alert=True)
        return
    states.set(callback.from_user.id, "admin_broadcast")
    await callback.message.answer(
        "📢 <b>Напиши текст рассылки следующим сообщением.</b>\n\n"
        "Поддерживается HTML-разметка: <b>жирный</b>, <i>курсив</i>, <code>код</code>, <a href='...'>ссылка</a>.\n\n"
        "<i>После отправки можно будет отозвать у всех через раздел «Рассылка».</i>"
    )
    await callback.answer()

@partner_dp.callback_query(F.data.startswith("a_bcast_del:"))
async def a_bcast_del(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔", show_alert=True)
        return
    bcast_id = int(callback.data.split(":")[1])

    row = await db.fetchone("SELECT deleted FROM broadcasts WHERE id=?", (bcast_id,))
    if not row or row["deleted"] == 1:
        await callback.answer("Уже удалена", show_alert=True)
        return

    await callback.answer("🗑 Удаляю...")
    status_msg = await callback.message.answer(f"🗑 <b>Отзываю рассылку #{bcast_id}...</b>")

    rows = await db.fetchall(
        "SELECT user_id, message_id FROM broadcast_messages WHERE broadcast_id=?",
        (bcast_id,),
    )
    deleted = failed = 0
    for i, r in enumerate(rows, 1):
        try:
            await image_bot.delete_message(r["user_id"], r["message_id"])
            deleted += 1
        except Exception:
            failed += 1
        await asyncio.sleep(0.05)
        if i % 20 == 0:
            with contextlib.suppress(Exception):
                await status_msg.edit_text(f"🗑 Отзываю... {i}/{len(rows)}")

    await db.execute("DELETE FROM broadcast_messages WHERE broadcast_id=?", (bcast_id,))
    await db.execute("UPDATE broadcasts SET deleted=1 WHERE id=?", (bcast_id,))

    with contextlib.suppress(Exception):
        await status_msg.edit_text(
            f"🗑 <b>Рассылка #{bcast_id} удалена</b>\n"
            f"━━━━━━━━━━━━━━━━━━\n\n"
            f"✅ Удалено сообщений: <b>{deleted}</b>\n"
            f"⚠️ Не удалось (старые / заблокировали бота): <b>{failed}</b>",
            reply_markup=admin_menu_kb(),
        )

async def send_broadcast(admin_id: int, text: str) -> int:
    broadcast_id = await db.insert_returning_id(
        "INSERT INTO broadcasts (admin_id, text, created_at) VALUES (?, ?, ?) RETURNING id",
        (admin_id, text, now_iso()),
    )

    users = await db.fetchall("SELECT user_id FROM users")
    sent = failed = 0
    status_msg = await partner_bot.send_message(admin_id, f"📢 Отправляю... 0/{len(users)}")

    for i, row in enumerate(users, 1):
        try:
            msg = await image_bot.send_message(row["user_id"], text)
            await db.execute(
                "INSERT INTO broadcast_messages (broadcast_id, user_id, message_id) VALUES (?, ?, ?)",
                (broadcast_id, row["user_id"], msg.message_id),
            )
            sent += 1
        except Exception:
            failed += 1
        await asyncio.sleep(0.05)
        if i % 20 == 0:
            with contextlib.suppress(Exception):
                await status_msg.edit_text(f"📢 Отправляю... {i}/{len(users)}")

    await db.execute(
        "UPDATE broadcasts SET sent_count=?, failed_count=? WHERE id=?",
        (sent, failed, broadcast_id),
    )
    with contextlib.suppress(Exception):
        await status_msg.edit_text(
            f"✅ <b>Рассылка #{broadcast_id} отправлена</b>\n"
            f"━━━━━━━━━━━━━━━━━━\n\n"
            f"📤 Доставлено: <b>{sent}</b>\n"
            f"❌ Ошибок: <b>{failed}</b>\n\n"
            f"<i>Отозвать можно в разделе «📢 Рассылка».</i>",
            reply_markup=admin_menu_kb(),
        )
    return broadcast_id

@partner_dp.callback_query(F.data == "a_grant")
async def a_grant(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔", show_alert=True)
        return
    states.set(callback.from_user.id, "admin_grant")
    await callback.message.answer(
        "🎁 <b>Выдать бесплатные генерации</b>\n\n"
        "Отправь: <code>user_id количество</code>\n"
        "Пример: <code>123456789 5</code>"
    )
    await callback.answer()

@partner_dp.callback_query(F.data == "a_balance")
async def a_balance(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔", show_alert=True)
        return
    states.set(callback.from_user.id, "admin_balance")
    await callback.message.answer(
        "💰 <b>Изменить баланс</b>\n\n"
        "Отправь: <code>user_id сумма</code>\n"
        "Пример: <code>123456789 10.5</code>\n"
        "<i>Сумма может быть отрицательной.</i>"
    )
    await callback.answer()

# ═══════════════════════════════════════════════════════════
#                PARTNER — TEXT STATE HANDLER
# ═══════════════════════════════════════════════════════════
@partner_dp.message(F.text & ~F.text.startswith("/"))
async def partner_text(message: Message):
    uid = message.from_user.id
    state = states.get(uid)
    text = message.text.strip()

    if state == "await_xr":
        val = text.lstrip("@")
        await db.execute("UPDATE users SET xrocket_username=? WHERE user_id=?", (val, uid))
        states.pop(uid)
        await message.answer(
            f"✅ <b>xRocket username сохранён</b>\n<code>{html.escape(val)}</code>",
            reply_markup=partner_menu_kb(uid),
        )
        return

    if state == "await_wallet":
        await db.execute("UPDATE users SET wallet_address=? WHERE user_id=?", (text, uid))
        states.pop(uid)
        await message.answer(
            f"✅ <b>Кошелёк сохранён</b>\n<code>{html.escape(text)}</code>",
            reply_markup=partner_menu_kb(uid),
        )
        return

    if state == "admin_broadcast":
        if not is_admin(uid):
            states.pop(uid)
            return
        states.pop(uid)
        await send_broadcast(uid, text)
        return

    if state == "admin_grant":
        if not is_admin(uid):
            states.pop(uid)
            return
        parts = text.split()
        if len(parts) != 2:
            await message.answer("❌ Формат: <code>user_id количество</code>")
            return
        try:
            target_uid, cnt = int(parts[0]), int(parts[1])
        except ValueError:
            await message.answer("❌ Неверные числа")
            return
        affected = await db.execute(
            "UPDATE users SET free_gens = free_gens + ? WHERE user_id=?", (cnt, target_uid)
        )
        states.pop(uid)
        if affected != 1:
            await message.answer(f"❌ Пользователь <code>{target_uid}</code> не найден")
            return
        await message.answer(
            f"✅ <b>Готово</b>\n\n<code>{target_uid}</code> → <b>+{cnt}</b> бесплатных генераций",
            reply_markup=admin_menu_kb(),
        )
        return

    if state == "admin_balance":
        if not is_admin(uid):
            states.pop(uid)
            return
        parts = text.split()
        if len(parts) != 2:
            await message.answer("❌ Формат: <code>user_id сумма</code>")
            return
        try:
            target_uid, amt = int(parts[0]), float(parts[1])
        except ValueError:
            await message.answer("❌ Неверные числа")
            return
        affected = await db.execute(
            "UPDATE users SET balance = balance + ? WHERE user_id=?", (amt, target_uid)
        )
        states.pop(uid)
        if affected != 1:
            await message.answer(f"❌ Пользователь <code>{target_uid}</code> не найден")
            return
        await message.answer(
            f"✅ <b>Баланс изменён</b>\n\n<code>{target_uid}</code> → <b>{amt:+.2f} USDT</b>",
            reply_markup=admin_menu_kb(),
        )
        return

    await message.answer("👇 Используй меню ниже:", reply_markup=partner_menu_kb(uid))

# ═══════════════════════════════════════════════════════════
#                BACKGROUND TASKS
# ═══════════════════════════════════════════════════════════
async def payment_watcher():
    log.info("payment_watcher started")
    while True:
        try:
            await asyncio.sleep(15)
            cutoff = (
                datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=15)
            ).strftime("%Y-%m-%dT%H:%M:%S")
            rows = await db.fetchall(
                "SELECT id FROM orders WHERE status='pending' AND created_at > ?",
                (cutoff,),
            )
            for row in rows:
                try:
                    await asyncio.wait_for(try_process_order(row["id"]), timeout=25)
                except asyncio.TimeoutError:
                    log.warning("watcher timeout on order %s", row["id"])
                except Exception as e:
                    log.warning("watcher order %s: %s", row["id"], e)
        except asyncio.CancelledError:
            log.info("payment_watcher stopped")
            break
        except Exception:
            log.exception("watcher loop error")

async def recovery_on_startup():
    rows = await db.fetchall("SELECT id FROM orders WHERE status='paid' AND generated=0 LIMIT 50")
    for row in rows:
        log.info("recovery order %s", row["id"])
        try:
            await process_paid_order(row["id"])
        except Exception:
            log.exception("recovery failed for %s", row["id"])

async def health(request):
    return web.json_response({
        "status": "ok",
        "db": "turso" if db._is_turso else "local",
        "time": now_iso(),
        "price_usdt": PRICE_USDT,
    })

async def ping(request):
    return web.Response(text="pong")

async def self_ping():
    if not RENDER_URL:
        return
    async with ClientSession(timeout=ClientTimeout(total=20)) as s:
        while True:
            await asyncio.sleep(600)
            try:
                async with s.get(RENDER_URL) as r:
                    log.info("self-ping %s", r.status)
            except Exception as e:
                log.warning("self-ping failed: %s", e)

# ═══════════════════════════════════════════════════════════
#                        STARTUP
# ═══════════════════════════════════════════════════════════
@image_dp.startup()
async def image_on_startup():
    await image_bot.delete_webhook(drop_pending_updates=True)
    await image_bot.set_my_commands([BotCommand(command="start", description="🚀 Запустить AURA AI")])

@partner_dp.startup()
async def partner_on_startup():
    await partner_bot.delete_webhook(drop_pending_updates=True)
    await partner_bot.set_my_commands([BotCommand(command="start", description="💼 Открыть кабинет")])

# ═══════════════════════════════════════════════════════════
#                        MAIN
# ═══════════════════════════════════════════════════════════
async def main():
    await db.connect()
    await recovery_on_startup()

    app = web.Application()
    app.router.add_get("/", health)
    app.router.add_get("/ping", ping)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    log.info("Web server on :%s", PORT)

    watcher_task = asyncio.create_task(payment_watcher())
    ping_task = asyncio.create_task(self_ping()) if RENDER_URL else None

    try:
        await asyncio.gather(
            image_dp.start_polling(image_bot),
            partner_dp.start_polling(partner_bot),
        )
    finally:
        log.info("Shutting down...")
        watcher_task.cancel()
        if ping_task:
            ping_task.cancel()
        with contextlib.suppress(Exception):
            await watcher_task
        await db.close()
        await runner.cleanup()

if __name__ == "__main__":
    asyncio.run(main())
