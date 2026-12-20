import asyncio
import base64
import html
import json
import logging
import os
import sqlite3
from datetime import datetime
from aiohttp import web, ClientSession, ClientTimeout
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import CommandStart, Command
from aiogram.types import (
    Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton,
    BufferedInputFile
)

# --- НАСТРОЙКИ ---
IMAGE_BOT_TOKEN = os.getenv("IMAGE_BOT_TOKEN") or os.getenv("BOT_TOKEN")
PARTNER_BOT_TOKEN = os.getenv("PARTNER_BOT_TOKEN")
XROCKET_API_KEY = os.getenv("XROCKET_API_KEY")
CF_ACCOUNT_ID = os.getenv("CF_ACCOUNT_ID")
CF_API_TOKEN = os.getenv("CF_API_TOKEN")
PRICE_USDT = float(os.getenv("PRICE_USDT", "5"))
REFERRAL_PERCENT = float(os.getenv("REFERRAL_PERCENT", "20"))
MIN_WITHDRAW = float(os.getenv("MIN_WITHDRAW", "1"))
PORT = int(os.getenv("PORT", "10000"))
RENDER_URL = os.getenv("RENDER_EXTERNAL_URL", "")
SHOW_PROMPT = os.getenv("SHOW_PROMPT", "1") == "1"

ADMIN_IDS = set()
for var in ("ADMIN_IDS", "ADMIN_ID", "ADMIN_ID_2"):
    val = os.getenv(var, "")
    for item in val.replace(" ", ",").split(","):
        if item.strip():
            ADMIN_IDS.add(item.strip())

if not IMAGE_BOT_TOKEN:
    raise ValueError("Не задан IMAGE_BOT_TOKEN (или BOT_TOKEN)")
if not PARTNER_BOT_TOKEN:
    raise ValueError("Не задан PARTNER_BOT_TOKEN")
if not XROCKET_API_KEY or not CF_ACCOUNT_ID or not CF_API_TOKEN:
    raise ValueError("Не заданы XROCKET_API_KEY / CF_ACCOUNT_ID / CF_API_TOKEN")

XROCKET_BASE = "https://pay.api.xrocket.exchange/api/v1"

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

image_bot = Bot(
    token=IMAGE_BOT_TOKEN,
    default=DefaultBotProperties(parse_mode=ParseMode.HTML)
)
partner_bot = Bot(
    token=PARTNER_BOT_TOKEN,
    default=DefaultBotProperties(parse_mode=ParseMode.HTML)
)
image_dp = Dispatcher()
partner_dp = Dispatcher()

def is_admin(user_id: int) -> bool:
    return str(user_id) in ADMIN_IDS

# --- БАЗА ДАННЫХ (общая для двух ботов) ---
conn = sqlite3.connect("orders.db", check_same_thread=False)
cursor = conn.cursor()

cursor.execute("""
CREATE TABLE IF NOT EXISTS orders (
    user_id INTEGER PRIMARY KEY,
    invoice_id TEXT,
    prompt TEXT,
    status TEXT DEFAULT 'pending'
)
""")

cursor.execute("""
CREATE TABLE IF NOT EXISTS users (
    user_id INTEGER PRIMARY KEY,
    username TEXT,
    referrer_id INTEGER,
    balance REAL DEFAULT 0.0,
    xrocket_username TEXT,
    wallet_address TEXT,
    created_at TEXT
)
""")

cursor.execute("""
CREATE TABLE IF NOT EXISTS payout_queue (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER,
    amount REAL,
    xrocket_username TEXT,
    wallet_address TEXT,
    status TEXT DEFAULT 'pending',
    created_at TEXT
)
""")
conn.commit()

user_states = {}

def get_user(user_id: int):
    cursor.execute(
        "SELECT user_id, username, referrer_id, balance, xrocket_username, wallet_address "
        "FROM users WHERE user_id = ?", (user_id,)
    )
    return cursor.fetchone()

def save_user(user_id: int, username: str, referrer_id: int = None):
    cursor.execute("SELECT user_id FROM users WHERE user_id = ?", (user_id,))
    if cursor.fetchone():
        cursor.execute("UPDATE users SET username = ? WHERE user_id = ?", (username, user_id))
    else:
        cursor.execute(
            "INSERT INTO users (user_id, username, referrer_id, created_at) VALUES (?, ?, ?, ?)",
            (user_id, username, referrer_id, datetime.now().isoformat())
        )
    conn.commit()

