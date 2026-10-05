"""Telegram bot. For now: send "hello" to my chat. Digest + buttons come in Milestone 3.

Smoke test:  uv run python -m butler.bot
"""

import asyncio
import os

from dotenv import load_dotenv
from telegram import Bot


async def send_hello():
    load_dotenv()
    # python-telegram-bot is async; `async with` opens and cleanly closes the connection.
    async with Bot(os.environ["TELEGRAM_BOT_TOKEN"]) as bot:
        await bot.send_message(chat_id=os.environ["TELEGRAM_CHAT_ID"], text="hello 👋 from Inbox Butler")


if __name__ == "__main__":
    asyncio.run(send_hello())
    print("Sent 'hello' to your Telegram chat.")
