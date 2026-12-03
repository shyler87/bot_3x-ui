"""Admin handlers for the bot."""

from aiogram import Router, F
from aiogram.filters import Command
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton, WebAppInfo
from sqlalchemy.ext.asyncio import AsyncSession

import uuid

from bot.keyboards.admin_kb import (
    get_user_list_keyboard,
    get_user_management_keyboard,
    get_delete_confirmation_keyboard,
    get_inbound_list_keyboard,
    get_admin_menu_keyboard,
    get_payment_approval_keyboard,
    get_payments_list_keyboard
)
from database.repositories import UserRepository, AccessRequestRepository, ActiveInboundRepository, PaymentRepository, PaymentGroupRepository
from services.xui_client import XUIClient, XUIClientError
from services.subscription_service import SubscriptionService, from_panel_ms
from services.payment_service import PaymentService
from utils.formatters import format_traffic_gb, format_status, format_date, format_expiry
from core.logger import log
from core.config import settings
from bot.middlewares.auth import AdminCheckMiddleware
from datetime import datetime, timedelta
from utils.formatters import now_vl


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


def _user_web_app_url(tg_id: int) -> str:
    """Build a personal Mini App URL for a regular user."""
    base = settings.WEB_PUBLIC_URL.rstrip("/")
    try:
        from web.app import generate_user_token
        token = generate_user_token(tg_id)
    except Exception as e:  # pragma: no cover - defensive
        log.error(f"Failed to build user web app URL: {e}")
        return ""
    return f"{base}/user/dashboard?token={token}"


def _panel_keyboard(tg_id: int, admin: bool = False) -> InlineKeyboardMarkup:
    """Notification keyboard with a single panel-open button.

    Admin notifications get the web-panel URL; regular users get their
    personal Mini App URL. Every bot notification must include this button.
    """
    if admin:
        panel_url = _admin_web_app_url()
        text = "🖥 Открыть веб-панель"
        fallback = f"{settings.WEB_PUBLIC_URL.rstrip('/')}/admin"
    else:
        panel_url = _user_web_app_url(tg_id)
        text = "🖥 Открыть панель"
        fallback = f"{settings.WEB_PUBLIC_URL.rstrip('/')}/user"
    if panel_url:
        button = InlineKeyboardButton(text=text, web_app=WebAppInfo(url=panel_url))
    else:
        button = InlineKeyboardButton(text=text, url=fallback)
    return InlineKeyboardMarkup(inline_keyboard=[[button]])


def _approved_keyboard(tg_id: int) -> InlineKeyboardMarkup:
    """Keyboard sent to a user right after the access request is approved."""
    return _panel_keyboard(tg_id)


router = Router()
router.message.middleware(AdminCheckMiddleware())
router.callback_query.middleware(AdminCheckMiddleware())


@router.message(Command("admin"))
async def cmd_admin(message: Message, session: AsyncSession):
    """Handle /admin command - show admin menu."""
    user_repo = UserRepository(session)
    users = await user_repo.get_all()
    
    total_users = len(users)
    active_users = len([u for u in users if u.is_active])
    approved_users = len([u for u in users if u.is_approved])
    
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


@router.callback_query(F.data.startswith("admin_page:"))
async def admin_page(callback: CallbackQuery, session: AsyncSession):
    """Handle pagination for user list."""
    page = int(callback.data.split(":")[1])
    
    user_repo = UserRepository(session)
    users = await user_repo.get_all()
    
    await callback.message.edit_reply_markup(
        reply_markup=get_user_list_keyboard(users, page=page)
    )
    await callback.answer()


@router.callback_query(F.data.startswith("approve_select:"))
async def approve_select_inbound(callback: CallbackQuery, session: AsyncSession):
    """Approve request with all enabled inbounds (no manual selection needed)."""
    _, user_id, request_id = callback.data.split(":")
    user_id = int(user_id)
    request_id = int(request_id)

    user_repo = UserRepository(session)
    request_repo = AccessRequestRepository(session)
    inbound_repo = ActiveInboundRepository(session)

    user = await user_repo.get_by_id(user_id)
    if not user:
        await callback.answer("❌ Пользователь не найден.", show_alert=True)
        return

    enabled_inbounds = await inbound_repo.get_enabled()
    if not enabled_inbounds:
        await callback.answer(
            "❌ Нет активных инбаундов. Используйте /settings для настройки.",
            show_alert=True
        )
        return

    inbound_ids = [ib.inbound_id for ib in enabled_inbounds]
    inbound_names = ", ".join(
        f"{ib.remark} ({ib.protocol})" for ib in enabled_inbounds
    )

    try:
        log.info(
            f"Approving user: id={user.id}, email={user.email}, uuid={user.uuid}, "
            f"inbound_ids={inbound_ids}"
        )

        # Create client in 3x-ui attached to ALL enabled inbounds
        async with XUIClient() as xui:
            existing = await xui.find_client_in_all_inbounds(user.email)
            if existing:
                # Already exists: just attach to the enabled inbounds
                current_ids = set(
                    int(i) for i in (existing.get("inboundIds") or [])
                )
                missing = [i for i in inbound_ids if i not in current_ids]
                if missing:
                    await xui.attach_client(user.email, missing)
                # Subscription ID must match the user name
                if existing.get("subId") != user.email:
                    await xui.update_client(user.email, {"subId": user.email})
            else:
                await xui.create_client(
                    email=user.email,
                    uuid=user.uuid,
                    inbound_ids=inbound_ids,
                    enable=False,
                    tg_id=user.tg_id,
                )

        # Update database: save first inbound as primary, user has access to all.
        # is_active stays False until trial/payment activates the client.
        await user_repo.update_approval_status(user_id, True, inbound_ids[0])
        await user_repo.update_active_status(user_id, False)
        await request_repo.update_status(request_id, "approved", callback.from_user.id)

        # Notification feed entry
        from database.repositories import EventRepository
        await EventRepository(session).create(
            title="✅ Заявка одобрена",
            type="approve",
            text=f"{user.full_name} (tg_id={user.tg_id})",
            tg_id=user.tg_id,
            user_id=user.id,
        )

        # Notify user
        await callback.bot.send_message(
            user.tg_id,
            "🎉 <b>Ваша заявка одобрена!</b>\n\n"
            f"Доступные инбаунды: {inbound_names}\n\n"
            "Откройте веб-панель для управления подпиской.",
            reply_markup=_approved_keyboard(user.tg_id),
            parse_mode="HTML"
        )

        # Update admin message
        await callback.message.edit_text(
            f"{callback.message.text}\n\n"
            f"✅ <b>Одобрено администратором</b>\n"
            f"Инбаунды: {inbound_names}",
            parse_mode="HTML"
        )

        await callback.answer("✅ Заявка одобрена!")
        log.info(
            f"Admin {callback.from_user.id} approved user {user_id} "
            f"with inbounds {inbound_ids}"
        )

    except XUIClientError as e:
        error_msg = str(e)
        log.error(f"Error creating client in 3x-ui: {e}")

        if "уже существует" in error_msg or "Duplicate" in error_msg:
            await callback.answer(
                f"❌ {error_msg}\n\n"
                f"Удалите дубликат через 'Все клиенты 3x-ui' или панель.",
                show_alert=True
            )
        else:
            await callback.answer(
                f"❌ Ошибка при создании клиента:\n{error_msg[:200]}",
                show_alert=True
            )
    except Exception as e:
        log.error(f"Error approving request: {e}")
        await callback.answer("❌ Произошла ошибка.", show_alert=True)


