#!/usr/bin/env python3
"""
Sonora Music — Telegram Auth, Registration & OAuth Gateway (SonoraAuthBot v2.8.0)
Entrypoint and public compatibility facade.
"""

import asyncio
import os
import sys
from typing import Optional

import aiohttp
from aiohttp import web

from auth_otp import (
    GOOGLE_AUTH_PAGE_HTML,
    AuthSession,
    EmailOtpManager,
    EmailOtpSession,
    EmailService,
    SessionManager,
    email_otp_manager,
    email_service,
    session_manager,
)
from bot_handlers import (
    BOT_START_TIME,
    download_telegram_avatar,
    format_downloads_menu,
    format_features_card,
    format_help_card,
    format_new_registration_card,
    format_registered_welcome,
    format_stats_card,
    format_status_card,
    get_apk_variants_keyboard,
    get_back_keyboard,
    get_bot_commands_list,
    get_download_keyboard,
    get_guest_keyboard,
    get_profile_keyboard,
    get_stats_keyboard,
    get_status_keyboard,
    get_uptime_string,
    get_user_keyboard,
    user_feedback_state,
    user_last_menu,
)
import bot_handlers as _bot_handlers
import http_api as _http_api
from config_kv import (
    ADMIN_ID,
    AVATARS_DIR,
    BASE_DIR,
    BOT_TOKEN,
    BOT_USERNAME,
    CUSTOM_TELEGRAM_MAX_FILE_BYTES,
    DATA_DIR,
    DEFAULT_SONORA_SITE_URL,
    DOWNLOADS_DIR,
    EMAIL_CONFIG_PATH,
    GITHUB_RELEASE_BASE_URL,
    GUEST_IDENTIFIERS,
    HTTP_PORT,
    LIBRARIES_DIR,
    LOCKOUT_SECONDS,
    MAX_ATTEMPTS_PER_SESSION,
    MAX_STORED_SESSIONS,
    ONLINE_WINDOW_SECONDS,
    OTP_TTL_SECONDS,
    RELEASE_ASSETS,
    REPORTS_ATTACHMENTS_DIR,
    REPORTS_DB_PATH,
    SONORA_CF_WORKER_URL,
    SONORA_SITE_URL,
    SONORA_SYNC_SECRET,
    STANDARD_TELEGRAM_MAX_FILE_BYTES,
    USERS_DB_PATH,
    CloudflareKVClient,
    _format_msk_time,
    _parse_iso_ts,
    _pick_earliest_iso,
    _pick_latest_iso,
    _utcnow_iso,
    cf_kv_client,
    ensure_download_file,
    find_download_file,
    get_downloads_dir,
    get_kv_worker_base_urls,
    get_public_base_url,
    get_release_asset_size,
    get_release_asset_url,
    get_site_url,
    get_telegram_upload_limit_bytes,
    has_custom_telegram_api_server,
    is_guest_identifier,
    logger,
    require_bot_token,
    resolve_release_asset,
    resolve_site_url,
)
from http_api import CloudflareTunnelManager, cors_middleware, tunnel_manager
from reports import (
    ReportsManager,
    parse_adm_del_callback,
    parse_adm_list_callback,
    parse_adm_st_callback,
    parse_adm_view_callback,
    reports_manager,
)
from users_stats import UserManager, user_manager

# Global active bot reference (mutated by runtime & tests)
active_bot_instance = None


async def send_telegram_login_alert(
    tg_id: int,
    handle: str,
    device: Optional[str] = None,
    client_time: Optional[str] = None,
):
    return await _bot_handlers.send_telegram_login_alert(
        tg_id,
        handle,
        device=device,
        client_time=client_time,
        bot_instance=active_bot_instance,
    )


def register_bot_handlers(dp, bot) -> dict:
    return _bot_handlers.register_bot_handlers(dp, bot, runtime=sys.modules[__name__])


def create_http_app() -> web.Application:
    return _http_api.create_http_app(runtime=sys.modules[__name__])


def build_telegram_bot(token: Optional[str] = None, proxy: Optional[str] = None):
    """Creates an aiogram Bot with proper AiohttpSession API server & upload timeout."""
    resolved_token = require_bot_token(token if token is not None else (BOT_TOKEN or None))

    from aiogram import Bot
    from aiogram.client.default import DefaultBotProperties
    from aiogram.client.session.aiohttp import AiohttpSession
    from aiogram.client.telegram import PRODUCTION, TelegramAPIServer

    resolved_proxy = (
        proxy
        if proxy is not None
        else (os.getenv("HTTPS_PROXY") or os.getenv("HTTP_PROXY") or os.getenv("TELEGRAM_PROXY") or None)
    )
    if has_custom_telegram_api_server():
        custom_server = os.getenv("TELEGRAM_API_SERVER", "").strip().rstrip("/")
        api_server = TelegramAPIServer.from_base(custom_server)
    else:
        api_server = PRODUCTION

    session = AiohttpSession(proxy=resolved_proxy, api=api_server, timeout=180.0)
    return Bot(
        token=resolved_token,
        session=session,
        default=DefaultBotProperties(parse_mode="HTML"),
    )