def add_balance(user_id: int, amount: float):
    cursor.execute("UPDATE users SET balance = balance + ? WHERE user_id = ?", (amount, user_id))
    conn.commit()

def deduct_balance(user_id: int, amount: float):
    cursor.execute("UPDATE users SET balance = balance - ? WHERE user_id = ?", (amount, user_id))
    conn.commit()

def set_payout_details(user_id: int, xrocket_username: str = None, wallet_address: str = None):
    if xrocket_username is not None:
        cursor.execute("UPDATE users SET xrocket_username = ? WHERE user_id = ?", (xrocket_username, user_id))
    if wallet_address is not None:
        cursor.execute("UPDATE users SET wallet_address = ? WHERE user_id = ?", (wallet_address, user_id))
    conn.commit()

def get_referrer(user_id: int):
    cursor.execute("SELECT referrer_id FROM users WHERE user_id = ?", (user_id,))
    row = cursor.fetchone()
    return row[0] if row else None

def get_referral_count(user_id: int) -> int:
    cursor.execute("SELECT COUNT(*) FROM users WHERE referrer_id = ?", (user_id,))
    return cursor.fetchone()[0]

def add_payout_request(user_id: int, amount: float, xrocket_username: str, wallet_address: str):
    cursor.execute(
        "INSERT INTO payout_queue (user_id, amount, xrocket_username, wallet_address, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (user_id, amount, xrocket_username, wallet_address, datetime.now().isoformat())
    )
    conn.commit()

def get_pending_payouts():
    cursor.execute(
        "SELECT id, user_id, amount, xrocket_username, wallet_address "
        "FROM payout_queue WHERE status = 'pending' ORDER BY id"
    )
    return cursor.fetchall()

def mark_payout_done(payout_id: int, status: str = "done"):
    cursor.execute("UPDATE payout_queue SET status = ? WHERE id = ?", (status, payout_id))
    conn.commit()

# --- XROCKET: ИНВОЙСЫ ---
def rocket_headers():
    return {"Authorization": f"Bearer {XROCKET_API_KEY}", "Content-Type": "application/json"}

async def create_xrocket_invoice(amount: float, prompt: str):
    url = f"{XROCKET_BASE}/invoices"
    payload = {
        "priceAmount": str(amount),
        "priceCurrency": "USDT",
        "numPayments": 1,
        "payCurrencies": ["USDT"],
        "description": f"AURA AI: {prompt[:60]}",
        "expiresIn": 3600000
    }
    async with ClientSession() as session:
        async with session.post(url, json=payload, headers=rocket_headers()) as resp:
            text = await resp.text()
            if resp.status != 201:
                raise Exception(f"xRocket invoice HTTP {resp.status}: {text[:250]}")
            return await resp.json()

async def check_xrocket_payment(invoice_id: str) -> bool:
    url = f"{XROCKET_BASE}/invoice/payments"
    params = {"invoiceId": invoice_id}
    async with ClientSession() as session:
        async with session.get(url, headers=rocket_headers(), params=params) as resp:
            if resp.status != 200:
                return False
            data = await resp.json()
            for item in data.get("items", []):
                if item.get("status") in ("paid", "completed"):
                    return True
            return False

# --- XROCKET: ВЫПЛАТЫ ---
async def rocket_payout(target: str, target_type: str, asset: str, amount: float, client_payout_id: str):
    url = f"{XROCKET_BASE}/payouts"
    payload = {
        "clientPayoutId": client_payout_id,
        "target": target,
        "targetType": target_type,
        "asset": asset,
        "amount": str(amount),
        "description": "AURA Partners: реферальная выплата"
    }
    async with ClientSession() as session:
        async with session.post(url, json=payload, headers=rocket_headers()) as resp:
            text = await resp.text()
            logging.info(f"xRocket payout {resp.status}: {text[:300]}")
            if resp.status != 201:
                raise Exception(f"Payout HTTP {resp.status}: {text[:250]}")
            return await resp.json()