@router.callback_query(F.data.startswith("reject:"))
async def reject_request(callback: CallbackQuery, session: AsyncSession):
    """Handle access request rejection."""
    _, user_id, request_id = callback.data.split(":")
    user_id = int(user_id)
    request_id = int(request_id)
    
    user_repo = UserRepository(session)
    request_repo = AccessRequestRepository(session)
    
    user = await user_repo.get_by_id(user_id)
    if not user:
        await callback.answer("❌ Пользователь не найден.", show_alert=True)
        return
    
    try:
        # Update request status
        await request_repo.update_status(request_id, "rejected", callback.from_user.id)
        
        # Delete user from database to allow re-application
        await user_repo.delete_user(user_id)
        
        # Notify user
        await callback.bot.send_message(
            user.tg_id,
            "❌ К сожалению, ваша заявка на доступ была отклонена.\n\n"
            "Вы можете подать новую заявку, используя /start",
            reply_markup=_panel_keyboard(user.tg_id),
        )
        
        # Update admin message
        await callback.message.edit_text(
            f"{callback.message.text}\n\n"
            f"❌ <b>Отклонено администратором</b>",
            parse_mode="HTML"
        )
        
        await callback.answer("✅ Заявка отклонена. Пользователь удален из базы.")
        log.info(f"Admin {callback.from_user.id} rejected and deleted user {user_id}")
    
    except Exception as e:
        log.error(f"Error rejecting request: {e}")
        await callback.answer("❌ Произошла ошибка.", show_alert=True)


@router.callback_query(F.data.startswith("user_info:"))
async def show_user_info(callback: CallbackQuery, session: AsyncSession):
    """Show detailed user information."""
    user_id = int(callback.data.split(":")[1])
    
    user_repo = UserRepository(session)
    user = await user_repo.get_by_id(user_id)
    
    if not user:
        await callback.answer("❌ Пользователь не найден.", show_alert=True)
        return
    
    # Get traffic statistics
    try:
        async with XUIClient() as xui:
            traffic = await xui.get_client_traffic(user.email)
            traffic_text = format_traffic_gb(traffic["total"])
    except Exception as e:
        log.error(f"Error getting traffic: {e}")
        traffic_text = "Недоступно"
    
    user_info = (
        f"👤 <b>Информация о пользователе</b>\n\n"
        f"📝 Имя: {user.full_name}\n"
        f"🆔 Telegram ID: {user.tg_id}\n"
        f"📱 Username: @{user.username or 'нет'}\n"
        f"📧 Email: {user.email}\n"
        f"🔐 Протокол: {user.protocol}\n"
        f"📊 Статус: {format_status(user.is_active)}\n"
        f"📈 Использовано: {traffic_text}\n"
        f"📅 Создан: {format_date(user.created_at)}\n"
    )
    
    await callback.message.edit_text(
        user_info,
        reply_markup=get_user_management_keyboard(user_id, user.is_active),
        parse_mode="HTML"
    )
    await callback.answer()


@router.callback_query(F.data.startswith("deactivate:"))
async def deactivate_user(callback: CallbackQuery, session: AsyncSession):
    """Deactivate user."""
    user_id = int(callback.data.split(":")[1])
    
    user_repo = UserRepository(session)
    user = await user_repo.get_by_id(user_id)
    
    if not user:
        await callback.answer("❌ Пользователь не найден.", show_alert=True)
        return
    
    try:
        # Check if user has inbound_id
        if not user.inbound_id:
            await callback.answer("❌ У пользователя нет назначенного инбаунда.", show_alert=True)
            return
        
        # Update status in 3x-ui
        async with XUIClient() as xui:
            await xui.update_client_status(user.email, False, user.uuid, user.inbound_id)
        
        # Update database
        await user_repo.update_active_status(user_id, False)
        
        # Notify user
        await callback.bot.send_message(
            user.tg_id,
            "⚠️ Ваш доступ к VPN был деактивирован администратором.",
            reply_markup=_panel_keyboard(user.tg_id),
        )
        
        await callback.answer("✅ Пользователь деактивирован.")
        
        # Refresh user info
        await show_user_info(callback, session)
        
        log.info(f"Admin {callback.from_user.id} deactivated user {user_id}")
    
    except Exception as e:
        log.error(f"Error deactivating user: {e}")
        await callback.answer("❌ Ошибка при деактивации.", show_alert=True)


