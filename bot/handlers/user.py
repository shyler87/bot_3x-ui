"""User handlers for the bot."""

import uuid
from datetime import datetime
from aiogram import Router, F
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton, WebAppInfo
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import update, select

from bot.keyboards.user_kb import (
    get_request_access_keyboard,
    get_main_menu_keyboard,
    get_cancel_keyboard,
    get_plans_keyboard,
    get_payment_keyboard,
    get_back_to_menu_keyboard,
    get_pay_recipient_keyboard,
)
from database.models import AppLinkSession
from database.repositories import (
    UserRepository,
    AccessRequestRepository,
    ActiveInboundRepository,
    PaymentRepository,
    PaymentGroupRepository,
    TrialUsageRepository,
)
from services.xui_client import XUIClient, sanitize_email
from services.subscription_service import SubscriptionService, get_plan
from utils.formatters import format_traffic_gb, format_date, format_status, format_expiry
from core.config import settings
from core.logger import log
from bot.keyboards.admin_kb import get_approval_keyboard, get_payment_approval_keyboard


class AccessRequestStates(StatesGroup):
    """FSM states for access request."""
    waiting_for_name = State()


class PaymentStates(StatesGroup):
    waiting_for_recipient = State()


router = Router()


def _web_app_url(tg_id: int) -> str:
    """Build a personal Mini App (web panel) URL for the user."""
    try:
        from web.app import generate_user_token
        token = generate_user_token(tg_id)
    except Exception as e:  # pragma: no cover - defensive
        log.error(f"Failed to build web app URL: {e}")
        return ""
    base = settings.WEB_PUBLIC_URL.rstrip("/")
    return f"{base}/user/dashboard?token={token}"


def _panel_keyboard(tg_id: int) -> InlineKeyboardMarkup:
    """Notification keyboard with a single personal-panel button."""
    panel_url = _web_app_url(tg_id)
    if panel_url:
        button = InlineKeyboardButton(
            text="🖥 Открыть панель", web_app=WebAppInfo(url=panel_url)
        )
    else:
        button = InlineKeyboardButton(
            text="🖥 Открыть панель",
            url=f"{settings.WEB_PUBLIC_URL.rstrip('/')}/user",
        )
    return InlineKeyboardMarkup(inline_keyboard=[[button]])


def _admin_web_app_url() -> str:
    """Build the Mini App URL for the admin web panel.

    Includes a short-lived one-time token so the panel opens inside Telegram
    without asking for the password again (falls back to the login form).
    """
    base = settings.WEB_PUBLIC_URL.rstrip("/")
    try:
        from web.app import generate_admin_token
        token = generate_admin_token(settings.ADMIN_TG_ID)
    except Exception as e:  # pragma: no cover - defensive
        log.error(f"Failed to build admin web app URL: {e}")
        return f"{base}/admin"
    return f"{base}/admin?token={token}"


# Simple in-memory cache to avoid hitting the panel API on every menu render
_sub_link_cache: dict = {}


async def _get_sub_link(user) -> str:
    """Return the subscription URL — only when the subscription is active.

    The button is hidden until the user activates a trial, buys or renews
    the subscription.
    """
    now = datetime.utcnow()
    expires_at = user.subscription_expires_at
    if not expires_at or expires_at <= now:
        _sub_link_cache.pop(user.tg_id, None)
        return ""

    cached = _sub_link_cache.get(user.tg_id)
    if cached and now.timestamp() - cached[0] < 30:
        return cached[1]

    try:
        async with XUIClient() as xui:
            link = await xui.get_subscription_link(user.email, user.tg_id)
    except Exception as e:
        log.error(f"Failed to get subscription link for {user.email}: {e}")
        return ""

    if link:
        _sub_link_cache[user.tg_id] = (now.timestamp(), link)
    return link or ""