# --- ГЕНЕРАЦИЯ ---
SYSTEM_PROMPT = (
    "You are an elite visual prompt engineer and pop-culture encyclopedia. "
    "The user gives a short name, character, object or idea (often in Russian). "
    "1) Identify exactly who or what it is, including fictional characters from comics, anime, games, movies, history or memes. "
    "2) Write a precise, dense English image-generation prompt describing canon visual traits: face/mask, costume/armor, colors, accessories, pose, background, lighting, camera lens, art style and quality. "
    "Keep it 60–110 words. Output ONLY the final English prompt. No explanations, no quotes, no markdown."
)

async def enhance_prompt(user_prompt: str) -> str:
    url = (
        f"https://api.cloudflare.com/client/v4/accounts/"
        f"{CF_ACCOUNT_ID}/ai/run/@cf/meta/llama-3.3-70b-instruct-fp8-fast"
    )
    headers = {"Authorization": f"Bearer {CF_API_TOKEN}", "Content-Type": "application/json"}
    payload = {
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt}
        ],
        "max_tokens": 320,
        "temperature": 0.4
    }
    try:
        async with ClientSession(timeout=ClientTimeout(total=45)) as session:
            async with session.post(url, json=payload, headers=headers) as resp:
                if resp.status != 200:
                    return user_prompt
                data = await resp.json()
                res = ((data.get("result") or {}).get("response") or "").strip().strip('"')
                return res[:1800] if len(res) > 15 else user_prompt
    except Exception:
        return user_prompt

async def generate_image_bytes(user_prompt: str):
    eng_prompt = await enhance_prompt(user_prompt)
    url = (
        f"https://api.cloudflare.com/client/v4/accounts/"
        f"{CF_ACCOUNT_ID}/ai/run/@cf/black-forest-labs/flux-1-schnell"
    )
    headers = {"Authorization": f"Bearer {CF_API_TOKEN}", "Content-Type": "application/json"}
    payload = {"prompt": eng_prompt[:2048], "steps": 8}
    async with ClientSession(timeout=ClientTimeout(total=120)) as session:
        async with session.post(url, json=payload, headers=headers) as resp:
            text = await resp.text()
            if resp.status != 200:
                raise Exception(f"Flux HTTP {resp.status}: {text[:250]}")
            data = json.loads(text)
            if not data.get("success"):
                raise Exception(f"Flux error: {data.get('errors')}")
            return base64.b64decode(data["result"]["image"]), eng_prompt

def build_caption(user_prompt: str, eng_prompt: str) -> str:
    cap = f"🎨 <b>AURA AI • Результат</b>\n\n<i>{html.escape(user_prompt[:150])}</i>"
    if SHOW_PROMPT:
        cap += f"\n\n<blockquote>🧠 {html.escape(eng_prompt[:450])}</blockquote>"
    return cap

# ============================================================
#                    БОТ №1 — ГЕНЕРАТОР
# ============================================================
def image_menu_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✨ Как это работает", callback_data="how_it_works")],
        [InlineKeyboardButton(text="👥 Партнёрам", callback_data="go_partner_info")]
    ])

@image_dp.message(CommandStart())
async def image_start(message: Message):
    args = message.text.split()
    referrer_id = None
    if len(args) > 1 and args[1].startswith("ref_"):
        try:
            referrer_id = int(args[1].replace("ref_", ""))
        except ValueError:
            pass

    uid = message.from_user.id
    uname = message.from_user.username or f"user_{uid}"
    save_user(uid, uname, referrer_id)

    admin_note = "\n👑 <b>У тебя безлимит (админ).</b>" if is_admin(uid) else ""
    await message.answer(
        "╔══════════════════════╗\n"
        "   <b>AURA AI • IMAGE ENGINE</b>\n"
        "╚══════════════════════╝\n\n"
        "Напиши одно слово или фразу — например:\n"
        "<blockquote>доктор дум</blockquote>\n"
        "Я сам распознаю персонажа, распишу детали и нарисую.\n\n"
        f"💎 Стоимость: <b>{PRICE_USDT} USDT</b> (xRocket Pay)"
        f"{admin_note}",
        reply_markup=image_menu_kb()
    )