@router.callback_query(F.data.startswith("activate:"))
async def activate_user(callback: CallbackQuery, session: AsyncSession):
    """Activate user."""
    user_id = int(callback.data.split(":")[1])
    
    user_repo = UserRepository(session)
    user = await user_repo.get_by_id(user_id)
    
    if not user:
        await callback.answer("❌ Пользователь не найден.", show_alert=True)
        return
    
    try:
        # Check if user has inbound_id
        if not user.inbound_id:
            await callback.answer("❌ У пользователя нет назначенного инбаунда.", show_alert=True)
            return
        
        # Update status in 3x-ui
        async with XUIClient() as xui:
            await xui.update_client_status(user.email, True, user.uuid, user.inbound_id)
        
        # Update database
        await user_repo.update_active_status(user_id, True)
        
        # Notify user
        await callback.bot.send_message(
            user.tg_id,
            "✅ Ваш доступ к VPN был активирован администратором.",
            reply_markup=_panel_keyboard(user.tg_id),
        )
        
        await callback.answer("✅ Пользователь активирован.")
        
        # Refresh user info
        await show_user_info(callback, session)
        
        log.info(f"Admin {callback.from_user.id} activated user {user_id}")
    
    except Exception as e:
        log.error(f"Error activating user: {e}")
        await callback.answer("❌ Ошибка при активации.", show_alert=True)


@router.callback_query(F.data.startswith("delete:"))
async def confirm_delete_user(callback: CallbackQuery):
    """Ask for confirmation before deleting user."""
    user_id = int(callback.data.split(":")[1])
    
    await callback.message.edit_text(
        "⚠️ <b>Подтверждение удаления</b>\n\n"
        "Вы уверены, что хотите удалить этого пользователя?\n"
        "Это действие нельзя отменить!",
        reply_markup=get_delete_confirmation_keyboard(user_id),
        parse_mode="HTML"
    )
    await callback.answer()


@router.callback_query(F.data.startswith("confirm_delete:"))
async def delete_user(callback: CallbackQuery, session: AsyncSession):
    """Delete user from database and 3x-ui."""
    user_id = int(callback.data.split(":")[1])
    
    user_repo = UserRepository(session)
    user = await user_repo.get_by_id(user_id)
    
    if not user:
        await callback.answer("❌ Пользователь не найден.", show_alert=True)
        return
    
    try:
        # Best-effort delete in 3x-ui: missing/stale panel client should not block
        # account cleanup in the bot DB.
        if user.email:
            try:
                async with XUIClient() as xui:
                    await xui.delete_client_from_all_inbounds(user.email)
            except Exception as xui_err:
                log.warning(f"XUI delete during user delete failed (ignored): {xui_err}")

        # Delete from database
        deleted = await user_repo.delete_user(user_id)
        if not deleted:
            await callback.answer("❌ Пользователь не найден.", show_alert=True)
            return

        # Notify user
        try:
            await callback.bot.send_message(
                user.tg_id,
                "❌ Ваш доступ к VPN был удален администратором.",
                reply_markup=_panel_keyboard(user.tg_id),
            )
        except Exception:
            pass  # User might have blocked the bot

        await callback.message.edit_text("✅ Пользователь успешно удален.")
        log.info(f"Admin {callback.from_user.id} deleted user {user_id}")

    except Exception as e:
        log.exception(f"Error deleting user {user_id}: {e}")
        await callback.answer("❌ Ошибка при удалении пользователя.", show_alert=True)


@router.callback_query(F.data == "admin_list")
async def back_to_list(callback: CallbackQuery, session: AsyncSession):
    """Go back to user list."""
    user_repo = UserRepository(session)
    users = await user_repo.get_all()
    
    total_users = len(users)
    active_users = len([u for u in users if u.is_active])
    approved_users = len([u for u in users if u.is_approved])
    
    stats_text = (
        "👨‍💼 <b>Панель администратора</b>\n\n"
        f"👥 Всего пользователей: {total_users}\n"
        f"✅ Одобрено: {approved_users}\n"
        f"🟢 Активных: {active_users}\n\n"
        "Выберите пользователя для управления:"
    )
    
    await callback.message.edit_text(
        stats_text,
        reply_markup=get_user_list_keyboard(users),
        parse_mode="HTML"
    )
    await callback.answer()


@router.message(Command("settings"))
async def cmd_settings(message: Message, session: AsyncSession):
    """Handle /settings command - manage active inbounds."""
    inbound_repo = ActiveInboundRepository(session)
    
    try:
        # Get all inbounds from 3x-ui
        async with XUIClient() as xui:
            all_inbounds = await xui.get_inbound_list()
        
        if not all_inbounds:
            await message.answer("❌ Не удалось получить список инбаундов из 3x-ui.")
            return
        
        # Get enabled inbounds from DB
        enabled_inbounds = await inbound_repo.get_enabled()
        enabled_ids = {inb.inbound_id for inb in enabled_inbounds}
        
        # Prepare inbound list with status
        inbound_list = []
        for inbound in all_inbounds:
            inbound_list.append({
                "id": inbound.get("id"),
                "remark": inbound.get("remark", "Без названия"),
                "protocol": inbound.get("protocol", "Unknown"),
                "port": inbound.get("port", 0),
                "is_enabled": inbound.get("id") in enabled_ids
            })
        
        settings_text = (
            "⚙️ <b>Настройки инбаундов</b>\n\n"
            "Выберите инбаунды, которые будут доступны для подключения пользователей.\n\n"
            "✅ - Включен\n"
            "⚪ - Выключен"
        )
        
        await message.answer(
            settings_text,
            reply_markup=get_inbound_list_keyboard(inbound_list),
            parse_mode="HTML"
        )
        
    except Exception as e:
        log.error(f"Error getting inbound list: {e}")
        await message.answer("❌ Ошибка при получении списка инбаундов.")


