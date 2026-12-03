"""User keyboards for the bot."""

from aiogram.types import (
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    ReplyKeyboardRemove,
    WebAppInfo,
)

from core.config import settings


def get_request_access_keyboard() -> InlineKeyboardMarkup:
    """Keyboard for requesting access."""
    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📝 Запросить доступ", callback_data="request_access")]
        ]
    )
    return keyboard


def get_main_menu_keyboard(
    show_trial: bool = True,
    web_app_url: str = "",
    sub_link: str = "",
) -> InlineKeyboardMarkup:
    """Main menu keyboard for users: only the web panel button."""
    if web_app_url:
        rows = [[
            InlineKeyboardButton(
                text="🖥 Открыть панель",
                web_app=WebAppInfo(url=web_app_url),
            )
        ]]
    else:
        base = settings.WEB_PUBLIC_URL.rstrip("/")
        rows = [[
            InlineKeyboardButton(
                text="🖥 Открыть панель",
                url=f"{base}/user",
            )
        ]]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def get_plans_keyboard(plans: list) -> InlineKeyboardMarkup:
    """Keyboard with available subscription plans."""
    rows = []
    for plan in plans:
        rows.append([
            InlineKeyboardButton(
                text=f"{plan.title} — {plan.price_text}",
                callback_data=f"buy_plan:{plan.code}",
            )
        ])
    rows.append([InlineKeyboardButton(text="◀️ Назад", callback_data="user_menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def get_pay_recipient_keyboard(recipients: list, plan_code: str) -> InlineKeyboardMarkup:
    rows = []
    for user in recipients:
        days = user.get("days_left")
        days_text = "∞" if days is None else str(days)
        if user.get("self"):
            label = f"👤 За себя — {days_text} дн."
        else:
            label = f"{user['name']} — {days_text} дн."
        rows.append([
            InlineKeyboardButton(
                text=label[:64],
                callback_data=f"pay_for:{plan_code}:{user['id']}",
            )
        ])
    rows.append([InlineKeyboardButton(text="◀️ Назад", callback_data="user_plans")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def get_payment_keyboard(payment_id: int) -> InlineKeyboardMarkup:
    """Keyboard shown after a payment request is created."""
    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ Я оплатил(а)",
                    callback_data=f"payment_paid:{payment_id}",
                )
            ],
            [InlineKeyboardButton(text="◀️ В меню", callback_data="user_menu")],
        ]
    )
    return keyboard


def get_back_to_menu_keyboard() -> InlineKeyboardMarkup:
    """Simple back-to-menu keyboard."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="◀️ Назад", callback_data="user_menu")]
        ]
    )


def get_cancel_keyboard() -> InlineKeyboardMarkup:
    """Cancel keyboard for FSM states."""
    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="❌ Отмена", callback_data="cancel_request")]
        ]
    )
    return keyboard


def remove_keyboard() -> ReplyKeyboardRemove:
    """Remove reply keyboard."""
    return ReplyKeyboardRemove()