@router.message(Command("start"))
async def cmd_start(message: Message, session: AsyncSession):
    """Handle /start command."""
    payload = (message.text or "").partition(" ")[2]

    # ---------------------------------------------------- Android app hand-off
    if payload.startswith("app_"):
        token = payload.removeprefix("app_")
        result = await session.execute(
            select(AppLinkSession).where(AppLinkSession.token == token)
        )
        handoff = result.scalar_one_or_none()
        if (
            not handoff
            or handoff.expires_at <= datetime.utcnow()
            or handoff.status != "pending"
        ):
            await message.answer(
                "⌛ Срок действия запроса из приложения истёк.\n"
                "Вернитесь в приложение и повторите проверку.",
                reply_markup=_panel_keyboard(message.from_user.id),
            )
            return

        user = await UserRepository(session).get_by_tg_id(message.from_user.id)
        link = await _get_sub_link(user) if user and user.is_approved else ""
        if not link and user and user.is_approved:
            # Imported/unlimited clients may have no expiry in the bot DB;
            # the 3x-ui panel stays the source of truth for access.
            try:
                async with XUIClient() as xui:
                    link = (
                        await xui.get_subscription_link(user.email, user.tg_id)
                    ) or ""
            except Exception as e:
                log.error(
                    f"App-link: failed to get subscription for "
                    f"{user.email}: {e}"
                )
        if not link:
            handoff.status = "missing"
            await session.commit()
            _kb = get_request_access_keyboard()
            _kb.inline_keyboard.append(_panel_keyboard(message.from_user.id).inline_keyboard[0])
            await message.answer(
                "📭 Подписка не найдена или ещё не активирована.\n"
                "Зарегистрируйтесь в боте или дождитесь активации доступа.",
                reply_markup=_kb,
            )
            return

        handoff.status = "ready"
        handoff.subscription_url = link
        handoff.user_id = user.id
        await session.commit()

        await message.answer(
            "✅ Подписка найдена и устройство подтверждено.\n\n"
            "Вернитесь в приложение VPN — оно автоматически завершит вход "
            "и загрузит серверы.",
            reply_markup=_panel_keyboard(message.from_user.id),
        )
        return

    # Check if user is admin
    if message.from_user.id == settings.ADMIN_TG_ID:
        user_repo = UserRepository(session)
        users = await user_repo.get_all()
        
        total_users = len(users)
        active_users = len([u for u in users if u.is_active])
        approved_users = len([u for u in users if u.is_approved])
        
        # Import here to avoid circular import
        from bot.keyboards.admin_kb import get_admin_menu_keyboard
        
        stats_text = (
            "👨‍💼 <b>Панель администратора</b>\n\n"
            f"👥 Всего пользователей: {total_users}\n"
            f"✅ Одобрено: {approved_users}\n"
            f"🟢 Активных: {active_users}\n\n"
            "Выберите действие:"
        )
        
        await message.answer(
            stats_text,
            reply_markup=get_admin_menu_keyboard(web_app_url=_admin_web_app_url()),
            parse_mode="HTML"
        )
        return
    
    # Regular user flow
    from bot.keyboards.user_kb import remove_keyboard
    user_repo = UserRepository(session)
    user = await user_repo.get_by_tg_id(message.from_user.id)
    
    if user and user.is_approved:
        # User is approved, show main menu
        await message.answer(
            f"👋 Привет, {user.full_name}!\n\n"
            "Выберите действие:",
            reply_markup=get_main_menu_keyboard(
                show_trial=not user.trial_used,
                web_app_url=_web_app_url(message.from_user.id),
                sub_link=await _get_sub_link(user),
            ),
            parse_mode="HTML"
        )
    elif user and not user.is_approved:
        # User exists but not approved yet
        await message.answer(
            "⏳ Ваша заявка на рассмотрении.\n"
            "Ожидайте одобрения администратора.",
            reply_markup=get_request_access_keyboard()
        )
    else:
        # New user
        await message.answer(
            "👋 Добро пожаловать в VPN бот!\n\n"
            "Для получения доступа к VPN нажмите кнопку ниже:",
            reply_markup=get_request_access_keyboard()
        )


@router.callback_query(F.data == "request_access")
async def request_access(callback: CallbackQuery, state: FSMContext, session: AsyncSession):
    """Handle access request button."""
    user_repo = UserRepository(session)
    user = await user_repo.get_by_tg_id(callback.from_user.id)
    
    if user:
        if user.is_approved:
            await callback.message.edit_text(
                "✅ У вас уже есть доступ!",
                reply_markup=get_main_menu_keyboard(
                    show_trial=not user.trial_used,
                    web_app_url=_web_app_url(callback.from_user.id),
                    sub_link=await _get_sub_link(user),
                )
            )
        else:
            await callback.answer(
                "⏳ Ваша заявка уже отправлена.\n"
                "Ожидайте одобрения администратора.",
                show_alert=True
            )
        return
    
    # Start FSM for name input
    await state.set_state(AccessRequestStates.waiting_for_name)
    await callback.message.edit_text(
        "📝 Пожалуйста, введите ваше имя:",
        reply_markup=get_cancel_keyboard()
    )
    await callback.answer()