@router.callback_query(F.data.startswith("toggle_inbound:"))
async def toggle_inbound(callback: CallbackQuery, session: AsyncSession):
    """Toggle inbound enabled status."""
    inbound_id = int(callback.data.split(":")[1])
    
    inbound_repo = ActiveInboundRepository(session)
    
    try:
        # Get all inbounds from 3x-ui
        async with XUIClient() as xui:
            all_inbounds = await xui.get_inbound_list()
        
        # Find the inbound
        selected_inbound = None
        for inb in all_inbounds:
            if inb.get("id") == inbound_id:
                selected_inbound = inb
                break
        
        if not selected_inbound:
            await callback.answer("❌ Инбаунд не найден.", show_alert=True)
            return
        
        # Check if exists in DB
        existing = await inbound_repo.get_by_inbound_id(inbound_id)
        
        if existing:
            # Toggle status
            new_status = not existing.is_enabled
            await inbound_repo.toggle_enabled(inbound_id, new_status)
        else:
            # Create new active inbound
            await inbound_repo.create_or_update(
                inbound_id=inbound_id,
                remark=selected_inbound.get("remark", "Без названия"),
                protocol=selected_inbound.get("protocol", "Unknown"),
                port=selected_inbound.get("port", 0),
                is_enabled=True
            )
        
        # Refresh the list
        enabled_inbounds = await inbound_repo.get_enabled()
        enabled_ids = {inb.inbound_id for inb in enabled_inbounds}
        
        inbound_list = []
        for inbound in all_inbounds:
            inbound_list.append({
                "id": inbound.get("id"),
                "remark": inbound.get("remark", "Без названия"),
                "protocol": inbound.get("protocol", "Unknown"),
                "port": inbound.get("port", 0),
                "is_enabled": inbound.get("id") in enabled_ids
            })
        
        await callback.message.edit_reply_markup(
            reply_markup=get_inbound_list_keyboard(inbound_list)
        )
        await callback.answer("✅ Статус обновлен!")
        
    except Exception as e:
        log.error(f"Error toggling inbound: {e}")
        await callback.answer("❌ Ошибка при обновлении статуса.", show_alert=True)


@router.callback_query(F.data == "refresh_inbounds")
async def refresh_inbounds(callback: CallbackQuery, session: AsyncSession):
    """Refresh inbound list from 3x-ui."""
    inbound_repo = ActiveInboundRepository(session)
    
    try:
        # Get all inbounds from 3x-ui
        async with XUIClient() as xui:
            all_inbounds = await xui.get_inbound_list()
        
        if not all_inbounds:
            await callback.answer("❌ Не удалось получить список инбаундов.", show_alert=True)
            return
        
        # Get enabled inbounds from DB
        enabled_inbounds = await inbound_repo.get_enabled()
        enabled_ids = {inb.inbound_id for inb in enabled_inbounds}
        
        # Prepare inbound list with status
        inbound_list = []
        for inbound in all_inbounds:
            inbound_list.append({
                "id": inbound.get("id"),
                "remark": inbound.get("remark", "Без названия"),
                "protocol": inbound.get("protocol", "Unknown"),
                "port": inbound.get("port", 0),
                "is_enabled": inbound.get("id") in enabled_ids
            })
        
        from datetime import datetime
        
        settings_text = (
            "⚙️ <b>Настройки инбаундов</b>\n\n"
            "Выберите инбаунды, которые будут доступны для подключения пользователей.\n\n"
            "✅ - Включен\n"
            "⚪ - Выключен\n\n"
            f"<i>Обновлено: {now_vl().strftime('%H:%M:%S')} (Владивосток)</i>"
        )
        
        try:
            await callback.message.edit_text(
                settings_text,
                reply_markup=get_inbound_list_keyboard(inbound_list),
                parse_mode="HTML"
            )
        except Exception as e:
            # If message is not modified, just update the answer
            if "message is not modified" not in str(e):
                raise
        
        await callback.answer("🔄 Список обновлен!")
        
    except Exception as e:
        log.error(f"Error refreshing inbound list: {e}")
        await callback.answer("❌ Ошибка при обновлении списка.", show_alert=True)


@router.callback_query(F.data == "admin_users")
async def show_admin_users(callback: CallbackQuery, session: AsyncSession):
    """Show bot users list."""
    user_repo = UserRepository(session)
    users = await user_repo.get_all()
    
    if not users:
        await callback.answer("📋 Список пользователей пуст.", show_alert=True)
        return
    
    total_users = len(users)
    active_users = len([u for u in users if u.is_active])
    approved_users = len([u for u in users if u.is_approved])
    
    stats_text = (
        "👨‍💼 <b>Пользователи бота</b>\n\n"
        f"👥 Всего пользователей: {total_users}\n"
        f"✅ Одобрено: {approved_users}\n"
        f"🟢 Активных: {active_users}\n\n"
        "Выберите пользователя для управления:"
    )
    
    await callback.message.edit_text(
        stats_text,
        reply_markup=get_user_list_keyboard(users),
        parse_mode="HTML"
    )
    await callback.answer()


