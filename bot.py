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

# Поддержка нескольких админов:
# Можно задать ADMIN_IDS=111111111,222222222
# или отдельно ADMIN_ID и ADMIN_ID_2
ADMIN_IDS = set()
for var in ("7676316580,5252657899", "ADMIN_ID", "5252657899"):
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

# --- БАЗА ЗАКАЗОВ (SQLite) ---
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

# --- XROCKET PAY API ---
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
        "expiresIn": 3600000  # 1 час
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
                text = await resp.text()
                logging.warning(f"xRocket check {resp.status}: {text[:200]}")
                return False
            data = await resp.json()
            for item in data.get("items", []):
                if item.get("status") in ("paid", "completed"):
                    return True
            return False

# --- УЛУЧШЕНИЕ ПРОМПТА ЧЕРЕЗ LLAMA (перевод на английский) ---
async def enhance_prompt_english(user_prompt: str) -> str:
    url = (
        f"https://api.cloudflare.com/client/v4/accounts/"
        f"{CF_ACCOUNT_ID}/ai/run/@cf/meta/llama-3.1-8b-instruct"
    )
    headers = {
        "Authorization": f"Bearer {CF_API_TOKEN}",
        "Content-Type": "application/json"
    }
    payload = {
        "messages": [
            {
                "role": "system",
                "content": (
                    "You are an expert image prompt engineer. "
                    "Translate the user's request into English and expand it into a detailed, "
                    "vivid image generation prompt. Add style, lighting, composition, "
                    "camera or art medium, and quality keywords. "
                    "Reply with ONLY the final prompt in English, without explanations or quotes."
                )
            },
            {"role": "user", "content": user_prompt}
        ]
    }
    try:
        async with ClientSession(timeout=ClientTimeout(total=30)) as session:
            async with session.post(url, json=payload, headers=headers) as resp:
                text = await resp.text()
                if resp.status != 200:
                    logging.warning(f"LLM enhance failed {resp.status}: {text[:200]}")
                    return user_prompt
                data = json.loads(text)
                enhanced = ((data.get("result") or {}).get("response") or "").strip()
                enhanced = enhanced.strip('"').strip("`").strip()
                if len(enhanced) < 10:
                    return user_prompt
                logging.info(f"Enhanced prompt: {enhanced[:200]}")
                return enhanced
    except Exception as e:
        logging.warning(f"LLM enhance exception: {e}")
        return user_prompt

# --- ГЕНЕРАЦИЯ ЧЕРЕЗ CLOUDFLARE FLUX ---
async def generate_image_bytes(prompt: str) -> bytes:
    eng_prompt = await enhance_prompt_english(prompt)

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
            logging.info(f"Cloudflare Flux HTTP {resp.status}: {text[:200]}")
            if resp.status != 200:
                raise Exception(f"Cloudflare HTTP {resp.status}: {text[:300]}")
            data = json.loads(text)
            if not data.get("success"):
                raise Exception(f"Cloudflare error: {data.get('errors')}")
            b64_image = data["result"]["image"]
            return base64.b64decode(b64_image)

# --- ХЕНДЛЕРЫ TELEGRAM ---
@dp.message(CommandStart())
async def start_handler(message: Message):
    admin_note = ""
    if is_admin(message.from_user.id):
        admin_note = "\n\n👑 <b>У тебя админ-доступ: генерация бесплатная.</b>"

    await message.answer(
        "👋 <b>Привет! Я создаю изображения по текстовому описанию.</b>\n\n"
        f"💎 Стоимость для пользователей: <b>{PRICE_USDT} USDT</b> через xRocket.\n"
        "🖼 Напиши, что хочешь увидеть на картинке."
        f"{admin_note}"
    )

@dp.message(Command("help"))
async def help_handler(message: Message):
    await message.answer(
        "ℹ️ <b>Как пользоваться:</b>\n"
        "1. Отправь описание картинки.\n"
        "2. Нажми «Оплатить» и переведи USDT.\n"
        "3. Нажми «Проверить оплату» — бот пришлёт изображение."
    )

@dp.message(F.text)
async def prompt_handler(message: Message):
    if message.text.startswith("/"):
        return

    prompt = message.text.strip()
    if len(prompt) < 3:
        await message.answer("⚠️ Слишком короткий запрос. Опиши картинку подробнее.")
        return

    # --- БЕСПЛАТНО ДЛЯ АДМИНОВ (2 и более аккаунтов) ---
    if is_admin(message.from_user.id):
        loading = await message.answer("👑 <b>Админ-режим:</b> улучшаю запрос и рисую, подожди 10–40 секунд...")
        try:
            img_bytes = await generate_image_bytes(prompt)
            photo = BufferedInputFile(img_bytes, filename="image.png")
            await message.answer_photo(
                photo=photo,
                caption=f"🎨 <b>Готово!</b>\n\n<i>{html.escape(prompt[:200])}</i>"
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
        f"🔢 <b>Счёт:</b> <code>{invoice_id}</code>\n\n"
        "После оплаты нажми <b>«Я оплатил, проверить»</b>.",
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

    loading = await callback.message.answer("✅ Оплата получена! Улучшаю запрос и рисую картинку...")

    try:
        img_bytes = await generate_image_bytes(prompt)
        photo = BufferedInputFile(img_bytes, filename="image.png")
        await callback.message.answer_photo(
            photo=photo,
            caption=f"🎨 <b>Готово!</b>\n\n<i>{html.escape(prompt[:200])}</i>"
        )
        await loading.delete()
    except Exception as e:
        logging.exception("Ошибка генерации")
        await loading.edit_text(
            f"⚠️ Оплата прошла, но генерация не удалась: <code>{html.escape(str(e))}</code>\n"
            "Нажми «Я оплатил, проверить» ещё раз — повторная оплата не потребуется."
        )

# --- ВЕБ-СЕРВЕР ДЛЯ RENDER (чтобы не засыпал) ---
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
