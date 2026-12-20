import asyncio
import base64
import html
import json
import logging
import os
import sqlite3
from aiohttp import web, ClientSession, ClientTimeout
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import CommandStart, Command
from aiogram.types import (
    Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton,
    BufferedInputFile
)

# --- НАСТРОЙКИ ИЗ ПЕРЕМЕННЫХ ОКРУЖЕНИЯ ---
BOT_TOKEN = os.getenv("BOT_TOKEN")
XROCKET_API_KEY = os.getenv("XROCKET_API_KEY")
CF_ACCOUNT_ID = os.getenv("CF_ACCOUNT_ID")
CF_API_TOKEN = os.getenv("CF_API_TOKEN")
PRICE_USDT = float(os.getenv("PRICE_USDT", "5"))
PORT = int(os.getenv("PORT", "10000"))
RENDER_URL = os.getenv("RENDER_EXTERNAL_URL", "")
SHOW_PROMPT = os.getenv("SHOW_PROMPT", "1") == "1"

# Поддержка нескольких админов: ADMIN_IDS=111,222 или ADMIN_ID + ADMIN_ID_2
ADMIN_IDS = set()
for var in ("ADMIN_IDS", "ADMIN_ID", "ADMIN_ID_2"):
    val = os.getenv(var, "")
    for item in val.replace(" ", ",").split(","):
        if item.strip():
            ADMIN_IDS.add(item.strip())

if not BOT_TOKEN:
    raise ValueError("Не задан BOT_TOKEN")
if not XROCKET_API_KEY:
    raise ValueError("Не задан XROCKET_API_KEY")
if not CF_ACCOUNT_ID or not CF_API_TOKEN:
    raise ValueError("Не заданы CF_ACCOUNT_ID или CF_API_TOKEN")

XROCKET_BASE = "https://pay.api.xrocket.exchange/api/v1"

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
bot = Bot(
    token=BOT_TOKEN,
    default=DefaultBotProperties(parse_mode=ParseMode.HTML)
)
dp = Dispatcher()

def is_admin(user_id: int) -> bool:
    return str(user_id) in ADMIN_IDS

# --- БАЗА ЗАКАЗОВ ---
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
conn.commit()

def save_order(user_id: int, invoice_id: str, prompt: str):
    cursor.execute(
        "REPLACE INTO orders (user_id, invoice_id, prompt, status) VALUES (?, ?, ?, 'pending')",
        (user_id, invoice_id, prompt)
    )
    conn.commit()

def get_order(user_id: int):
    cursor.execute("SELECT invoice_id, prompt, status FROM orders WHERE user_id = ?", (user_id,))
    return cursor.fetchone()

def set_status(user_id: int, status: str):
    cursor.execute("UPDATE orders SET status = ? WHERE user_id = ?", (status, user_id))
    conn.commit()

# --- XROCKET ---
def rocket_headers():
    return {
        "Authorization": f"Bearer {XROCKET_API_KEY}",
        "Content-Type": "application/json"
    }

async def create_xrocket_invoice(amount: float, prompt: str):
    url = f"{XROCKET_BASE}/invoices"
    payload = {
        "priceAmount": str(amount),
        "priceCurrency": "USDT",
        "numPayments": 1,
        "payCurrencies": ["USDT"],
        "description": f"Генерация изображения: {prompt[:60]}",
        "expiresIn": 3600000
    }
    async with ClientSession() as session:
        async with session.post(url, json=payload, headers=rocket_headers()) as resp:
            text = await resp.text()
            logging.info(f"xRocket create invoice {resp.status}: {text[:300]}")
            if resp.status != 201:
                raise Exception(f"HTTP {resp.status}: {text[:300]}")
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

# --- УМНОЕ РАСШИРЕНИЕ ПРОМПТА (70B + FALLBACK 8B) ---
SYSTEM_PROMPT = (
    "You are an elite visual prompt engineer and pop-culture encyclopedia. "
    "The user gives a short name, character, object or idea (often in Russian). "
    "1) Identify exactly who or what it is, including fictional characters from comics, anime, games, movies, history or memes. "
    "2) Write a precise, dense English image-generation prompt describing canon visual traits: face/mask, costume/armor, colors, accessories, pose, background, lighting, camera lens, art style and quality. "
    "If it's a famous character like Doctor Doom, describe his silver metal mask, rivets, green hooded cloak, armor, etc. "
    "Keep it 60–110 words. "
    "Output ONLY the final English prompt. No explanations, no quotes, no markdown, no 'Prompt:' prefix."
)