@router.callback_query(F.data == "admin_settings")
async def show_admin_settings(callback: CallbackQuery, session: AsyncSession):
    """Show inbound settings."""
    inbound_repo = ActiveInboundRepository(session)
    
    try:
        # Get all inbounds from 3x-ui
        async with XUIClient() as xui:
            all_inbounds = await xui.get_inbound_list()
        
        if not all_inbounds:
            await callback.answer("❌ Не удалось получить список инбаундов.", show_alert=True)
            return
        
        # Get enabled inbounds from DB
        enabled_inbounds = await inbound_repo.get_enabled()
        enabled_ids = {inb.inbound_id for inb in enabled_inbounds}
        
        # Prepare inbound list with status
        inbound_list = []
        for inbound in all_inbounds:
            inbound_list.append({
                "id": inbound.get("id"),
                "remark": inbound.get("remark", "Без названия"),
                "protocol": inbound.get("protocol", "Unknown"),
                "port": inbound.get("port", 0),
                "is_enabled": inbound.get("id") in enabled_ids
            })
        
        settings_text = (
            "⚙️ <b>Настройки инбаундов</b>\n\n"
            "Выберите инбаунды, которые будут доступны для подключения пользователей.\n\n"
            "✅ - Включен\n"
            "⚪ - Выключен"
        )
        
        await callback.message.edit_text(
            settings_text,
            reply_markup=get_inbound_list_keyboard(inbound_list),
            parse_mode="HTML"
        )
        await callback.answer()
        
    except Exception as e:
        log.error(f"Error getting inbound list: {e}")
        await callback.answer("❌ Ошибка при получении списка инбаундов.", show_alert=True)


@router.callback_query(F.data == "admin_all_clients")
async def show_all_clients(callback: CallbackQuery, session: AsyncSession):
    """Show all inbounds with client counts."""
    try:
        async with XUIClient() as xui:
            inbounds = await xui.get_inbound_list()
            all_clients = await xui.get_all_clients()
        
        if not inbounds:
            await callback.answer("❌ Не удалось получить список инбаундов.", show_alert=True)
            return
        
        # Count clients per inbound using the v3 client -> inboundIds mapping
        counts = {}
        for client in all_clients:
            for inbound_id in client.get("inboundIds") or []:
                counts[inbound_id] = counts.get(inbound_id, 0) + 1
        
        buttons = []
        
        for inbound in inbounds:
            inbound_id = inbound.get("id")
            remark = inbound.get("remark", "Без названия")
            protocol = inbound.get("protocol", "Unknown")
            client_count = counts.get(inbound_id, 0)
            
            # Add button for this inbound
            buttons.append([
                InlineKeyboardButton(
                    text=f"🔹 {remark} ({protocol}) - {client_count} клиентов",
                    callback_data=f"inbound_clients:{inbound_id}"
                )
            ])
        
        text = (
            "📋 <b>Все клиенты 3x-ui</b>\n\n"
            f"Всего клиентов: {len(all_clients)}\n"
            f"Инбаундов: {len(inbounds)}\n\n"
            "Выберите инбаунд для просмотра клиентов:"
        )
        
        # Add back button
        buttons.append([
            InlineKeyboardButton(text="◀️ Назад", callback_data="admin_back")
        ])
        
        keyboard = InlineKeyboardMarkup(inline_keyboard=buttons)
        
        await callback.message.edit_text(
            text,
            reply_markup=keyboard,
            parse_mode="HTML"
        )
        await callback.answer()
        
    except Exception as e:
        log.error(f"Error getting all clients: {e}")
        await callback.answer("❌ Ошибка при получении списка клиентов.", show_alert=True)


@router.callback_query(F.data.startswith("inbound_clients:"))
async def show_inbound_clients(callback: CallbackQuery, session: AsyncSession):
    """Show clients for a specific inbound."""
    try:
        inbound_id = int(callback.data.split(":")[1])
        
        async with XUIClient() as xui:
            inbound_data = await xui.get_inbound(inbound_id)
            all_clients = await xui.get_all_clients()
        
        if not inbound_data.get("success"):
            await callback.answer("❌ Не удалось получить данные инбаунда.", show_alert=True)
            return
        
        obj = inbound_data.get("obj", {})
        remark = obj.get("remark", "Без названия")
        protocol = obj.get("protocol", "Unknown")
        
        # v3 API: a client lists the inbounds it belongs to in `inboundIds`
        clients = [
            client for client in all_clients
            if inbound_id in (client.get("inboundIds") or [])
        ]
        
        if not clients:
            text = (
                f"📋 <b>{remark}</b> ({protocol})\n\n"
                "Клиенты не найдены."
            )
            buttons = [[InlineKeyboardButton(text="◀️ Назад", callback_data="admin_all_clients")]]
        else:
            text = (
                f"📋 <b>{remark}</b> ({protocol})\n\n"
                f"Клиентов: {len(clients)}\n\n"
                "Нажмите на клиента для удаления:"
            )
            
            buttons = []
            for client in clients[:30]:  # Limit to 30 clients
                email = client.get('email', 'Unknown')
                enabled = client.get('enable', False)
                panel_id = client.get('id')
                status = "🟢" if enabled else "🔴"
                
                buttons.append([
                    InlineKeyboardButton(
                        text=f"{status} {email}",
                        callback_data=f"del_client:{inbound_id}:{panel_id}"
                    )
                ])
            
            if len(clients) > 30:
                text += f"\n... (показаны первые 30 из {len(clients)})"
            
            buttons.append([InlineKeyboardButton(text="◀️ Назад", callback_data="admin_all_clients")])
        
        keyboard = InlineKeyboardMarkup(inline_keyboard=buttons)
        
        await callback.message.edit_text(
            text,
            reply_markup=keyboard,
            parse_mode="HTML"
        )
        await callback.answer()
        
    except Exception as e:
        log.error(f"Error getting inbound clients: {e}")
        await callback.answer("❌ Ошибка.", show_alert=True)


@router.callback_query(F.data == "admin_back")
async def admin_back(callback: CallbackQuery, session: AsyncSession):
    """Go back to admin menu."""
    user_repo = UserRepository(session)
    users = await user_repo.get_all()
    
    total_users = len(users)
    active_users = len([u for u in users if u.is_active])
    approved_users = len([u for u in users if u.is_approved])
    
    stats_text = (
        "👨‍💼 <b>Панель администратора</b>\n\n"
        f"👥 Всего пользователей: {total_users}\n"
        f"✅ Одобрено: {approved_users}\n"
        f"🟢 Активных: {active_users}\n\n"
        "Выберите действие:"
    )
    
    await callback.message.edit_text(
        stats_text,
        reply_markup=get_admin_menu_keyboard(web_app_url=_admin_web_app_url()),
        parse_mode="HTML"
    )
    await callback.answer()


