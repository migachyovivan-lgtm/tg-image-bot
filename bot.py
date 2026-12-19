import asyncio
import html
import logging
import os
import sqlite3
import urllib.parse
from aiohttp import web, ClientSession, ClientTimeout
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import CommandStart, Command
from aiogram.types import (
    Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton,
    BufferedInputFile
)

# --- НАСТРОЙКИ ИЗ ПЕРЕМЕННЫХ ОКРУЖЕНИЯ RENDER ---
BOT_TOKEN = os.getenv("BOT_TOKEN")
XROCKET_API_KEY = os.getenv("XROCKET_API_KEY")
PRICE_USDT = float(os.getenv("PRICE_USDT", "5"))
PORT = int(os.getenv("PORT", "10000"))
RENDER_URL = os.getenv("RENDER_EXTERNAL_URL", "")

if not BOT_TOKEN or not XROCKET_API_KEY:
    raise ValueError("Не заданы BOT_TOKEN или XROCKET_API_KEY!")

XROCKET_BASE = "https://pay.api.xrocket.exchange/api/v1"

logging.basicConfig(level=logging.INFO)
bot = Bot(
    token=BOT_TOKEN,
    default=DefaultBotProperties(parse_mode=ParseMode.HTML)
)
dp = Dispatcher()

# --- БАЗА ДАННЫХ (SQLite) ---
conn = sqlite3.connect("orders.db", check_same_thread=False)
cursor = conn.cursor()
cursor.execute("""
CREATE TABLE IF NOT EXISTS orders (
    user_id INTEGER PRIMARY KEY,
    invoice_id INTEGER,
    prompt TEXT,
    status TEXT DEFAULT 'pending'
)
""")
conn.commit()

def save_order(user_id: int, invoice_id: int, prompt: str):
    cursor.execute(
        "REPLACE INTO orders (user_id, invoice_id, prompt, status) VALUES (?, ?, ?, 'pending')",
        (user_id, invoice_id, prompt)
    )
    conn.commit()

def get_order(user_id: int):
    cursor.execute("SELECT invoice_id, prompt, status FROM orders WHERE user_id = ?", (user_id,))
    return cursor.fetchone()

def mark_paid(user_id: int):
    cursor.execute("UPDATE orders SET status = 'paid' WHERE user_id = ?", (user_id,))
    conn.commit()

# --- API XROCKET ---
def rocket_headers():
    return {
        "Authorization": f"Bearer {XROCKET_API_KEY}",
        "Rocket-Pay-Key": XROCKET_API_KEY,
        "Content-Type": "application/json"
    }

async def create_xrocket_invoice(amount: float, prompt: str):
    url = f"{XROCKET_BASE}/invoices"
    payload = {
        "amount": amount,
        "currency": "USDT",
        "description": f"Генерация картинки: {prompt[:60]}",
        "hidden_message": "Оплата получена! Возвращайтесь в бот.",
        "num_payments": 1,
        "expired_in": 3600
    }
    async with ClientSession() as session:
        async with session.post(url, json=payload, headers=rocket_headers()) as resp:
            text = await resp.text()
            logging.info(f"xRocket create invoice {resp.status}: {text}")
            if resp.status not in (200, 201):
                raise Exception(f"HTTP {resp.status}: {text[:200]}")
            data = await resp.json()
            return data.get("data") or data

async def check_xrocket_payment(invoice_id: int):
    url = f"{XROCKET_BASE}/invoices/{invoice_id}/payments"
    async with ClientSession() as session:
        async with session.get(url, headers=rocket_headers()) as resp:
            if resp.status != 200:
                return False
            data = await resp.json()
            payments = data.get("data") or []
            if isinstance(payments, dict):
                payments = payments.get("items", [])
            for p in payments:
                if p.get("status") == "paid":
                    return True
            return False

# --- ГЕНЕРАЦИЯ КАРТИНКИ ---
async def generate_image_bytes(prompt: str) -> bytes:
    encoded = urllib.parse.quote(prompt)
    image_url = (
        f"https://image.pollinations.ai/prompt/{encoded}"
        f"?width=1024&height=1024&nologo=true&model=flux"
    )
    timeout = ClientTimeout(total=90)
    async with ClientSession(timeout=timeout) as session:
        async with session.get(image_url) as resp:
            if resp.status != 200:
                raise Exception(f"Pollinations HTTP {resp.status}")
            return await resp.read()