@image_dp.callback_query(F.data == "how_it_works")
async def image_how(callback: CallbackQuery):
    await callback.answer()
    await callback.message.answer(
        "🧠 <b>Как работает AURA:</b>\n"
        "1. Ты пишешь короткий запрос.\n"
        "2. Llama 3.3 распознаёт персонажа и составляет точное описание на английском.\n"
        "3. FLUX рисует 8-шаговое изображение.\n"
        "4. Оплата USDT через xRocket."
    )

@image_dp.callback_query(F.data == "go_partner_info")
async def image_partner_info(callback: CallbackQuery):
    await callback.answer()
    me = await partner_bot.get_me()
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="💼 Открыть кабинет партнёра", url=f"https://t.me/{me.username}")]
    ])
    await callback.message.answer(
        f"👥 Получай <b>{REFERRAL_PERCENT}%</b> с каждого платежа приглашённых.\n"
        "Открой партнёрский бот и забери свою реф-ссылку:",
        reply_markup=kb
    )

@image_dp.message(F.text & ~F.text.startswith("/"))
async def image_prompt(message: Message):
    uid = message.from_user.id
    prompt = message.text.strip()
    if len(prompt) < 2:
        await message.answer("⚠️ Напиши хотя бы 2 символа.")
        return

    if is_admin(uid):
        loading = await message.answer("👑 <b>AURA (админ):</b> генерирую...")
        try:
            img_bytes, eng = await generate_image_bytes(prompt)
            photo = BufferedInputFile(img_bytes, filename="aura.png")
            await message.answer_photo(photo=photo, caption=build_caption(prompt, eng))
            await loading.delete()
        except Exception as e:
            await loading.edit_text(f"⚠️ Ошибка: <code>{html.escape(str(e))}</code>")
        return

    status_msg = await message.answer("⏳ AURA создаёт счёт...")
    try:
        invoice = await create_xrocket_invoice(PRICE_USDT, prompt)
        invoice_id = str(invoice["id"])
        pay_link = invoice["links"]["telegramBotLink"]
        cursor.execute(
            "REPLACE INTO orders (user_id, invoice_id, prompt, status) VALUES (?, ?, ?, 'pending')",
            (uid, invoice_id, prompt)
        )
        conn.commit()
    except Exception as e:
        await status_msg.edit_text(f"❌ Ошибка счёта: <code>{html.escape(str(e))}</code>")
        return

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"💎 Оплатить {PRICE_USDT} USDT", url=pay_link)],
        [InlineKeyboardButton(text="🔄 Проверить оплату", callback_data="check_payment")]
    ])
    await status_msg.edit_text(
        f"🖼 <b>Запрос:</b> <i>{html.escape(prompt[:150])}</i>\n\n"
        f"💎 <b>К оплате:</b> {PRICE_USDT} USDT\n"
        f"🧾 <b>Счёт:</b> <code>{invoice_id}</code>",
        reply_markup=kb
    )

@image_dp.callback_query(F.data == "check_payment")
async def image_check_payment(callback: CallbackQuery):
    uid = callback.from_user.id
    cursor.execute("SELECT invoice_id, prompt, status FROM orders WHERE user_id = ?", (uid,))
    row = cursor.fetchone()
    if not row:
        await callback.answer("Счёт не найден. Отправь запрос заново.", show_alert=True)
        return

    invoice_id, prompt, status = row
    if status == "paid":
        await callback.answer("Счёт уже оплачен.", show_alert=True)
        return

    await callback.answer("Проверяю...")
    try:
        paid = await check_xrocket_payment(invoice_id)
    except Exception as e:
        await callback.message.answer(f"❌ Ошибка проверки: <code>{html.escape(str(e))}</code>")
        return

    if not paid:
        await callback.message.answer("⏳ Оплата ещё не поступила. Подожди 10–30 сек и нажми снова.")
        return

    cursor.execute("UPDATE orders SET status = 'paid' WHERE user_id = ?", (uid,))
    conn.commit()

    # Начисляем реферальный бонус
    referrer_id = get_referrer(uid)
    if referrer_id:
        bonus = round(PRICE_USDT * REFERRAL_PERCENT / 100, 2)
        add_balance(referrer_id, bonus)
        ref_user = get_user(referrer_id)
        new_bal = ref_user[3] if ref_user else bonus
        try:
            await partner_bot.send_message(
                referrer_id,
                "💼 <b>AURA Partners • Бонус</b>\n\n"
                f"Твой реферал оплатил генерацию.\n"
                f"💰 Начислено: <b>+{bonus:.2f} USDT</b>\n"
                f"📊 Баланс: <b>{new_bal:.2f} USDT</b>\n\n"
                "Открой кабинет, чтобы вывести в очередь."
            )
        except Exception:
            pass

    loading = await callback.message.answer("✅ Оплата получена! AURA рисует...")
    try:
        img_bytes, eng = await generate_image_bytes(prompt)
        photo = BufferedInputFile(img_bytes, filename="aura.png")
        await callback.message.answer_photo(photo=photo, caption=build_caption(prompt, eng))
        await loading.delete()
    except Exception as e:
        await loading.edit_text(
            f"⚠️ Оплата прошла, но генерация не удалась: <code>{html.escape(str(e))}</code>\n"
            "Нажми «Проверить оплату» ещё раз."
        )

