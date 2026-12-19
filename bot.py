from flask import Flask
from threading import Thread

app = Flask('')

@app.route('/')
def home():
    return "Bot is alive"

def run_flask():
    app.run(host='0.0.0.0', port=8080)

# Запускаем Flask в отдельном потоке перед стартом бота
Thread(target=run_flask, daemon=True).start()

# Дальше идёт ваш обычный код с dp.start_polling(bot)
import asyncio
from aiogram import Bot, Dispatcher, F
from aiogram.types import Message, InlineKeyboardMarkup, InlineKeyboardButton, CallbackQuery
from aiogram.filters import CommandStart
from aiorocket2 import xRocketClient

# --- НАСТРОЙКИ ---
BOT_TOKEN = "8948189301:AAF8-OS7Sq19kdzHbNFRkF_87xrQWGAhDCY"
XROCKET_API_KEY = "https://pay.api.xrocket.exchange"  # Получить: @xRocket -> Rocket Pay -> Create App -> API token[reference:3]
PRICE_USDT = 5  # Цена в USDT

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
rocket = xRocketClient(api_key=XROCKET_API_KEY)

# Хранилище: user_id -> {prompt, invoice_id}
pending_orders = {}

@dp.message(CommandStart())
async def start(message: Message):
    await message.answer(
        "👋 <b>Привет!</b>\n\n"
        "Отправь мне описание картинки, и я сгенерирую её за <b>5 USDT</b>.\n"
        "Оплата принимается только в <b>USDT</b> через xRocket.",
        parse_mode="HTML"
    )

@dp.message(F.text & ~F.text.startswith('/'))
async def create_invoice(message: Message):
    prompt = message.text
    user_id = message.from_user.id
    
    # Создаём инвойс в xRocket на 5 USDT
    try:
        invoice = await rocket.create_invoice(
            amount=PRICE_USDT,
            min_payment=0,
            num_payments=1,
            currency="USDT",
            description=f"Генерация изображения: {prompt[:50]}...",
            hidden_message="✅ Оплата получена! Генерирую картинку...",
            comments_enabled=True
        )
    except Exception as e:
        await message.answer(f"❌ Ошибка создания счёта: {e}")
        return
    
    pending_orders[user_id] = {"prompt": prompt, "invoice_id": invoice.id}
    
    # Отправляем красивую кнопку для оплаты
    pay_kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="💎 Оплатить 5 USDT", url=invoice.link, style="success")],
        [InlineKeyboardButton(text="🔄 Я оплатил, проверить", callback_data="check_payment", style="primary")]
    ])
    
    await message.answer(
        f"🖼 <b>Ваш запрос:</b> {prompt}\n\n"
        f"💰 <b>К оплате:</b> {PRICE_USDT} USDT\n"
        f"👇 Нажмите кнопку ниже, чтобы перейти к оплате.",
        reply_markup=pay_kb,
        parse_mode="HTML"
    )

@dp.callback_query(F.data == "check_payment")
async def check_payment(callback: CallbackQuery):
    user_id = callback.from_user.id
    order = pending_orders.get(user_id)
    if not order:
        await callback.answer("❌ Заказ не найден.", show_alert=True)
        return
    
    # Проверяем статус инвойса в xRocket
    try:
        payments = await rocket.get_invoice_payments(invoice_id=order["invoice_id"])
    except Exception as e:
        await callback.answer(f"Ошибка проверки: {e}", show_alert=True)
        return
    
    paid = any(p.get("status") == "paid" for p in payments.get("items", [])) # Упрощённая проверка
    
    if not paid:
        await callback.answer("⏳ Оплата ещё не поступила. Попробуйте через минуту.", show_alert=True)
        return
    
    # Оплата найдена — запускаем генерацию
    await callback.message.edit_text("✅ Оплата получена! Генерирую изображение...")
    prompt = order["prompt"]
    del pending_orders[user_id]  # Удаляем заказ
    
    # Генерация через Pollinations (как в прошлом коде)
    import urllib.parse
    encoded = urllib.parse.quote(prompt)
    image_url = f"https://image.pollinations.ai/prompt/{encoded}?width=1024&height=1024&nologo=true&model=flux"
    await callback.message.answer_photo(photo=image_url)
    await callback.answer()

async def main():
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())