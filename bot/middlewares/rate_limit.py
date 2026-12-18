import time
from typing import Callable, Dict, Any, Awaitable
from aiogram import BaseMiddleware
from aiogram.types import Message, TelegramObject
from bot.config import settings

class RateLimitMiddleware(BaseMiddleware):
    def __init__(self, private_limit_seconds: float = 1.5, group_limit_seconds: float = 5.0):
        super().__init__()
        self.private_limit = private_limit_seconds
        self.group_limit = group_limit_seconds
        self.last_user_time: Dict[int, float] = {}

    async def __call__(
        self,
        handler: Callable[[TelegramObject, Dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: Dict[str, Any]
    ) -> Any:
        if not isinstance(event, Message):
            return await handler(event, data)

        user = event.from_user
        if not user or user.is_bot:
            return await handler(event, data)

        if settings.is_admin(user.id):
            return await handler(event, data)

        now = time.time()
        is_private = (event.chat.type == "private")
        limit = self.private_limit if is_private else self.group_limit

        last_time = self.last_user_time.get(user.id, 0)
        if now - last_time < limit:
            if is_private:
                await event.answer("⚠️ لطفاً کمی آهسته‌تر پیام ارسال کنید.")
            return

        self.last_user_time[user.id] = now
        return await handler(event, data)