@router.callback_query(F.data.startswith("del_client:"))
async def delete_client_from_xui(callback: CallbackQuery, session: AsyncSession):
    """Delete client from 3x-ui."""
    try:
        # callback data: del_client:<inbound_id>:<panel_client_id>
        parts = callback.data.split(":", 2)
        if len(parts) == 3:
            inbound_id = parts[1]
            client_key = parts[2]
        else:
            client_key = parts[1]
            inbound_id = "0"
        
        if not client_key:
            await callback.answer("❌ Неверный клиент.", show_alert=True)
            return
        
        async with XUIClient() as xui:
            if client_key.isdigit():
                record = await xui.get_client_by_panel_id(int(client_key))
                email = (record or {}).get("email")
                ref = str(record.get("id")) if record else client_key
            else:
                # Legacy callback payload that still contains the email
                email = client_key
                ref = client_key
        
        if not email:
            await callback.answer("❌ Клиент не найден в панели.", show_alert=True)
            return
        
        # Confirm deletion
        confirm_keyboard = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="✅ Да, удалить",
                        callback_data=f"confirm_del:{inbound_id}:{ref}"
                    )
                ],
                [
                    InlineKeyboardButton(
                        text="❌ Отмена",
                        callback_data=f"inbound_clients:{inbound_id}" if inbound_id != "0" else "admin_all_clients"
                    )
                ]
            ]
        )
        
        await callback.message.edit_text(
            f"⚠️ <b>Подтверждение удаления</b>\n\n"
            f"Вы уверены, что хотите удалить клиента?\n\n"
            f"Email: <code>{email}</code>\n\n"
            f"Это действие нельзя отменить!",
            reply_markup=confirm_keyboard,
            parse_mode="HTML"
        )
        await callback.answer()
        
    except Exception as e:
        log.error(f"Error preparing client deletion: {e}")
        await callback.answer("❌ Ошибка.", show_alert=True)


@router.callback_query(F.data.startswith("confirm_del:"))
async def confirm_delete_client_from_xui(callback: CallbackQuery, session: AsyncSession):
    """Confirm and delete client from 3x-ui."""
    try:
        # callback data: confirm_del:<inbound_id>:<panel_client_id>
        parts = callback.data.split(":", 2)
        if len(parts) == 3:
            inbound_id = parts[1]
            client_key = parts[2]
        else:
            client_key = parts[1]
            inbound_id = "0"
        
        if not client_key:
            await callback.answer("❌ Неверный клиент.", show_alert=True)
            return
        
        async with XUIClient() as xui:
            if client_key.isdigit():
                record = await xui.get_client_by_panel_id(int(client_key))
                email = (record or {}).get("email")
            else:
                email = client_key
            
            if not email:
                await callback.answer("❌ Клиент не найден.", show_alert=True)
                return
            
            # Delete client from 3x-ui (search in all inbounds)
            success = await xui.delete_client_from_all_inbounds(email)
        
        if success:
            await callback.answer("✅ Клиент удален!")
            log.info(f"Admin {callback.from_user.id} deleted client {email}")
            
            # Return to inbound clients list
            if inbound_id != "0":
                # Create a fake callback to show inbound clients
                callback.data = f"inbound_clients:{inbound_id}"
                await show_inbound_clients(callback, session)
            else:
                await show_all_clients(callback, session)
        else:
            await callback.answer("❌ Клиент не найден.", show_alert=True)
        
    except Exception as e:
        log.error(f"Error deleting client: {e}")
        await callback.answer(f"❌ Ошибка при удалении: {str(e)[:100]}", show_alert=True)


@router.callback_query(F.data == "admin_payments")
async def admin_payments(callback: CallbackQuery, session: AsyncSession):
    """Show pending payment requests for admin approval."""
    payment_repo = PaymentRepository(session)
    payments = await payment_repo.get_pending()

    text = (
        "💳 <b>Ожидающие оплаты</b>\n\n"
        "Выберите заявку для подтверждения или отклонения:"
        if payments
        else "💳 <b>Платежи</b>\n\nНет заявок, ожидающих подтверждения."
    )

    keyboard = (
        get_payments_list_keyboard(payments)
        if payments
        else InlineKeyboardMarkup(
            inline_keyboard=[[
                InlineKeyboardButton(text="◀️ Назад", callback_data="admin_back")
            ]]
        )
    )

    try:
        if callback.message and callback.message.photo:
            await callback.message.delete()
            await callback.bot.send_message(
                callback.from_user.id,
                text,
                reply_markup=keyboard,
                parse_mode="HTML"
            )
        else:
            await callback.message.edit_text(
                text,
                reply_markup=keyboard,
                parse_mode="HTML"
            )
    except Exception as e:
        log.error(f"Error showing payments list: {e}")
        try:
            await callback.bot.send_message(
                callback.from_user.id,
                text,
                reply_markup=keyboard,
                parse_mode="HTML"
            )
        except Exception as e2:
            log.error(f"Error sending payments list: {e2}")
            await callback.answer("❌ Ошибка при открытии списка оплат.", show_alert=True)
            return

    await callback.answer()