@router.callback_query(F.data == "cancel_request")
async def cancel_request_callback(callback: CallbackQuery, state: FSMContext):
    """Cancel access request."""
    await state.clear()
    await callback.message.edit_text(
        "❌ Запрос отменен.",
        reply_markup=get_request_access_keyboard()
    )
    await callback.answer()


@router.message(StateFilter(AccessRequestStates.waiting_for_name))
async def process_name(message: Message, state: FSMContext, session: AsyncSession):
    """Process user name and create access request."""
    full_name = message.text.strip()
    
    if len(full_name) < 2:
        await message.answer("❌ Имя слишком короткое. Попробуйте еще раз:")
        return
    
    # Create or update user in database
    user_repo = UserRepository(session)
    request_repo = AccessRequestRepository(session)
    
    # Format email as "Name_Username" or "Name_TelegramID" and keep it panel-safe
    # (3x-ui rejects spaces, Cyrillic and other non-ASCII characters).
    username_part = message.from_user.username if message.from_user.username else str(message.from_user.id)
    email = sanitize_email(
        f"{full_name}_{username_part}",
        fallback=f"user{message.from_user.id}"
    )
    
    try:
        # Check if user already exists
        existing_user = await user_repo.get_by_tg_id(message.from_user.id)
        
        if existing_user:
            # Update existing user's data
            log.info(f"Updating existing user {existing_user.id}: old_email={existing_user.email}, new_email={email}")
            
            from database.models import User
            
            await session.execute(
                update(User)
                .where(User.id == existing_user.id)
                .values(
                    full_name=full_name,
                    email=email,
                    username=message.from_user.username,
                    updated_at=datetime.utcnow()
                )
            )
            await session.commit()
            
            user = await user_repo.get_by_id(existing_user.id)
        else:
            # Create new user
            user_uuid = str(uuid.uuid4())
            user = await user_repo.create(
                tg_id=message.from_user.id,
                username=message.from_user.username,
                full_name=full_name,
                uuid=user_uuid,
                email=email
            )
        
        # Create access request
        access_request = await request_repo.create(user.id)
        
        # Notify admin
        admin_message = (
            "🔔 <b>Новая заявка на доступ</b>\n\n"
            f"👤 Имя: {full_name}\n"
            f"🆔 Telegram ID: {message.from_user.id}\n"
            f"📱 Username: @{message.from_user.username or 'нет'}\n"
        )
        
        await message.bot.send_message(
            settings.ADMIN_TG_ID,
            admin_message,
            reply_markup=get_approval_keyboard(
                user.id, access_request.id, _admin_web_app_url()
            ),
            parse_mode="HTML"
        )
        
        await state.clear()
        await message.answer(
            "✅ Заявка отправлена!\n"
            "Ожидайте одобрения администратора.",
            reply_markup=_panel_keyboard(message.from_user.id),
        )
        
        log.info(f"Access request created: user_id={user.id}, tg_id={message.from_user.id}")
    
    except Exception as e:
        log.error(f"Error creating access request: {e}")
        _kb = get_request_access_keyboard()
        _kb.inline_keyboard.append(_panel_keyboard(message.from_user.id).inline_keyboard[0])
        await message.answer(
            "❌ Произошла ошибка. Попробуйте позже.",
            reply_markup=_kb
        )
        await state.clear()