# ============================================================
#              БОТ №2 — ПАРТНЁРСКИЙ КАБИНЕТ + АДМИНКА
# ============================================================
def partner_menu_kb(uid: int):
    kb = [
        [InlineKeyboardButton(text="🔗 Моя реф-ссылка", callback_data="p_ref_link")],
        [InlineKeyboardButton(text="📊 Статистика и баланс", callback_data="p_stats")],
        [InlineKeyboardButton(text="⚙️ Реквизиты выплат", callback_data="p_details")],
        [InlineKeyboardButton(text="💸 Вывести в очередь", callback_data="p_withdraw")],
    ]
    if is_admin(uid):
        kb.append([InlineKeyboardButton(text="🛡 Админ-центр: очередь выплат", callback_data="a_queue")])
    return InlineKeyboardMarkup(inline_keyboard=kb)

@partner_dp.message(CommandStart())
async def partner_start(message: Message):
    uid = message.from_user.id
    uname = message.from_user.username or f"user_{uid}"
    save_user(uid, uname)

    admin_note = "\n\n🛡 <b>Тебе доступен Админ-центр выплат.</b>" if is_admin(uid) else ""
    await message.answer(
        "╔══════════════════════╗\n"
        "  <b>AURA Partners • CABINET</b>\n"
        "╚══════════════════════╝\n\n"
        "Здесь ты получаешь <b>20% (1 USDT)</b> с каждой оплаты приглашённых.\n"
        "Выбери раздел ниже:"
        f"{admin_note}",
        reply_markup=partner_menu_kb(uid)
    )

@partner_dp.callback_query(F.data == "p_ref_link")
async def partner_ref_link(callback: CallbackQuery):
    uid = callback.from_user.id
    me = await image_bot.get_me()
    ref_link = f"https://t.me/{me.username}?start=ref_{uid}"
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text="📤 Поделиться ссылкой",
            url=f"https://t.me/share/url?url={ref_link}&text=Сделай картинку в AURA AI!"
        )],
        [InlineKeyboardButton(text="⬅️ В меню", callback_data="p_menu")]
    ])
    await callback.message.edit_text(
        "🔗 <b>Твоя партнёрская ссылка:</b>\n\n"
        f"<code>{ref_link}</code>\n\n"
        "Каждый, кто зайдёт по ней в бот-генератор и оплатит картинку, "
        f"принесёт тебе <b>{REFERRAL_PERCENT}%</b>.",
        reply_markup=kb
    )
    await callback.answer()

@partner_dp.callback_query(F.data == "p_stats")
async def partner_stats(callback: CallbackQuery):
    uid = callback.from_user.id
    user = get_user(uid)
    balance = user[3] if user else 0.0
    ref_count = get_referral_count(uid)
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ В меню", callback_data="p_menu")]])
    await callback.message.edit_text(
        "📊 <b>Статистика партнёра</b>\n\n"
        f"👥 Приглашено: <b>{ref_count}</b>\n"
        f"💰 Доступно к выводу: <b>{balance:.2f} USDT</b>\n"
        f"📈 Ставка: <b>{REFERRAL_PERCENT}%</b> с платежа",
        reply_markup=kb
    )
    await callback.answer()