@router.callback_query(F.data.startswith("pay_view:"))
async def admin_pay_view(callback: CallbackQuery, session: AsyncSession):
    """Show payment details with approve/reject buttons."""
    _, payment_id = callback.data.split(":", 1)
    payment_id = int(payment_id)

    payment_repo = PaymentRepository(session)
    user_repo = UserRepository(session)

    payment = await payment_repo.get_by_id(payment_id)
    if not payment:
        await callback.answer("❌ Заявка не найдена.", show_alert=True)
        return

    user = await user_repo.get_by_id(payment.user_id)
    user_text = (
        f"{user.full_name} (@{user.username or 'нет'}), tg_id={user.tg_id}"
        if user else f"пользователь #{payment.user_id}"
    )

    recipient = await user_repo.get_by_id(payment.recipient_user_id or payment.user_id)
    group_repo = PaymentGroupRepository(session)
    group = await group_repo.get_by_id(payment.group_id) if payment.group_id else None
    recipient_text = (
        f"{recipient.full_name} (@{recipient.username or 'нет'}), tg_id={recipient.tg_id}"
        if recipient else f"пользователь #{payment.recipient_user_id or payment.user_id}"
    )
    group_line = f"👥 Группа: {group.name}\n" if group else ""
    text = (
        f"💳 <b>Заявка #{payment.id}</b>\n\n"
        f"👤 Плательщик: {user_text}\n"
        f"🎯 Получатель: {recipient_text}\n"
        f"{group_line}"
        f"📋 Тариф: {payment.plan_title}\n"
        f"💰 Сумма: {payment.amount:g} {settings.PAYMENT_CURRENCY}\n"
        f"📅 Создана: {format_date(payment.created_at)}\n"
        f"📊 Статус: {payment.status}\n\n"
        "Подтвердить оплату или отклонить?"
    )

    try:
        if callback.message and callback.message.photo:
            await callback.message.delete()
            await callback.bot.send_message(
                callback.from_user.id,
                text,
                reply_markup=get_payment_approval_keyboard(payment.id, _admin_web_app_url()),
                parse_mode="HTML"
            )
        else:
            await callback.message.edit_text(
                text,
                reply_markup=get_payment_approval_keyboard(payment.id, _admin_web_app_url()),
                parse_mode="HTML"
            )
    except Exception as e:
        log.error(f"Error showing payment view: {e}")
        await callback.answer("❌ Ошибка при открытии заявки.", show_alert=True)
        return

    await callback.answer()


@router.callback_query(F.data.startswith("pay_approve:"))
async def admin_pay_approve(callback: CallbackQuery, session: AsyncSession):
    """Confirm a payment and activate/extend the subscription for the recipient."""
    _, payment_id = callback.data.split(":", 1)
    payment_id = int(payment_id)

    service = PaymentService(session)
    result = await service.confirm(payment_id, callback.from_user.id)
    if not result.ok:
        await callback.answer(f"❌ {result.message}", show_alert=True)
        return

    payment = result.payment
    payer = result.payer
    recipient = result.recipient
    expires_at = result.expires_at

    # Notify recipient
    if recipient and recipient.tg_id > 0:
        try:
            text = (
                f"✅ <b>Оплата подтверждена!</b>\n\n"
                f"Тариф: {payment.plan_title}\n"
                f"⏰ Подписка активна до: {format_expiry(expires_at)}\n\n"
                "Теперь вы можете пользоваться VPN."
            )
            if payer and payer.id != recipient.id:
                text = (
                    f"✅ <b>Оплата подтверждена!</b>\n\n"
                    f"За вас оплатил(а): {payer.full_name}\n"
                    f"Тариф: {payment.plan_title}\n"
                    f"⏰ Подписка активна до: {format_expiry(expires_at)}\n\n"
                    "Теперь вы можете пользоваться VPN."
                )
            await callback.bot.send_message(
                recipient.tg_id,
                text,
                reply_markup=_panel_keyboard(recipient.tg_id),
                parse_mode="HTML",
            )
        except Exception:
            pass

    # Notify payer if different
    if payer and recipient and payer.id != recipient.id and payer.tg_id > 0:
        try:
            await callback.bot.send_message(
                payer.tg_id,
                (
                    f"✅ <b>Оплата подтверждена!</b>\n\n"
                    f"Получатель: {recipient.full_name}\n"
                    f"Тариф: {payment.plan_title}\n"
                    f"⏰ Подписка активна до: {format_expiry(expires_at)}"
                ),
                reply_markup=_panel_keyboard(payer.tg_id),
                parse_mode="HTML",
            )
        except Exception:
            pass

    success_text = (
        f"{callback.message.text or ''}\n\n"
        f"✅ <b>Оплата подтверждена</b>. "
        f"Получатель: {recipient.full_name if recipient else '—'}. "
        f"Подписка активна до {format_expiry(expires_at)}."
    )

    try:
        if callback.message and callback.message.photo:
            await callback.message.delete()
            await callback.bot.send_message(
                callback.from_user.id,
                success_text,
                parse_mode="HTML"
            )
        else:
            await callback.message.edit_text(success_text, parse_mode="HTML")
    except Exception as e:
        log.error(f"Error updating admin message after payment confirm: {e}")

    await callback.answer("✅ Оплата подтверждена!")


@router.callback_query(F.data.startswith("pay_reject:"))
async def admin_pay_reject(callback: CallbackQuery, session: AsyncSession):
    """Reject a payment request."""
    _, payment_id = callback.data.split(":", 1)
    payment_id = int(payment_id)

    service = PaymentService(session)
    result = await service.reject(payment_id, callback.from_user.id, "Отклонено администратором")
    if not result.ok:
        await callback.answer(f"❌ {result.message}", show_alert=True)
        return

    payment = result.payment
    payer = result.payer

    if payer and payer.tg_id > 0:
        try:
            await callback.bot.send_message(
                payer.tg_id,
                f"❌ Ваш платёж на тариф {payment.plan_title} был отклонён администратором.\n"
                "Обратитесь в поддержку для уточнения деталей.",
                reply_markup=_panel_keyboard(payer.tg_id),
            )
        except Exception:
            pass

    reject_text = (
        f"{callback.message.text or ''}\n\n❌ <b>Оплата отклонена.</b>"
    )

    try:
        if callback.message and callback.message.photo:
            await callback.message.delete()
            await callback.bot.send_message(
                callback.from_user.id,
                reject_text,
                parse_mode="HTML"
            )
        else:
            await callback.message.edit_text(
                reject_text,
                parse_mode="HTML"
            )
    except Exception as e:
        log.error(f"Error updating admin message after payment reject: {e}")

    await callback.answer("✅ Оплата отклонена.")
    log.info(f"Admin {callback.from_user.id} rejected payment #{payment.id}")