# --- ХЕНДЛЕРЫ TELEGRAM ---
@dp.message(CommandStart())
async def start_handler(message: Message):
    text = (
        "👋 <b>Привет! Я бот для генерации изображений.</b>\n\n"
        "🖼 Просто отправь мне текстовое описание картинки.\n"
        f"💎 Стоимость: <b>{PRICE_USDT} USDT</b> через xRocket.\n\n"
        "👇 Напиши, что хочешь нарисовать:"
    )
    await message.answer(text)

@dp.message(Command("help"))
async def help_handler(message: Message):
    await message.answer(
        "ℹ️ <b>Как пользоваться:</b>\n"
        "1. Напиши запрос.\n"
        "2. Нажми «Оплатить» и переведи USDT.\n"
        "3. Нажми «Проверить оплату» — бот пришлёт картинку."
    )

@dp.message(F.text & ~F.text.startswith("/"))
async def prompt_handler(message: Message):
    prompt = message.text.strip()
    if len(prompt) < 3:
        await message.answer("⚠️ Слишком короткий запрос. Опиши картинку подробнее.")
        return

    status_msg = await message.answer("⏳ Создаю счёт на оплату...")

    try:
        invoice = await create_xrocket_invoice(PRICE_USDT, prompt)
        invoice_id = invoice["id"]
        pay_link = invoice.get("link") or invoice.get("url") or invoice.get("pay_url")
        if not pay_link:
            raise Exception(f"В ответе нет ссылки на оплату: {invoice}")
        save_order(message.from_user.id, invoice_id, prompt)
    except Exception as e:
        logging.exception("Ошибка создания инвойса")
        await status_msg.edit_text(f"❌ Не удалось создать счёт: <code>{html.escape(str(e))}</code>")
        return

    safe_prompt = html.escape(prompt[:150])
    text = (
        f"🖼 <b>Ваш запрос:</b> <i>{safe_prompt}</i>\n\n"
        f"💎 <b>К оплате:</b> {PRICE_USDT} USDT\n"
        f"🔢 <b>Счёт №:</b> <code>{invoice_id}</code>\n\n"
        "Нажмите <b>«Оплатить»</b>, переведите USDT, затем <b>«Проверить оплату»</b>."
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"💎 Оплатить {PRICE_USDT} USDT", url=pay_link)],
        [InlineKeyboardButton(text="🔄 Я оплатил, проверить", callback_data="check_payment")]
    ])
    await status_msg.edit_text(text, reply_markup=kb)

@dp.callback_query(F.data == "check_payment")
async def check_payment_handler(callback: CallbackQuery):
    user_id = callback.from_user.id
    order = get_order(user_id)
    if not order:
        await callback.answer("Счёт не найден. Отправьте запрос заново.", show_alert=True)
        return

    invoice_id, prompt, status = order
    if status == "paid":
        await callback.answer("Этот счёт уже оплачен.", show_alert=True)
        return

    await callback.answer("Проверяю оплату...")

    try:
        paid = await check_xrocket_payment(invoice_id)
    except Exception as e:
        logging.exception("Ошибка проверки")
        await callback.message.answer(f"❌ Ошибка проверки: <code>{html.escape(str(e))}</code>")
        return

    if not paid:
        await callback.message.answer("⏳ Оплата пока не поступила. Подождите 10–30 секунд и нажмите снова.")
        return

    mark_paid(user_id)
    loading = await callback.message.answer("✅ Оплата получена! Рисую картинку, подождите 10–40 секунд...")

    try:
        img_bytes = await generate_image_bytes(prompt)
        photo = BufferedInputFile(img_bytes, filename="image.jpg")
        await callback.message.answer_photo(
            photo=photo,
            caption=f"🎨 <b>Готово!</b>\n\n<i>{html.escape(prompt[:200])}</i>"
        )
        await loading.delete()
    except Exception as e:
        logging.exception("Ошибка генерации")
        await loading.edit_text(
            f"⚠️ Оплата прошла, но генерация не удалась: <code>{html.escape(str(e))}</code>\n"
            "Попробуйте другой запрос."
        )

# --- ВЕБ-СЕРВЕР ДЛЯ RENDER (Keep-Alive) ---
async def health(request):
    return web.Response(text="Bot is alive")

async def self_ping():
    if not RENDER_URL:
        return
    async with ClientSession() as session:
        while True:
            await asyncio.sleep(600)
            try:
                async with session.get(RENDER_URL) as resp:
                    logging.info(f"Self-ping: {resp.status}")
            except Exception:
                pass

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