@partner_dp.callback_query(F.data == "p_details")
async def partner_details(callback: CallbackQuery):
    uid = callback.from_user.id
    user = get_user(uid)
    xr = (user[4] if user and user[4] else "не указан")
    wa = (user[5] if user and user[5] else "не указан")
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✏️ Изменить xRocket username", callback_data="p_set_xr")],
        [InlineKeyboardButton(text="✏️ Изменить кошелёк", callback_data="p_set_wallet")],
        [InlineKeyboardButton(text="⬅️ В меню", callback_data="p_menu")]
    ])
    await callback.message.edit_text(
        "⚙️ <b>Реквизиты для выплат</b>\n\n"
        f"💎 xRocket username: <code>{html.escape(xr)}</code>\n"
        f"🔗 Крипто-кошелёк: <code>{html.escape(wa)}</code>\n\n"
        "Для автовыплаты через xRocket укажи свой <b>username без @</b>.",
        reply_markup=kb
    )
    await callback.answer()

@partner_dp.callback_query(F.data == "p_set_xr")
async def partner_set_xr(callback: CallbackQuery):
    user_states[callback.from_user.id] = "await_xr"
    await callback.message.answer("Напиши свой <b>xRocket username</b> (без @):")
    await callback.answer()

@partner_dp.callback_query(F.data == "p_set_wallet")
async def partner_set_wallet(callback: CallbackQuery):
    user_states[callback.from_user.id] = "await_wallet"
    await callback.message.answer("Напиши адрес кошелька (например, USDT TRC-20):")
    await callback.answer()

@partner_dp.callback_query(F.data == "p_withdraw")
async def partner_withdraw(callback: CallbackQuery):
    uid = callback.from_user.id
    user = get_user(uid)
    if not user:
        await callback.answer("Сначала нажми /start", show_alert=True)
        return

    balance = user[3]
    xr = user[4]
    wa = user[5]

    if balance < MIN_WITHDRAW:
        await callback.answer(f"Минимум для вывода: {MIN_WITHDRAW:.2f} USDT", show_alert=True)
        return
    if not xr and not wa:
        await callback.answer("Сначала укажи xRocket username в «Реквизиты».", show_alert=True)
        return

    add_payout_request(uid, balance, xr or "", wa or "")
    deduct_balance(uid, balance)
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ В меню", callback_data="p_menu")]])
    await callback.message.edit_text(
        "✅ <b>Заявка создана и поставлена в очередь!</b>\n\n"
        f"💸 Сумма: <b>{balance:.2f} USDT</b>\n"
        f"💎 xRocket: <code>{html.escape(xr or '—')}</code>\n"
        f"🔗 Кошелёк: <code>{html.escape(wa or '—')}</code>\n\n"
        "Админ обработает выплату в ближайшее время.",
        reply_markup=kb
    )
    await callback.answer()

@partner_dp.callback_query(F.data == "p_menu")
async def partner_menu(callback: CallbackQuery):
    await callback.message.edit_text("Выбери раздел:", reply_markup=partner_menu_kb(callback.from_user.id))
    await callback.answer()

# --- АДМИН-ЦЕНТР ВЫПЛАТ В БОТЕ №2 ---
@partner_dp.callback_query(F.data == "a_queue")
async def admin_queue(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔ Нет доступа", show_alert=True)
        return

    payouts = get_pending_payouts()
    if not payouts:
        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ В меню", callback_data="p_menu")]])
        await callback.message.edit_text("📋 Очередь выплат пуста.", reply_markup=kb)
        await callback.answer()
        return

    text = "🛡 <b>АДМИН-ЦЕНТР • Очередь выплат</b>\n\n"
    kb = []
    for pid, uid, amount, xr, wa in payouts:
        u = get_user(uid)
        uname = u[1] if u else str(uid)
        target = xr or wa or "нет реквизитов"
        text += (
            f"🔹 <b>#{pid}</b> — <b>{amount:.2f} USDT</b>\n"
            f"   👤 @{html.escape(uname)} (<code>{uid}</code>)\n"
            f"   💎 <code>{html.escape(target)}</code>\n\n"
        )
        kb.append([InlineKeyboardButton(
            text=f"✅ Выплатить #{pid} ({amount:.2f} USDT)",
            callback_data=f"a_pay_{pid}"
        )])

    kb.append([InlineKeyboardButton(text="⬅️ В меню", callback_data="p_menu")])
    await callback.message.edit_text(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=kb))
    await callback.answer()

