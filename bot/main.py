"""Main entry point for the VPN bot."""

import asyncio
import sys
from datetime import datetime, timedelta

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from sqlalchemy import delete

from core.config import settings
from core.logger import log
from database.database import init_db, async_session_maker
from database.models import AppLinkSession
from bot.middlewares.auth import DatabaseMiddleware
from bot.handlers import user, admin
from services.subscription_service import SubscriptionService
from services.expiry_notifier import send_expiry_reminders


async def start_web_server():
    """Start the FastAPI web interface alongside the bot."""
    try:
        import uvicorn
        from web.app import app as web_app

        config = uvicorn.Config(
            web_app,
            host=settings.WEB_HOST,
            port=settings.WEB_PORT,
            log_level="info",
            access_log=False,
        )
        server = uvicorn.Server(config)
        log.info(
            f"Web interface starting on {settings.WEB_HOST}:{settings.WEB_PORT}"
        )
        await server.serve()
    except asyncio.CancelledError:
        raise
    except Exception as e:
        log.error(f"Web interface failed to start: {e}")


async def sync_inbounds_once():
    """Align bot inbound settings with the panel before/while serving users."""
    try:
        async with async_session_maker() as session:
            service = SubscriptionService(session)
            added, removed = await service.sync_active_inbounds()
            if added or removed:
                log.info(
                    f"Inbounds synced on startup: added={added}, removed={removed}"
                )
    except Exception as e:
        log.error(f"Inbound sync failed (non-fatal): {e}")


async def configure_miniapp_menu_button(bot: Bot):
    """Set the native blue Telegram menu button for every private chat."""
    from aiogram.types import MenuButtonWebApp, WebAppInfo

    url = f"{settings.WEB_PUBLIC_URL.rstrip('/')}/miniapp"
    try:
        await bot.set_chat_menu_button(
            menu_button=MenuButtonWebApp(
                text="▣ Веб-панель",
                web_app=WebAppInfo(url=url),
            )
        )
        log.info("Telegram Mini App menu button configured")
    except Exception as e:
        # A failed cosmetic/menu setup must never stop the bot itself.
        log.error(f"Could not configure Telegram menu button: {e}")


async def expiry_check_loop(bot: Bot):
    """Background task: disable expired subscriptions and reconcile panel state."""
    interval = settings.EXPIRY_CHECK_INTERVAL_MINUTES * 60
    if interval <= 0:
        log.info("Periodic maintenance check disabled (interval <= 0)")
        return

    log.info(f"Periodic maintenance started (every {settings.EXPIRY_CHECK_INTERVAL_MINUTES} min)")
    while True:
        try:
            await asyncio.sleep(interval)
            async with async_session_maker() as session:
                service = SubscriptionService(session)

                # Keep inbound list in sync with the panel (stale IDs break
                # client creation with "record not found").
                try:
                    added, removed = await service.sync_active_inbounds()
                    if added or removed:
                        log.info(
                            f"Active inbounds synced: added={added}, removed={removed}"
                        )
                except Exception as e:
                    log.error(f"Inbound sync failed: {e}")

                # Drop expired Android app hand-off sessions.
                try:
                    await session.execute(
                        delete(AppLinkSession).where(
                            AppLinkSession.expires_at < datetime.utcnow()
                        )
                    )
                    await session.commit()
                except Exception as e:
                    log.error(f"App-link session cleanup failed: {e}")

                # Sync subscription expiry/status from 3x-ui for linked users.
                try:
                    updated_subs, checked_subs = await service.sync_panel_subscriptions()
                    if updated_subs:
                        log.info(f"Panel subscription sync: updated={updated_subs}, checked={checked_subs}")
                except Exception as e:
                    log.error(f"Panel subscription sync failed: {e}")

                expired = []
                if settings.AUTO_DISABLE_EXPIRED:
                    expired = await service.deactivate_expired()
                else:
                    # still reconcile clients deleted directly in 3x-ui panel
                    try:
                        removed = await service.sync_deleted_panel_clients()
                        if removed:
                            log.info(f"Removed {len(removed)} bot users deleted from 3x-ui panel")
                    except Exception as e:
                        log.error(f"Panel clients reconciliation failed: {e}")

                if expired:
                    for user in expired:
                        try:
                            await bot.send_message(
                                user.tg_id,
                                "⚠️ Срок вашей подписки истёк. Доступ к VPN ограничен.\n"
                                "Обратитесь к администратору для продления.",
                                reply_markup=admin._panel_keyboard(user.tg_id),
                            )
                        except Exception:
                            pass
                    log.info(f"Disabled {len(expired)} expired subscriptions")

                try:
                    reminders = await send_expiry_reminders(bot, session)
                    if reminders:
                        log.info(f"Sent {reminders} expiry reminders")
                except Exception as e:
                    log.error(f"Expiry reminder check failed: {e}")
        except asyncio.CancelledError:
            break
        except Exception as e:
            log.error(f"Maintenance check loop error: {e}")
            await asyncio.sleep(60)


async def main():
    """Initialize and start the bot."""
    log.info("Starting VPN bot...")
    
    # Initialize database
    try:
        await init_db()
    except Exception as e:
        log.error(f"Failed to initialize database: {e}")
        sys.exit(1)
    
    # Initialize bot and dispatcher
    bot = Bot(
        token=settings.BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML)
    )
    
    dp = Dispatcher()
    
    # Register middlewares
    dp.message.middleware(DatabaseMiddleware(async_session_maker))
    dp.callback_query.middleware(DatabaseMiddleware(async_session_maker))
    
    # Register routers
    dp.include_router(user.router)
    dp.include_router(admin.router)
    
    # Start background expiry checker
    asyncio.create_task(expiry_check_loop(bot))

    # Align inbound settings with 3x-ui panel (removes deleted inbounds)
    asyncio.create_task(sync_inbounds_once())

    # The blue button next to the chat input is a permanent Mini App entry.
    # Role routing happens server-side after Telegram initData verification.
    await configure_miniapp_menu_button(bot)
    
    # Start web interface
    asyncio.create_task(start_web_server())
    
    log.info("Bot initialized successfully")
    
    # Start polling
    try:
        log.info("Starting polling...")
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    except Exception as e:
        log.error(f"Error during polling: {e}")
    finally:
        await bot.session.close()
        log.info("Bot stopped")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log.info("Bot stopped by user")
    except Exception as e:
        log.error(f"Unexpected error: {e}")
        sys.exit(1)