@router.callback_query(F.data == "user_profile")
async def show_profile(callback: CallbackQuery, session: AsyncSession):
    """Show user profile with traffic statistics."""
    user_repo = UserRepository(session)
    user = await user_repo.get_by_tg_id(callback.from_user.id)
    
    if not user or not user.is_approved:
        await callback.message.edit_text(
            "❌ У вас нет доступа. Запросите доступ сначала.",
            reply_markup=get_request_access_keyboard()
        )
        await callback.answer()
        return
    
    # Get traffic statistics from 3x-ui
    try:
        async with XUIClient() as xui:
            traffic = await xui.get_client_traffic(user.email)
            traffic_used = format_traffic_gb(traffic["total"])
    except Exception as e:
        log.error(f"Error getting traffic stats: {e}")
        traffic_used = "Недоступно"
    
    # Determine subscription status text
    from datetime import datetime
    now = datetime.utcnow()
    if user.is_active and user.subscription_expires_at and user.subscription_expires_at > now:
        sub_status = f"✅ Активна до {format_date(user.subscription_expires_at)}"
    elif user.is_active and not user.subscription_expires_at:
        sub_status = "✅ Активна (без ограничения срока)"
    elif not user.is_active and user.trial_used:
        sub_status = "⏳ Триал использован, ожидает оплаты"
    elif not user.is_active and not user.trial_used:
        sub_status = "⏳ Ожидает активации (триал/оплата)"
    else:
        sub_status = "❌ Истекла"

    trial_status = "Использован" if user.trial_used else "Доступен"
    sub_link = await _get_sub_link(user)

    profile_text = (
        "👤 <b>Ваш профиль</b>\n\n"
        f"📝 Имя: {user.full_name}\n"
        f"🆔 Telegram ID: {user.tg_id}\n"
        f"🔐 Протокол: {user.protocol}\n"
        f"📊 Подписка: {sub_status}\n"
        f"🎁 Пробный период: {trial_status}\n"
        f"📈 Использовано трафика: {traffic_used}\n"
        f"📅 Дата подключения: {format_date(user.created_at)}\n"
    )

    # Back button + clickable subscription link (only with active subscription)
    kb_rows = []
    if sub_link:
        kb_rows.append([
            InlineKeyboardButton(text="🔗 Перейти в подписку", url=sub_link)
        ])
    kb_rows.append([InlineKeyboardButton(text="◀️ Назад", callback_data="user_menu")])
    back_kb = InlineKeyboardMarkup(inline_keyboard=kb_rows)
    
    await callback.message.edit_text(profile_text, reply_markup=back_kb, parse_mode="HTML")
    await callback.answer()


@router.callback_query(F.data == "sub_link")
async def show_subscription_link(callback: CallbackQuery, session: AsyncSession):
    """Show the subscription link for importing into VPN apps."""
    user_repo = UserRepository(session)
    user = await user_repo.get_by_tg_id(callback.from_user.id)
    
    if not user or not user.is_approved:
        await callback.message.edit_text(
            "❌ У вас нет доступа. Запросите доступ сначала.",
            reply_markup=get_request_access_keyboard()
        )
        await callback.answer()
        return
    
    try:
        sub_link = await _get_sub_link(user)

        if not sub_link:
            await callback.answer(
                "🔒 Ссылка на подписку доступна после активации пробного периода "
                "или оплаты подписки.",
                show_alert=True
            )
            return

        back_kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="🔗 Перейти в подписку", url=sub_link)],
                [InlineKeyboardButton(text="◀️ Назад", callback_data="user_menu")]
            ]
        )

        await callback.message.edit_text(
            f"📋 <b>Ссылка на подписку</b>\n\n"
            f"Скопируйте ссылку ниже и импортируйте её в ваше VPN-приложение:\n\n"
            f"<code>{sub_link}</code>\n\n"
            f"После импорта приложение автоматически загрузит ваш конфиг.",
            reply_markup=back_kb,
            parse_mode="HTML"
        )
        await callback.answer()

    except Exception as e:
        log.error(f"Error getting subscription link: {e}")
        await callback.answer("❌ Ошибка при получении ссылки на подписку.", show_alert=True)


@router.callback_query(F.data == "user_instructions")
async def show_instructions(callback: CallbackQuery):
    """Show VPN client installation instructions."""
    instructions = (
        "📖 <b>Инструкции по подключению</b>\n\n"
        "<b>Шаг 1: Установите приложение</b>\n\n"
        "📱 <b>Android:</b>\n"
        "V2RayNG - https://play.google.com/store/apps/details?id=com.v2ray.ang\n\n"
        "💻 <b>Windows/Linux:</b>\n"
        "Nekoray - https://github.com/MatsuriDayo/nekoray/releases\n\n"
        "🍎 <b>iOS:</b>\n"
        "Streisand - https://apps.apple.com/app/streisand/id6450534064\n\n"
        "<b>Шаг 2: Подключитесь</b>\n"
        "1. Нажмите кнопку '🔗 Подключиться' в боте\n"
        "2. Отсканируйте QR-код в приложении или скопируйте ссылку\n"
        "3. Нажмите 'Подключиться' в приложении\n\n"
        "✅ Готово! Вы подключены к VPN."
    )
    
    # Add back button
    back_kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="◀️ Назад", callback_data="user_menu")]
        ]
    )
    
    await callback.message.edit_text(instructions, reply_markup=back_kb, parse_mode="HTML")
    await callback.answer()