@partner_dp.callback_query(F.data.startswith("a_pay_"))
async def admin_pay(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔ Нет доступа", show_alert=True)
        return

    payout_id = int(callback.data.replace("a_pay_", ""))
    cursor.execute(
        "SELECT user_id, amount, xrocket_username, wallet_address "
        "FROM payout_queue WHERE id = ? AND status = 'pending'", (payout_id,)
    )
    row = cursor.fetchone()
    if not row:
        await callback.answer("Заявка не найдена или уже обработана.", show_alert=True)
        return

    uid, amount, xr, wa = row
    try:
        if xr:
            target = xr.lstrip("@")
            target_type = "telegram_username"
        elif wa:
            target = wa
            target_type = "crypto_address"
        else:
            raise Exception("У пользователя нет реквизитов")

        result = await rocket_payout(
            target=target,
            target_type=target_type,
            asset="USDT",
            amount=amount,
            client_payout_id=f"aura_ref_{payout_id}_{uid}"
        )
        mark_payout_done(payout_id, "done")

        await callback.message.edit_text(
            f"✅ <b>Выплата #{payout_id} выполнена!</b>\n\n"
            f"💸 Сумма: <b>{amount:.2f} USDT</b>\n"
            f"🎯 Получатель: <code>{html.escape(target)}</code>\n"
            f"📡 Ответ API: <code>{html.escape(str(result)[:200])}</code>"
        )
        await callback.answer("Выплачено!")
        try:
            await partner_bot.send_message(
                uid,
                f"💸 <b>Выплата выполнена!</b>\n\n"
                f"Сумма: <b>{amount:.2f} USDT</b>\n"
                f"Реквизиты: <code>{html.escape(target)}</code>"
            )
        except Exception:
            pass
    except Exception as e:
        await callback.message.edit_text(
            f"❌ <b>Ошибка выплаты #{payout_id}</b>\n\n"
            f"<code>{html.escape(str(e))}</code>"
        )
        await callback.answer("Ошибка!", show_alert=True)

# --- ОБРАБОТКА ВВОДА В БОТЕ №2 (РЕКВИЗИТЫ) ---
@partner_dp.message(F.text & ~F.text.startswith("/"))
async def partner_text(message: Message):
    uid = message.from_user.id
    state = user_states.get(uid)
    text = message.text.strip()

    if state == "await_xr":
        set_payout_details(uid, xrocket_username=text.lstrip("@"))
        user_states.pop(uid, None)
        await message.answer(
            f"✅ xRocket username сохранён: <code>{html.escape(text.lstrip('@'))}</code>",
            reply_markup=partner_menu_kb(uid)
        )
        return

    if state == "await_wallet":
        set_payout_details(uid, wallet_address=text)
        user_states.pop(uid, None)
        await message.answer(
            f"✅ Кошелёк сохранён: <code>{html.escape(text)}</code>",
            reply_markup=partner_menu_kb(uid)
        )
        return

    await message.answer(
        "Используй меню кабинета 👇",
        reply_markup=partner_menu_kb(uid)
    )

# --- ВЕБ-СЕРВЕР ДЛЯ RENDER ---
async def health(request):
    return web.Response(text="AURA two-bot system is alive")

async def self_ping():
    if not RENDER_URL:
        return
    async with ClientSession() as session:
        while True:
            await asyncio.sleep(600)
            try:
                async with session.get(RENDER_URL, timeout=15) as resp:
                    logging.info(f"Self-ping: {resp.status}")
            except Exception:
                pass

async def main():
    await image_bot.delete_webhook(drop_pending_updates=True)
    await partner_bot.delete_webhook(drop_pending_updates=True)

    app = web.Application()
    app.router.add_get("/", health)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    logging.info(f"Web server started on port {PORT}")

    asyncio.create_task(self_ping())

    # Запускаем оба бота одновременно
    await asyncio.gather(
        image_dp.start_polling(image_bot),
        partner_dp.start_polling(partner_bot)
    )

if __name__ == "__main__":
    asyncio.run(main())