async def call_cf_llm(model: str, user_prompt: str) -> str:
    url = (
        f"https://api.cloudflare.com/client/v4/accounts/"
        f"{CF_ACCOUNT_ID}/ai/run/{model}"
    )
    headers = {
        "Authorization": f"Bearer {CF_API_TOKEN}",
        "Content-Type": "application/json"
    }
    payload = {
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt}
        ],
        "max_tokens": 350,
        "temperature": 0.4
    }
    async with ClientSession(timeout=ClientTimeout(total=45)) as session:
        async with session.post(url, json=payload, headers=headers) as resp:
            text = await resp.text()
            logging.info(f"LLM {model} HTTP {resp.status}: {text[:200]}")
            if resp.status != 200:
                raise Exception(f"LLM HTTP {resp.status}: {text[:200]}")
            data = json.loads(text)
            if not data.get("success"):
                raise Exception(f"LLM error: {data.get('errors')}")
            result = data.get("result") or {}
            if isinstance(result, dict):
                response = result.get("response", "")
            else:
                response = str(result)
            return response.strip().strip('"').strip("`").strip()

async def enhance_prompt(user_prompt: str) -> str:
    # Сначала пробуем умную 70B
    for model in (
        "@cf/meta/llama-3.3-70b-instruct-fp8-fast",
        "@cf/meta/llama-3.1-8b-instruct"
    ):
        try:
            enhanced = await call_cf_llm(model, user_prompt)
            enhanced = enhanced.replace("Prompt:", "").strip().strip('"')
            if len(enhanced) >= 15:
                logging.info(f"Enhanced via {model}: {enhanced[:250]}")
                return enhanced[:1800]
        except Exception as e:
            logging.warning(f"Enhance failed on {model}: {e}")
    return user_prompt

# --- ГЕНЕРАЦИЯ FLUX ---
async def generate_image_bytes(user_prompt: str):
    eng_prompt = await enhance_prompt(user_prompt)

    url = (
        f"https://api.cloudflare.com/client/v4/accounts/"
        f"{CF_ACCOUNT_ID}/ai/run/@cf/black-forest-labs/flux-1-schnell"
    )
    headers = {
        "Authorization": f"Bearer {CF_API_TOKEN}",
        "Content-Type": "application/json"
    }
    payload = {
        "prompt": eng_prompt[:2048],
        "steps": 8
    }
    timeout = ClientTimeout(total=120)

    async with ClientSession(timeout=timeout) as session:
        async with session.post(url, json=payload, headers=headers) as resp:
            text = await resp.text()
            logging.info(f"Flux HTTP {resp.status}: {text[:200]}")
            if resp.status != 200:
                raise Exception(f"Flux HTTP {resp.status}: {text[:300]}")
            data = json.loads(text)
            if not data.get("success"):
                raise Exception(f"Flux error: {data.get('errors')}")
            b64_image = data["result"]["image"]
            return base64.b64decode(b64_image), eng_prompt

def build_caption(user_prompt: str, eng_prompt: str) -> str:
    cap = f"🎨 <b>Готово!</b>\n\n<i>{html.escape(user_prompt[:150])}</i>"
    if SHOW_PROMPT:
        cap += f"\n\n🧠 <b>Точное описание:</b>\n<code>{html.escape(eng_prompt[:500])}</code>"
    return cap

# --- ХЕНДЛЕРЫ ---
@dp.message(CommandStart())
async def start_handler(message: Message):
    admin_note = "\n\n👑 <b>У тебя админ-доступ: генерация бесплатная.</b>" if is_admin(message.from_user.id) else ""
    await message.answer(
        "👋 <b>Привет! Я создаю изображения по короткому слову или описанию.</b>\n\n"
        "Например, напиши просто <b>«доктор дум»</b> — я сам распознаю персонажа, "
        "распишу его внешность и нарисую.\n\n"
        f"💎 Стоимость для пользователей: <b>{PRICE_USDT} USDT</b> через xRocket."
        f"{admin_note}"
    )

@dp.message(Command("help"))
async def help_handler(message: Message):
    await message.answer(
        "ℹ️ <b>Как пользоваться:</b>\n"
        "1. Напиши персонажа, предмет или сцену (можно одним словом).\n"
        "2. Бот сам доделает точное описание.\n"
        "3. После оплаты нажми «Проверить» — получишь картинку."
    )