@router.callback_query(F.data == "user_menu")
async def show_user_menu(callback: CallbackQuery, session: AsyncSession):
    """Show user main menu."""
    user_repo = UserRepository(session)
    user = await user_repo.get_by_tg_id(callback.from_user.id)
    
    if not user or not user.is_approved:
        # Try to delete if it's a photo message
        try:
            await callback.message.delete()
        except:
            pass
        
        await callback.bot.send_message(
            callback.from_user.id,
            "❌ У вас нет доступа.",
            reply_markup=get_request_access_keyboard()
        )
        await callback.answer()
        return
    
    # If it's a photo message (from connection), delete it and send new menu
    menu_kb = get_main_menu_keyboard(
        show_trial=not user.trial_used,
        web_app_url=_web_app_url(callback.from_user.id),
        sub_link=await _get_sub_link(user),
    )
    if callback.message.photo:
        await callback.message.delete()
        await callback.bot.send_message(
            callback.from_user.id,
            f"👋 Привет, {user.full_name}!\n\n"
            "Выберите действие:",
            reply_markup=menu_kb,
            parse_mode="HTML"
        )
    else:
        # If it's a text message, edit it
        await callback.message.edit_text(
            f"👋 Привет, {user.full_name}!\n\n"
            "Выберите действие:",
            reply_markup=menu_kb,
            parse_mode="HTML"
        )
    
    await callback.answer()


@router.callback_query(F.data == "buy_subscription")
async def buy_subscription(callback: CallbackQuery, session: AsyncSession):
    """Show available subscription plans."""
    user_repo = UserRepository(session)
    user = await user_repo.get_by_tg_id(callback.from_user.id)
    if not user or not user.is_approved:
        await callback.message.edit_text(
            "❌ У вас нет доступа. Запросите доступ сначала.",
            reply_markup=get_request_access_keyboard()
        )
        await callback.answer()
        return

    from services.subscription_service import parse_plans as _parse_plans
    plans = _parse_plans(settings.PLANS)

    await callback.message.edit_text(
        "💳 <b>Тарифы подписки</b>\n\n"
        "Выберите подходящий тариф:",
        reply_markup=get_plans_keyboard(plans),
        parse_mode="HTML"
    )
    await callback.answer()


def _days_left(user) -> int | None:
    now = datetime.utcnow()
    exp = user.subscription_expires_at
    if exp is None and user.is_active:
        return None
    if exp is None:
        return 0
    return max(0, (exp - now).days)


async def _payment_recipients(session: AsyncSession, payer) -> list[dict]:
    group_repo = PaymentGroupRepository(session)
    group = await group_repo.get_user_group(payer.id)
    if not group:
        return [{"id": payer.id, "name": payer.full_name, "self": True, "days_left": _days_left(payer)}]
    members = await group_repo.list_members(group.id)
    recipients = []
    payer_unlimited = payer.subscription_expires_at is None and payer.is_active
    if not payer_unlimited:
        recipients.append({"id": payer.id, "name": payer.full_name, "self": True, "days_left": _days_left(payer)})
    for _, user in members:
        if user.id == payer.id:
            continue
        if not user.is_approved:
            continue
        # Unlimited users should not be selectable as paid recipients.
        if user.subscription_expires_at is None and user.is_active:
            continue
        recipients.append({"id": user.id, "name": user.full_name, "self": False, "days_left": _days_left(user)})
    if not recipients and not payer_unlimited:
        recipients.append({"id": payer.id, "name": payer.full_name, "self": True, "days_left": _days_left(payer)})
    return recipients