async def run_telegram_bot():
    """Runs aiogram 3.7+ bot with graceful reconnect loop and fail-fast token validation."""
    global active_bot_instance
    from aiogram import Dispatcher

    bot = build_telegram_bot(BOT_TOKEN or None)
    active_bot_instance = bot
    dp = Dispatcher()
    register_bot_handlers(dp, bot)

    try:
        await bot.set_my_commands(get_bot_commands_list())
        logger.info("✓ Официальное меню команд Telegram успешно зарегистрировано.")
    except Exception as e:
        logger.warning(f"Не удалось установить команды бота: {e}")

    logger.info(f"Запуск Telegram-бота @{BOT_USERNAME} через Polling...")
    reconnect_delay = 3
    while True:
        try:
            await dp.start_polling(bot, handle_signals=False)
            logger.warning("Polling сессия завершилась, перезапуск через 2 сек...")
            await asyncio.sleep(2)
        except Exception as e:
            logger.error(f"Ошибка polling: {e}. Повтор через {reconnect_delay}с...")
            await asyncio.sleep(reconnect_delay)
            reconnect_delay = min(reconnect_delay * 1.5, 30)


async def main():
    require_bot_token(BOT_TOKEN or None)

    logger.info("=" * 60)
    logger.info("  SONORA MUSIC — TELEGRAM AUTH BOT & OAUTH GATEWAY 2.8.0")
    logger.info("=" * 60)

    asyncio.create_task(session_manager.background_janitor())

    async def kv_sync_loop():
        first_run = True
        while True:
            try:
                stats = await user_manager.sync_with_kv(run_migration=first_run)
                first_run = False
                logger.info(
                    f"Cloudflare KV sync OK: total={stats.get('total_users')} "
                    f"(bot={stats.get('telegram_bot_users')}, app={stats.get('app_users')})"
                )
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.debug(f"KV sync loop error: {e}")
            await asyncio.sleep(300)

    asyncio.create_task(kv_sync_loop())

    async def keepalive_pinger():
        await asyncio.sleep(30)
        while True:
            try:
                pub_url = os.getenv("RENDER_EXTERNAL_URL") or os.getenv("PUBLIC_URL") or "https://sonora-bot.onrender.com"
                if not pub_url.startswith("http"):
                    pub_url = f"https://{pub_url}"
                async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as sess:
                    async with sess.get(f"{pub_url.rstrip('/')}/health") as r:
                        logger.debug(f"Keep-alive ping: {r.status}")
            except Exception as e:
                logger.debug(f"Keep-alive ping error: {e}")
            await asyncio.sleep(300)

    asyncio.create_task(keepalive_pinger())
    asyncio.create_task(tunnel_manager.start())

    app = create_http_app()
    runner = web.AppRunner(app)
    await runner.setup()

    global HTTP_PORT
    bound = False
    env_port_set = bool(os.getenv("PORT") or os.getenv("SONORA_AUTH_PORT"))
    candidate_ports = [HTTP_PORT] if env_port_set else [HTTP_PORT, 8089, 8090, 8091]
    for port in candidate_ports:
        try:
            site = web.TCPSite(runner, "0.0.0.0", port)
            await site.start()
            HTTP_PORT = port
            bound = True
            break
        except OSError:
            continue

    if not bound:
        logger.error("Не удалось занять локальный HTTP порт.")
        return

    logger.info(f"✓ HTTP API Сервис верификации активен на: http://127.0.0.1:{HTTP_PORT}")
    logger.info("  - GET  /health")
    logger.info("  - GET  /api/check-user?handle=...")
    logger.info("  - POST /api/request-otp")
    logger.info("  - POST /api/verify-otp")
    logger.info("  - GET  /api/avatar/{handle}")
    logger.info("  - GET  /auth/google (Google Web Auth Portal)")
    logger.info(f"  - GET  /downloads/ (Папка: {DOWNLOADS_DIR})")

    await run_telegram_bot()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        logger.info("Сервис остановлен.")