@dp.message(F.text)
async def prompt_handler(message: Message):
    if message.text.startswith("/"):
        return

    prompt = message.text.strip()
    if len(prompt) < 2:
        await message.answer("⚠️ Напиши хотя бы 2 символа (например: «доктор дум»).")
        return

    # --- БЕСПЛАТНО ДЛЯ АДМИНОВ ---
    if is_admin(message.from_user.id):
        loading = await message.answer("👑 <b>Админ-режим:</b> распознаю и уточняю описание, потом рисую...")
        try:
            img_bytes, eng_prompt = await generate_image_bytes(prompt)
            photo = BufferedInputFile(img_bytes, filename="image.png")
            await message.answer_photo(
                photo=photo,
                caption=build_caption(prompt, eng_prompt)
            )
            await loading.delete()
        except Exception as e:
            logging.exception("Ошибка генерации (админ)")
            await loading.edit_text(f"⚠️ Ошибка генерации: <code>{html.escape(str(e))}</code>")
        return

    # --- ПЛАТНО ДЛЯ ОСТАЛЬНЫХ ---
    status_msg = await message.answer("⏳ Создаю счёт на оплату...")

    try:
        invoice = await create_xrocket_invoice(PRICE_USDT, prompt)
        invoice_id = str(invoice["id"])
        pay_link = invoice["links"]["telegramBotLink"]
        save_order(message.from_user.id, invoice_id, prompt)
    except Exception as e:
        logging.exception("Ошибка создания инвойса")
        await status_msg.edit_text(f"❌ Не удалось создать счёт: <code>{html.escape(str(e))}</code>")
        return

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"💎 Оплатить {PRICE_USDT} USDT", url=pay_link)],
        [InlineKeyboardButton(text="🔄 Я оплатил, проверить", callback_data="check_payment")]
    ])
    await status_msg.edit_text(
        f"🖼 <b>Запрос:</b> <i>{html.escape(prompt[:150])}</i>\n\n"
        f"💎 <b>К оплате:</b> {PRICE_USDT} USDT\n"
        f"🔢 <b>Счёт:</b> <code>{invoice_id}</code>",
        reply_markup=kb
    )

@dp.callback_query(F.data == "check_payment")
async def check_payment_handler(callback: CallbackQuery):
    user_id = callback.from_user.id
    order = get_order(user_id)
    if not order:
        await callback.answer("Счёт не найден. Отправь запрос заново.", show_alert=True)
        return

    invoice_id, prompt, status = order

    if status != "paid":
        await callback.answer("Проверяю оплату...")
        try:
            paid = await check_xrocket_payment(invoice_id)
        except Exception as e:
            logging.exception("Ошибка проверки оплаты")
            await callback.message.answer(f"❌ Ошибка проверки: <code>{html.escape(str(e))}</code>")
            return

        if not paid:
            await callback.message.answer("⏳ Оплата пока не поступила. Подожди 10–30 секунд и нажми снова.")
            return

        set_status(user_id, "paid")
        await callback.answer("Оплата подтверждена!")
    else:
        await callback.answer("Генерирую...")

    loading = await callback.message.answer("✅ Оплата получена! Уточняю описание и рисую...")

    try:
        img_bytes, eng_prompt = await generate_image_bytes(prompt)
        photo = BufferedInputFile(img_bytes, filename="image.png")
        await callback.message.answer_photo(
            photo=photo,
            caption=build_caption(prompt, eng_prompt)
        )
        await loading.delete()
    except Exception as e:
        logging.exception("Ошибка генерации")
        await loading.edit_text(
            f"⚠️ Оплата прошла, но генерация не удалась: <code>{html.escape(str(e))}</code>\n"
            "Нажми «Я оплатил, проверить» ещё раз."
        )

# --- ВЕБ-СЕРВЕР ДЛЯ RENDER ---
async def health(request):
    return web.Response(text="Bot is alive")

async def self_ping():
    if not RENDER_URL:
        return
    async with ClientSession() as session:
        while True:
            await asyncio.sleep(600)
            try:
                async with session.get(RENDER_URL, timeout=15) as resp:
                    logging.info(f"Self-ping: {resp.status}")
            except Exception as e:
                logging.warning(f"Self-ping error: {e}")

async def main():
    await bot.delete_webhook(drop_pending_updates=True)

    app = web.Application()
    app.router.add_get("/", health)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    logging.info(f"Web server started on port {PORT}")

    asyncio.create_task(self_ping())
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