async def _create_payment_for_recipient(callback: CallbackQuery, session: AsyncSession, plan_code: str, recipient_id: int):
    plan = get_plan(plan_code)
    if not plan:
        await callback.answer("❌ Неверный тариф.", show_alert=True)
        return

    user_repo = UserRepository(session)
    payment_repo = PaymentRepository(session)
    group_repo = PaymentGroupRepository(session)
    payer = await user_repo.get_by_tg_id(callback.from_user.id)
    if not payer or not payer.is_approved:
        await callback.answer("❌ У вас нет доступа.", show_alert=True)
        return

    existing = await payment_repo.get_pending_by_user(payer.id)
    if existing:
        await callback.message.edit_text(
            "⏳ У вас уже есть заявка на оплату, ожидающая подтверждения.\n"
            "Администратор скоро её обработает.",
            reply_markup=get_back_to_menu_keyboard(),
            parse_mode="HTML"
        )
        await callback.answer()
        return

    recipients = await _payment_recipients(session, payer)
    allowed_ids = {r["id"] for r in recipients}
    if recipient_id not in allowed_ids:
        await callback.answer("❌ Нельзя выбрать этого получателя.", show_alert=True)
        return

    recipient = await user_repo.get_by_id(recipient_id)
    if not recipient:
        await callback.answer("❌ Получатель не найден.", show_alert=True)
        return

    group = await group_repo.get_user_group(payer.id)
    payment = await payment_repo.create(
        user_id=payer.id,
        recipient_user_id=recipient.id,
        group_id=group.id if group and recipient.id != payer.id else None,
        plan_code=plan.code,
        plan_title=plan.title,
        plan_days=plan.days,
        amount=plan.price,
        kind="purchase",
    )

    details = settings.PAYMENT_DETAILS or "Реквизиты не указаны."
    contact = f"\n📞 Администратор: {settings.PAYMENT_CONTACT}" if settings.PAYMENT_CONTACT else ""
    recipient_line = "" if recipient.id == payer.id else f"Получатель: {recipient.full_name}\n"

    await callback.message.edit_text(
        f"💳 <b>Оплата подписки</b>\n\n"
        f"Тариф: {plan.title}\n"
        f"{recipient_line}"
        f"Сумма: {plan.price_text}\n\n"
        f"📋 <b>Реквизиты:</b>\n{details}{contact}\n\n"
        "После оплаты нажмите кнопку «Я оплатил(а)». "
        "Администратор проверит платёж и активирует подписку.",
        reply_markup=get_payment_keyboard(payment.id),
        parse_mode="HTML"
    )
    await callback.answer()


@router.callback_query(F.data.startswith("buy_plan:"))
async def buy_plan(callback: CallbackQuery, session: AsyncSession):
    """Create payment flow: choose recipient if payer belongs to a group."""
    _, plan_code = callback.data.split(":", 1)
    plan = get_plan(plan_code)
    if not plan:
        await callback.answer("❌ Неверный тариф.", show_alert=True)
        return

    user_repo = UserRepository(session)
    payer = await user_repo.get_by_tg_id(callback.from_user.id)
    if not payer or not payer.is_approved:
        await callback.answer("❌ У вас нет доступа.", show_alert=True)
        return

    recipients = await _payment_recipients(session, payer)
    if len(recipients) == 1:
        await _create_payment_for_recipient(callback, session, plan_code, payer.id)
        return

    await callback.message.edit_text(
        f"💳 <b>{plan.title}</b>\n\n"
        "Выберите, за кого оплатить подписку:",
        reply_markup=get_pay_recipient_keyboard(recipients, plan_code),
        parse_mode="HTML",
    )
    await callback.answer()


@router.callback_query(F.data.startswith("pay_for:"))
async def pay_for_recipient(callback: CallbackQuery, session: AsyncSession):
    parts = callback.data.split(":", 2)
    if len(parts) != 3:
        await callback.answer("❌ Некорректные данные.", show_alert=True)
        return
    _, plan_code, recipient_id = parts
    await _create_payment_for_recipient(callback, session, plan_code, int(recipient_id))


