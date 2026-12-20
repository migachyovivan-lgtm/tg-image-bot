import base64
import json
import os
from aiohttp import ClientSession, ClientTimeout

CF_ACCOUNT_ID = os.getenv("CF_ACCOUNT_ID")
CF_API_TOKEN = os.getenv("CF_API_TOKEN")

async def generate_image_bytes(prompt: str) -> bytes:
    if not CF_ACCOUNT_ID or not CF_API_TOKEN:
        raise ValueError("Не заданы CF_ACCOUNT_ID или CF_API_TOKEN")

    url = (
        f"https://api.cloudflare.com/client/v4/accounts/"
        f"{CF_ACCOUNT_ID}/ai/run/@cf/black-forest-labs/flux-1-schnell"
    )
    headers = {
        "Authorization": f"Bearer {CF_API_TOKEN}",
        "Content-Type": "application/json"
    }
    payload = {
        "prompt": prompt[:2048],
        "steps": 4  # максимум 8, 4 — оптимальный баланс скорости и качества
    }
    timeout = ClientTimeout(total=90)

    async with ClientSession(timeout=timeout) as session:
        async with session.post(url, json=payload, headers=headers) as resp:
            text = await resp.text()
            logging.info(f"Cloudflare HTTP {resp.status}: {text[:200]}")
            if resp.status != 200:
                raise Exception(f"Cloudflare HTTP {resp.status}: {text[:300]}")
            data = json.loads(text)
            if not data.get("success"):
                raise Exception(f"Cloudflare error: {data.get('errors')}")
            b64_image = data["result"]["image"]
            return base64.b64decode(b64_image)
