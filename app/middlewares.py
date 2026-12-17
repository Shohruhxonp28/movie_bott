from aiogram import Bot
from aiogram.client.session.middlewares.base import BaseRequestMiddleware, NextRequestMiddlewareType
from aiogram.methods import TelegramMethod
from aiogram.methods.base import TelegramType

from app.database import is_admin_user


class AdminUnprotectMiddleware(BaseRequestMiddleware):
    """
    Bot umumiy holatda protect_content=True bilan ishlaydi (foydalanuvchilar kinoni
    forward qila olmaydi / saqlay olmaydi). Adminlarga yuborilayotgan xabarlarda esa
    bu cheklov olib tashlanadi.
    """

    async def __call__(
        self,
        make_request: NextRequestMiddlewareType[TelegramType],
        bot: Bot,
        method: TelegramMethod[TelegramType],
    ):
        chat_id = getattr(method, "chat_id", None)
        if isinstance(chat_id, int) and "protect_content" in type(method).model_fields and is_admin_user(chat_id):
            method.protect_content = False
        return await make_request(bot, method)