@router.callback_query(F.data.startswith("payment_paid:"))
async def payment_paid(callback: CallbackQuery, session: AsyncSession):
    """User reports they paid; notify admin."""
    _, payment_id = callback.data.split(":", 1)
    payment_id = int(payment_id)

    payment_repo = PaymentRepository(session)
    user_repo = UserRepository(session)

    payment = await payment_repo.get_by_id(payment_id)
    if not payment or payment.status != "pending":
        await callback.answer("❌ Заявка на оплату не найдена.", show_alert=True)
        return

    user = await user_repo.get_by_id(payment.user_id)
    if not user:
        await callback.answer("❌ Пользователь не найден.", show_alert=True)
        return

    recipient = await user_repo.get_by_id(payment.recipient_user_id or payment.user_id)
    group_repo = PaymentGroupRepository(session)
    group = await group_repo.get_by_id(payment.group_id) if payment.group_id else await group_repo.get_user_group(user.id)
    recipient_name = recipient.full_name if recipient else f"#{payment.recipient_user_id}"
    group_line = f"👥 Группа: {group.name}\n" if group and recipient and recipient.id != user.id else ""
    # Notify admin
    text = (
        f"💳 <b>Платёж ожидает подтверждения</b>\n\n"
        f"👤 Плательщик: {user.full_name} (@{user.username or 'нет'})\n"
        f"🆔 Telegram ID плательщика: {user.tg_id}\n"
        f"🎯 Получатель: {recipient_name}\n"
        f"{group_line}"
        f"📋 Тариф: {payment.plan_title}\n"
        f"💰 Сумма: {payment.amount:g}\n"
        f"🆔 Заявка: #{payment.id}\n\n"
        "Подтвердите или отклоните оплату:"
    )
    await callback.bot.send_message(
        settings.ADMIN_TG_ID,
        text,
        reply_markup=get_payment_approval_keyboard(payment.id, _admin_web_app_url()),
        parse_mode="HTML"
    )

    await callback.answer("✅ Информация отправлена администратору.")
    await callback.message.edit_text(
        "✅ Информация об оплате отправлена администратору.\n"
        "Ожидайте подтверждения.",
        reply_markup=get_back_to_menu_keyboard(),
        parse_mode="HTML"
    )


@router.callback_query(F.data == "trial_start")
async def trial_start(callback: CallbackQuery, session: AsyncSession):
    """Activate one-time 10-day trial period."""
    user_repo = UserRepository(session)
    user = await user_repo.get_by_tg_id(callback.from_user.id)
    if not user or not user.is_approved:
        await callback.message.edit_text(
            "❌ У вас нет доступа. Запросите доступ сначала.",
            reply_markup=get_request_access_keyboard()
        )
        await callback.answer()
        return

    service = SubscriptionService(session)
    ok, message, expires_at = await service.activate_trial(user)

    if not ok:
        await callback.message.edit_text(
            f"❌ {message}",
            reply_markup=get_main_menu_keyboard(
                show_trial=False,
                web_app_url=_web_app_url(callback.from_user.id),
                sub_link=await _get_sub_link(user),
            ),
            parse_mode="HTML"
        )
        await callback.answer()
        return

    # Notify admin that a trial was issued
    try:
        await callback.bot.send_message(
            settings.ADMIN_TG_ID,
            (
                f"🎁 <b>Выдан пробный период</b>\n\n"
                f"👤 Пользователь: {user.full_name} (@{user.username or 'нет'})\n"
                f"🆔 Telegram ID: {user.tg_id}\n"
                f"📧 Email: {user.email}\n"
                f"📅 До: {format_date(expires_at) if expires_at else '—'}"
            ),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(
                    text="🖥 Открыть веб-панель",
                    web_app=WebAppInfo(url=_admin_web_app_url()),
                )
            ]]),
            parse_mode="HTML"
        )
    except Exception as e:
        log.error(f"Failed to notify admin about trial: {e}")

    await callback.message.edit_text(
        f"🎉 <b>Пробный период активирован!</b>\n\n"
        f"⏰ Действует до: {format_expiry(expires_at)}\n\n"
        "Теперь вы можете подключиться к VPN.",
        reply_markup=get_main_menu_keyboard(
            show_trial=False,
            web_app_url=_web_app_url(callback.from_user.id),
            sub_link=await _get_sub_link(user),
        ),
        parse_mode="HTML"
    )
    await callback.answer()


@router.callback_query(F.data == "web_panel")
async def show_web_panel(callback: CallbackQuery, session: AsyncSession):
    """Send the user a personal link to the web panel."""
    from web.app import generate_user_token

    token = generate_user_token(callback.from_user.id)
    web_url = f"{settings.WEB_PUBLIC_URL.rstrip('/')}/user/dashboard?token={token}"

    back_kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="◀️ Назад", callback_data="user_menu")]
        ]
    )

    await callback.message.edit_text(
        "🌐 <b>Веб-панель</b>\n\n"
        "Персональная ссылка для управления подпиской:\n\n"
        f"<code>{web_url}</code>\n\n"
        "Откройте ссылку в браузере, чтобы смотреть статус подписки, "
        "трафик и управлять тарифами.",
        reply_markup=back_kb,
        parse_mode="HTML"
    )
    await callback.answer()


@router.callback_query(F.data == "renew_subscription")
async def renew_subscription(callback: CallbackQuery, session: AsyncSession):
    """Renew subscription — alias to buy_subscription flow."""
    await buy_subscription(callback, session)