@router.callback_query(F.data == "admin_import_clients")
async def admin_import_clients(callback: CallbackQuery, session: AsyncSession):
    """Import all clients from 3x-ui panel into the bot database."""
    user_repo = UserRepository(session)

    try:
        async with XUIClient() as xui:
            all_clients = await xui.get_all_clients()
            inbounds = await xui.get_inbound_list()
    except Exception as e:
        log.error(f"Error fetching clients for import: {e}")
        await callback.answer("❌ Не удалось получить клиентов из панели.", show_alert=True)
        return

    if not all_clients:
        await callback.message.edit_text(
            "📥 <b>Импорт клиентов 3x-ui</b>\n\nКлиенты не найдены.",
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[[
                    InlineKeyboardButton(text="◀️ Назад", callback_data="admin_back")
                ]]
            ),
            parse_mode="HTML"
        )
        await callback.answer()
        return

    # Build inbound lookup: id -> remark/protocol
    inbound_map = {}
    for inb in inbounds or []:
        inbound_map[inb.get("id")] = {
            "remark": inb.get("remark", "Без названия"),
            "protocol": inb.get("protocol", "Unknown"),
        }

    imported = 0
    updated = 0
    skipped = 0

    for client in all_clients:
        email = client.get("email")
        if not email:
            skipped += 1
            continue

        panel_id = client.get("id")
        inbound_ids = client.get("inboundIds") or []
        inbound_id = int(inbound_ids[0]) if inbound_ids else None
        enable = bool(client.get("enable"))
        expiry_ms = client.get("expiryTime") or 0
        expires_at = from_panel_ms(expiry_ms) if expiry_ms else None
        inbound_info = inbound_map.get(inbound_id) or {}
        protocol = inbound_info.get("protocol", "Unknown")

        # `tgId` is the only key that binds a 3x-ui client to a Telegram
        # account. Email is an internal 3x-ui identifier and is never used for
        # matching a client to a bot user.
        try:
            panel_tg_id = int(client.get("tgId") or 0)
        except (TypeError, ValueError):
            panel_tg_id = 0
        has_real_tg_id = panel_tg_id > 0
        synthetic_tg_id = -abs(int(panel_id)) if panel_id is not None else -1
        existing = None
        panel_record = (
            await user_repo.get_by_panel_client_id(int(panel_id))
            if panel_id is not None
            else None
        )
        # This lookup only migrates legacy panel-only records and prevents a
        # duplicate database email. It never identifies a Telegram account.
        email_record = await user_repo.get_by_email(email)
        if has_real_tg_id:
            existing = await user_repo.get_by_tg_id(panel_tg_id)
            # A previously imported panel-only record is promoted when the
            # administrator later adds a tgId in 3x-ui.
            if not existing and panel_record and panel_record.is_imported:
                existing = panel_record
            if not existing and email_record and email_record.is_imported:
                existing = email_record
        else:
            # Clients without tgId remain panel-only service records. They are
            # refreshed only by their panel client ID, never by email.
            existing = panel_record
            if not existing and email_record and email_record.is_imported:
                existing = email_record
        client_uuid = client.get("uuid")
        if not client_uuid or not str(client_uuid).strip():
            client_uuid = str(panel_id) if panel_id is not None else str(uuid.uuid4())

        if existing:
            # If an old panel-only row has the same email, discard it before
            # updating the real Telegram account to avoid the unique email
            # constraint. No Telegram identity is ever inferred from email.
            if has_real_tg_id:
                conflict = False
                for legacy in (panel_record, email_record):
                    if legacy and legacy.id != existing.id:
                        if legacy.is_imported:
                            await user_repo.delete_user(legacy.id)
                        else:
                            conflict = True
                if conflict:
                    skipped += 1
                    log.warning(
                        f"Skipped panel client {email}: its email belongs to "
                        "another real bot account"
                    )
                    continue
            # Refresh metadata of imported client
            await user_repo.update_imported(
                existing,
                email=email if has_real_tg_id else None,
                tg_id=panel_tg_id if has_real_tg_id else None,
                uuid=client_uuid,
                inbound_id=inbound_id,
                is_active=enable,
                subscription_expires_at=expires_at,
                panel_client_id=int(panel_id) if panel_id is not None else None,
                protocol=protocol,
                is_imported=not has_real_tg_id,
                is_approved=True if has_real_tg_id else None,
                trial_used=True if has_real_tg_id else None,
            )
            updated += 1
        else:
            await user_repo.create_imported(
                tg_id=panel_tg_id if has_real_tg_id else synthetic_tg_id,
                full_name=email,
                uuid=client_uuid,
                email=email,
                protocol=protocol,
                inbound_id=inbound_id,
                is_active=enable,
                subscription_expires_at=expires_at,
                panel_client_id=int(panel_id) if panel_id is not None else None,
                is_imported=not has_real_tg_id,
            )
            imported += 1

    await callback.message.edit_text(
        f"📥 <b>Импорт клиентов 3x-ui завершён</b>\n\n"
        f"Всего в панели: {len(all_clients)}\n"
        f"Добавлено в бот: {imported}\n"
        f"Обновлено: {updated}\n"
        f"Пропущено: {skipped}\n\n"
        "Клиенты с Telegram ID импортированы как активные пользователи: "
        "после команды /start они сразу увидят кнопку веб-панели. "
        "Клиенты без Telegram ID добавлены как служебные записи.",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[[
                InlineKeyboardButton(text="◀️ Назад", callback_data="admin_back")
            ]]
        ),
        parse_mode="HTML"
    )
    await callback.answer()
    log.info(
        f"Import clients: imported={imported}, updated={updated}, skipped={skipped}"
    )


