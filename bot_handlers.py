"""Telegram Bot (aiogram 3.7+) formatters, keyboards, media helpers, and handlers."""

import html
import os
import re
import secrets
from datetime import datetime, timedelta, timezone
from typing import Dict, Optional, Tuple

import config_kv as _config_kv
from config_kv import (
    ADMIN_ID,
    AVATARS_DIR,
    BOT_USERNAME,
    DOWNLOADS_DIR,
    GITHUB_RELEASE_BASE_URL,
    HTTP_PORT,
    SONORA_SITE_URL,
    _parse_iso_ts,
    ensure_download_file,
    find_download_file,
    get_release_asset_size,
    get_release_asset_url,
    get_site_url,
    get_telegram_upload_limit_bytes,
    has_custom_telegram_api_server,
    logger,
    resolve_release_asset,
    resolve_site_url,
)
from reports import (
    build_author_tg_url,
    parse_adm_del_callback,
    parse_adm_list_callback,
    parse_adm_st_callback,
    parse_adm_view_callback,
)

try:
    from aiogram.types import FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup
except ImportError:
    InlineKeyboardMarkup = None
    InlineKeyboardButton = None
    FSInputFile = None

BOT_START_TIME = datetime.now(timezone.utc)
user_last_menu: Dict[int, int] = {}
user_feedback_state: Dict[int, dict] = {}


def get_uptime_string() -> str:
    delta = datetime.now(timezone.utc) - BOT_START_TIME
    hours, remainder = divmod(int(delta.total_seconds()), 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours}ч {minutes}м {seconds}с"


async def download_telegram_avatar(bot, user_id: int, avatars_dir: Optional[str] = None) -> Optional[str]:
    """Downloads user's Telegram profile photo and saves it to avatars/{user_id}.jpg."""
    target_dir = avatars_dir or AVATARS_DIR
    try:
        photos = await bot.get_user_profile_photos(user_id=user_id, limit=1)
        if photos.total_count > 0 and len(photos.photos) > 0:
            photo = photos.photos[0][-1]
            file_info = await bot.get_file(photo.file_id)
            save_name = f"{user_id}.jpg"
            dest_path = os.path.join(target_dir, save_name)
            await bot.download_file(file_info.file_path, destination=dest_path)
            logger.info(f"Downloaded Telegram avatar for user {user_id} -> {dest_path}")
            return save_name
    except Exception as e:
        logger.warning(f"Could not download Telegram avatar for {user_id}: {e}")
    return None


async def send_telegram_login_alert(
    tg_id: int,
    handle: str,
    device: Optional[str] = None,
    client_time: Optional[str] = None,
    bot_instance=None,
):
    """Sends a security notification into user's Telegram chat upon successful Sonora entry."""
    try:
        if not bot_instance:
            return
        dev_str = (device or "").strip()
        dev_lower = dev_str.lower()
        if any(k in dev_lower for k in ("android", "смартфон", "телефон", "mobile")):
            device_title, device_icon = "Sonora Music (Android)", "📱"
            device_label = dev_str or "Android (Смартфон)"
        elif any(k in dev_lower for k in ("ios", "iphone", "ipad")):
            device_title, device_icon = "Sonora Music (iOS)", "📱"
            device_label = dev_str or "iOS (iPhone)"
        elif "windows" in dev_lower:
            device_title, device_icon = "Sonora Music Desktop", "💻"
            device_label = dev_str or "Windows Desktop (x64)"
        elif "linux" in dev_lower:
            device_title, device_icon = "Sonora Music Desktop", "💻"
            device_label = dev_str or "Linux Desktop"
        elif any(k in dev_lower for k in ("mac", "darwin")):
            device_title, device_icon = "Sonora Music Desktop", "💻"
            device_label = dev_str or "macOS Desktop"
        elif dev_str:
            device_title = "Sonora Music"
            device_icon = "📱" if any(k in dev_lower for k in ("phone", "mobile")) else "💻"
            device_label = dev_str
        else:
            device_title, device_icon = "Sonora Music Desktop", "💻"
            device_label = "Windows Desktop (x64)"

        msk_now = datetime.now(timezone(timedelta(hours=3)))
        time_formatted = msk_now.strftime("%H:%M:%S (%d.%m.%Y)")
        profile_display = f"@{handle}" if (not handle.startswith("@") and "@" not in handle) else handle

        text = (
            f"🔐 <b>Успешный вход в {device_title}!</b>\n\n"
            f"Выполнен вход в профиль: <b>{profile_display}</b>\n"
            f"{device_icon} Устройство: {device_label}\n"
            f"🕒 Время: <code>{time_formatted}</code> (МСК)\n\n"
            "<i>Если это были не вы, немедленно свяжитесь с поддержкой.</i>"
        )
        await bot_instance.send_message(tg_id, text, parse_mode="HTML")
        logger.info(f"✓ Security login alert sent to {tg_id} ({device_title}, {device_label})")
    except Exception as e:
        logger.warning(f"Could not send login alert to {tg_id}: {e}")


def _format_msk_time(iso_str: Optional[str] = None) -> str:
    msk_tz = timezone(timedelta(hours=3))
    ts = _parse_iso_ts(iso_str)
    dt = datetime.fromtimestamp(ts, tz=msk_tz) if ts > 0 else datetime.now(msk_tz)
    return dt.strftime("%H:%M:%S (%d.%m.%Y)")


def _format_account_badge(handle: str, telegram_id: Optional[int] = None) -> Tuple[str, str]:
    clean_handle = str(handle or "").lstrip("@").strip()
    if clean_handle and (telegram_id is None or clean_handle != str(telegram_id)) and clean_handle != "user":
        esc = html.escape(clean_handle)
        return f"<b>@{esc}</b>", f"@{esc}"
    if telegram_id:
        return f"<b>ID: <code>{telegram_id}</code></b>", str(telegram_id)
    return "<b>Пользователь</b>", "Ваш Telegram ID"


def format_registered_welcome(
    first_name: str,
    handle: str,
    code: str,
    remaining_sec: int,
    telegram_id: Optional[int] = None,
) -> str:
    esc_name = html.escape(str(first_name or "Пользователь"))
    badge_html, login_hint = _format_account_badge(handle, telegram_id)
    return (
        f"🎧 <b>С возвращением в Sonora Music, {esc_name}!</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━━\n"
        f"👤 Аккаунт: {badge_html} <i>(Зарегистрирован ✓)</i>\n"
        f"🟢 Статус: <b>Hi-Fi Без рекламы • 18 платформ</b>\n\n"
        f"🔑 <b>Ваш код подтверждения для входа в плеер:</b>\n"
        f"👉 <code>{code}</code> 👈  <i>(нажмите на код для копирования)</i>\n\n"
        f"⏱️ <b>Код действителен {remaining_sec // 60} минут.</b>\n"
        f"Вставьте его в поле «Вход через Telegram» в плеере Sonora (логин: <code>{html.escape(login_hint)}</code>).\n\n"
        f"🔒 <i>Никогда и никому не сообщайте этот код.</i>"
    )


def format_new_registration_card(
    first_name: str,
    handle: str,
    code: str,
    remaining_sec: int,
    telegram_id: Optional[int] = None,
) -> str:
    esc_name = html.escape(str(first_name or "Пользователь"))
    badge_html, login_hint = _format_account_badge(handle, telegram_id)
    return (
        f"🎉 <b>Поздравляем с регистрацией в Sonora Music!</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━━\n"
        f"👤 Профиль создан: <b>{esc_name}</b> ({badge_html})\n"
        f"🟢 Доступ: <b>Активирован (18 музыкальных платформ)</b>\n"
        f"🛡️ Защита: <b>Привязан к вашему Telegram ID</b>\n\n"
        f"🔑 <b>Ваш код для первого входа в приложение:</b>\n"
        f"👉 <code>{code}</code> 👈  <i>(нажмите на код для копирования)</i>\n\n"
        f"⏱️ <b>Код действителен {remaining_sec // 60} минут.</b>\n"
        f"Откройте Sonora, выберите «Вход через Telegram», введите <code>{html.escape(login_hint)}</code> и вставьте код."
    )


def format_downloads_menu() -> str:
    return (
        "💿 <b>Официальные установщики Sonora Music v3.0.0 Obsidian Architecture:</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "✨ <b>Новинки v3.0.0:</b>\n"
        "• Плавная аудио-реактивность и танцы маскота, ускоренная параллельная «Моя волна», обновлённые клиенты YouTube/Innertube и надёжное восстановление потоков, светлая тема.\n"
        "• 🤖 <b>Живой маскот:</b> 12 танцев (Rampage, Renegade, Get Sturdy, Wednesday, Apple Dance, Moonwalk/Breakdance и апгрейд старых), подбор под трек, одежда, кроссовки, глаза и ауры\n"
        "• 📱 <b>Мобильный плеер:</b> починена шапка, вкладки «Обложка/Винил/Текст/Очередь» и безопасная парковка маскота\n"
        "• 📊 <b>Облачная статистика и синк:</b> единая база пользователей через Cloudflare KV и починенное автообновление\n"
        "• 🎨 <b>Студия кастомизации:</b> все настройки маскота, Aura Glow, живые фоны и виниловый диск\n"
        "• 🎛️ <b>DSP-студия:</b> 10-полосный EQ, Bass Boost, пространственный звук\n\n"
        "Доступны официальные дистрибутивы приложения:\n\n"
        "📱 <b>Android (APK):</b>\n"
        "• <b>ARMv7 (armeabi-v7a, 46.6 МБ):</b> отправляется прямо в чат Telegram (подходит для 32/64-битных устройств).\n"
        "• <b>ARM64 (49.3 МБ)</b> и <b>Universal APK (139.1 МБ):</b> прямая загрузка с GitHub Releases.\n"
        "💻 <b>Windows (Setup.exe, 30.6 МБ):</b>\n"
        "• Полноценный установщик в 1 клик с ярлыком на рабочем столе (отправляется и в чат, и по ссылке).\n\n"
        "<i>Нажмите на кнопку нужной системы для моментальной загрузки по прямой ссылке или отправки в чат:</i>"
    )


def format_stats_card(stats: dict, uptime_str: str) -> str:
    total = int(stats.get("total_users", 0))
    tg_bot = int(stats.get("telegram_bot_users", 0))
    app_users = int(stats.get("app_users", 0))
    both_users = int(stats.get("both_bot_and_app_users", 0))

    bd = stats.get("breakdown") or {}
    email_cnt = int(bd.get("email", 0))
    google_cnt = int(bd.get("google", 0))
    tg_auth_cnt = int(bd.get("telegram", 0))
    apple_cnt = int(bd.get("apple", 0))
    cs_cnt = int(bd.get("cloud_sync", 0))

    act = stats.get("activity") or {}
    online_now = int(act.get("online_now", 0))
    active_24h = int(act.get("active_24h", 0))
    active_7d = int(act.get("active_7d", 0))
    active_30d = int(act.get("active_30d", 0))

    st = stats.get("storage") or {}
    kv_ok = bool(st.get("kv_connected"))
    kv_badge = "🟢 Cloudflare KV подключён" if kv_ok else "🟡 Локальный кэш (резерв)"
    kv_keys = int(st.get("kv_users_count", 0))
    local_cache = int(st.get("local_cache_count", 0))
    migrated = int(st.get("migrated_legacy_count", 0))
    updated_msk = _format_msk_time(stats.get("updated_at"))

    lines = [
        "📈 <b>Живая статистика пользователей Sonora Music</b>",
        "━━━━━━━━━━━━━━━━━━━━━━",
        f"👥 <b>Всего уникальных пользователей:</b> <b>{total}</b>",
        f"🤖 <b>Пользователи TG-бота:</b> <b>{tg_bot}</b>",
        f"📱 <b>Аккаунты приложения:</b> <b>{app_users}</b>",
        f"🔗 <b>Используют и бот, и приложение:</b> <b>{both_users}</b>",
        "",
        "🧩 <b>Источники и авторизация (пересекаются при привязке):</b>",
        f"• 📧 Email: <b>{email_cnt}</b>",
        f"• 🌐 Google: <b>{google_cnt}</b>",
        f"• ✈️ Telegram: <b>{tg_auth_cnt}</b>",
        f"• ☁️ Cloud Sync: <b>{cs_cnt}</b>",
    ]
    if apple_cnt > 0:
        lines.append(f"• 🍎 Apple ID: <b>{apple_cnt}</b>")
    lines.extend([
        "",
        "⚡ <b>Онлайн и активность:</b>",
        f"• 🟢 Онлайн (≤15 мин): <b>{online_now}</b>",
        f"• 🕒 Активные за 24ч: <b>{active_24h}</b>",
        f"• 📅 Активные за 7д: <b>{active_7d}</b>  |  за 30д: <b>{active_30d}</b>",
        "",
        "🗄️ <b>Хранилище:</b>",
        f"• Статус: <b>{kv_badge}</b>",
        f"• Записей в KV: <b>{kv_keys}</b>  |  Локальный кэш: <b>{local_cache}</b>",
    ])
    if migrated > 0:
        lines.append(f"• 🔄 Подхвачено ключей из Cloud Sync: <b>{migrated}</b>")
    lines.extend([
        f"• ⏱️ Аптайм бота: <code>{uptime_str}</code>",
        f"• 🕒 Обновлено: <code>{updated_msk}</code> (МСК)",
    ])
    return "\n".join(lines)


def format_status_card(users_count: int, uptime_str: str, stats: Optional[dict] = None) -> str:
    if stats and isinstance(stats, dict):
        total = int(stats.get("total_users", users_count))
        tg_bot = int(stats.get("telegram_bot_users", 0))
        app_users = int(stats.get("app_users", 0))
        bd = stats.get("breakdown") or {}
        act = stats.get("activity") or {}
        st = stats.get("storage") or {}
        kv_badge = "🟢 Подключён" if st.get("kv_connected") else "🟡 Локальный кэш"
        updated_msk = _format_msk_time(stats.get("updated_at"))
        users_block = (
            f"👥 <b>Всего уникальных пользователей:</b> <b>{total}</b>\n"
            f"• 🤖 TG-бот: <b>{tg_bot}</b> | 📱 Приложение: <b>{app_users}</b>\n"
            f"• Источники: Email <b>{int(bd.get('email', 0))}</b> • Google <b>{int(bd.get('google', 0))}</b> • TG <b>{int(bd.get('telegram', 0))}</b> • Cloud Sync <b>{int(bd.get('cloud_sync', 0))}</b>\n"
            f"• ⚡ Онлайн: <b>{int(act.get('online_now', 0))}</b> | За 24ч: <b>{int(act.get('active_24h', 0))}</b> | За 7д: <b>{int(act.get('active_7d', 0))}</b>\n"
            f"🗄️ <b>Cloudflare KV:</b> {kv_badge} • Обновлено: <code>{updated_msk}</code> (МСК)"
        )
    else:
        users_block = f"👥 <b>База слушателей:</b> {users_count} зарегистрированных пользователей"

    return (
        "📊 <b>Статус инфраструктуры Sonora Music</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        f"🟢 <b>REST API Шлюз:</b> Онлайн <code>(порт {HTTP_PORT})</code>\n"
        f"🟢 <b>Telegram Bot:</b> Активен (@{BOT_USERNAME})\n"
        "🟢 <b>Сервис OTP-кодов:</b> Работает (10 мин TTL, защита от перебора)\n"
        "🟢 <b>Синхронное караоке LRCLIB:</b> Доступно (100% аптайм)\n"
        "🟢 <b>Аудиодвижок libmpv & DSP:</b> Активен (10-полосный EQ + Bass Boost)\n\n"
        "🌐 <b>Музыкальные платформы (18 из 18 онлайн):</b>\n"
        "• YouTube Music • SoundCloud • Deezer • Яндекс Музыка\n"
        "• Bandcamp • PromoDJ • Mixcloud • Apple Music • Spotify\n\n"
        f"{users_block}\n"
        f"⏱️ <b>Время непрерывной работы:</b> {uptime_str}\n"
        "📦 <b>Версия релиза:</b> v3.0.0 Obsidian Architecture"
    )


def format_features_card() -> str:
    return (
        "✨ <b>Возможности Sonora Music v3.0.0:</b>\n"
        "• 🎧 <b>Глобальный мини-плеер и экспорт .mp3:</b> управление треком внизу каждого экрана (кроме Настроек) и сохранение музыки в реальный MP3.\n"
        "• ⚡ <b>Обновление v3.0.0:</b> живая аудио-реактивность и плавные танцы маскота, параллельная «Моя волна», обновлённые клиенты YouTube/Innertube и светлая тема.\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "1. 🎨 <b>Студия кастомизации & новые темы:</b>\n"
        "   Полный контроль над стилем: 8 цветовых акцентов (Aura Glow), адаптивные палитры, темный монохром и OLED режим.\n\n"
        "2. 🌌 <b>Живые фоны & виниловый диск:</b>\n"
        "   14 видов анимированных сцен (Obsidian Lava, Неоновый дождь, Cyber Dot Matrix, Аврора) и фотообои.\n\n"
        "3. 📱 <b>Полный паритет ПК и Смартфонов:</b>\n"
        "   Идеальная адаптация под любые экраны: от компактных смартфонов (360×800) до широких мониторов (4K).\n\n"
        "4. 🌐 <b>18 музыкальных платформ:</b>\n"
        "   YouTube Music, SoundCloud, Deezer, Яндекс, Bandcamp, PromoDJ, Mixcloud и др. Слушайте миллионы треков без подписок.\n\n"
        "5. 🎛️ <b>Студийный DSP процессор:</b>\n"
        "   10-полосный эквалайзер, виниловый шум 33⅓, сатуратор, глубокий Bass Boost (+0..+30 dB), Slowed+Reverb.\n\n"
        "6. 🎙️ <b>Синхронные тексты караоке (LRC):</b>\n"
        "   Построчный кинетический текст песен в реальном времени с поддержкой кастомных текстов и перевода.\n\n"
        "7. 🎬 <b>Сцена Obsidian Stage & Zen Mode:</b>\n"
        "   Анимированные обложки, виниловый проигрыватель, Aura Glow сияние и режим полного погружения.\n\n"
        "8. 🐝 <b>Секретная пасхалка «Кто пчёлок уважает» 🐝✨:</b>\n"
        "   Плавный полёт очаровательных пчёлок с золотой пыльцой и тёплой медовой темой (#100E08)!\n\n"
        "9. 🔐 <b>Мгновенная авторизация:</b>\n"
        "   Вход в 1 клик через Telegram OTP или Google без сложных паролей."
    )


def format_help_card() -> str:
    return (
        "❓ <b>Как войти в Sonora через Telegram:</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "1️⃣ <b>Регистрация:</b> Если вы новый пользователь, нажмите кнопку <b>«Зарегистрироваться в Sonora»</b> (аккаунт создастся в 1 клик).\n\n"
        "2️⃣ <b>Код авторизации:</b> Скопируйте 6-значный код из сообщения бота (просто нажмите на него).\n\n"
        "3️⃣ <b>Откройте Sonora:</b> В приложении выберите «Вход через Telegram», укажите ваш <code>@username</code> и вставьте 6-значный код.\n\n"
        "4️⃣ <b>Готово!</b> Вы мгновенно вошли, ваша персональная медиатека синхронизирована, а аватарка из Telegram появится в профиле плеера."
    )


def _admin_menu_rows(is_admin: bool = False, user_id: Optional[int] = None) -> list:
    if user_id is not None and user_id == ADMIN_ID:
        is_admin = True
    if not is_admin:
        return []
    return [
        [InlineKeyboardButton(text="🐞 Баги и отчеты", callback_data="adm_list_0_all")],
        [InlineKeyboardButton(text="🔐 Панель администратора", callback_data="admin_panel")],
    ]


def get_guest_keyboard(is_admin: bool = False, user_id: Optional[int] = None) -> InlineKeyboardMarkup:
    rows = _admin_menu_rows(is_admin, user_id)
    rows.extend([
        [InlineKeyboardButton(text="🚀 Зарегистрироваться в Sonora", callback_data="do_register")],
        [
            InlineKeyboardButton(text="📦 Скачать Sonora", callback_data="dl_menu"),
            InlineKeyboardButton(text="✨ Возможности", callback_data="features_menu"),
        ],
        [
            InlineKeyboardButton(text="💬 Обратная связь", callback_data="feedback_start"),
            InlineKeyboardButton(text="🛡️ Конфиденциальность", callback_data="privacy_menu"),
        ],
        [
            InlineKeyboardButton(text="📊 Статус серверов", callback_data="status_menu"),
            InlineKeyboardButton(text="❓ Как войти?", callback_data="help_login"),
        ],
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def get_user_keyboard(is_admin: bool = False, user_id: Optional[int] = None) -> InlineKeyboardMarkup:
    rows = _admin_menu_rows(is_admin, user_id)
    rows.extend([
        [
            InlineKeyboardButton(text="🔄 Запросить новый код", callback_data="refresh_code"),
            InlineKeyboardButton(text="👤 Мой профиль", callback_data="my_profile"),
        ],
        [
            InlineKeyboardButton(text="📦 Скачать Sonora", callback_data="dl_menu"),
            InlineKeyboardButton(text="✨ Возможности", callback_data="features_menu"),
        ],
        [
            InlineKeyboardButton(text="💬 Обратная связь", callback_data="feedback_start"),
            InlineKeyboardButton(text="🛡️ Конфиденциальность", callback_data="privacy_menu"),
        ],
        [
            InlineKeyboardButton(text="📊 Статус серверов", callback_data="status_menu"),
            InlineKeyboardButton(text="❓ Как войти?", callback_data="help_login"),
        ],
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def get_apk_variants_keyboard(
    include_armv7_chat: bool = False,
    include_armv7_url: bool = False,
) -> InlineKeyboardMarkup:
    arm64_url = get_release_asset_url("Sonora-v3.0.0-Android-arm64-v8a.apk") or (
        f"{GITHUB_RELEASE_BASE_URL}/Sonora-v3.0.0-Android-arm64-v8a.apk"
    )
    armv7_url = get_release_asset_url("Sonora-v3.0.0-Android-armeabi-v7a.apk") or (
        f"{GITHUB_RELEASE_BASE_URL}/Sonora-v3.0.0-Android-armeabi-v7a.apk"
    )
    universal_url = get_release_asset_url("Sonora-v3.0.0-Android.apk") or (
        f"{GITHUB_RELEASE_BASE_URL}/Sonora-v3.0.0-Android.apk"
    )
    rows = [
        [
            InlineKeyboardButton(
                text="📱 Android ARM64 (49.3 МБ — GitHub)",
                url=arm64_url,
            ),
        ],
        [
            InlineKeyboardButton(
                text="📦 Universal APK (139.1 МБ — GitHub)",
                url=universal_url,
            ),
        ],
    ]
    if include_armv7_url:
        rows.insert(
            0,
            [
                InlineKeyboardButton(
                    text="📱 Android ARMv7 (46.6 МБ — GitHub)",
                    url=armv7_url,
                )
            ],
        )
    if include_armv7_chat:
        rows.insert(
            0,
            [
                InlineKeyboardButton(
                    text="📎 Получить совместимый ARMv7 APK (46.6 МБ) в чат",
                    callback_data="send_apk_armv7",
                )
            ],
        )
    rows.append([InlineKeyboardButton(text="◀️ Меню загрузок", callback_data="dl_menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def get_download_keyboard() -> InlineKeyboardMarkup:
    site_url = get_site_url()
    universal_apk_url = get_release_asset_url("Sonora-v3.0.0-Android.apk") or (
        f"{GITHUB_RELEASE_BASE_URL}/Sonora-v3.0.0-Android.apk"
    )
    arm64_url = get_release_asset_url("Sonora-v3.0.0-Android-arm64-v8a.apk") or (
        f"{GITHUB_RELEASE_BASE_URL}/Sonora-v3.0.0-Android-arm64-v8a.apk"
    )
    armv7_url = get_release_asset_url("Sonora-v3.0.0-Android-armeabi-v7a.apk") or (
        f"{GITHUB_RELEASE_BASE_URL}/Sonora-v3.0.0-Android-armeabi-v7a.apk"
    )
    setup_url = get_release_asset_url("Sonora-v3.0.0-Setup.exe") or (
        f"{GITHUB_RELEASE_BASE_URL}/Sonora-v3.0.0-Setup.exe"
    )
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="📱 Скачать для Android (Универсальный APK, 139.1 МБ)",
                    url=universal_apk_url,
                ),
            ],
            [
                InlineKeyboardButton(text="📱 Android ARM64 (49.3 МБ)", url=arm64_url),
                InlineKeyboardButton(text="📱 Android ARMv7 (46.6 МБ)", url=armv7_url),
            ],
            [
                InlineKeyboardButton(
                    text="💻 Скачать для Windows (Установщик Setup.exe, 30.6 МБ)",
                    url=setup_url,
                ),
            ],
            [
                InlineKeyboardButton(text="📎 Windows Setup в чат", callback_data="send_setup_doc"),
                InlineKeyboardButton(text="📎 Android APK в чат", callback_data="send_apk_doc"),
            ],
            [InlineKeyboardButton(text="🌐 Официальный сайт Sonora", url=site_url)],
            [InlineKeyboardButton(text="◀️ Главное меню", callback_data="back_home")],
        ]
    )


def get_back_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="📦 Скачать Sonora", callback_data="dl_menu"),
                InlineKeyboardButton(text="◀️ Главное меню", callback_data="back_home"),
            ]
        ]
    )


def get_profile_keyboard(is_admin: bool = False, user_id: Optional[int] = None) -> InlineKeyboardMarkup:
    rows = _admin_menu_rows(is_admin, user_id)
    rows.extend([
        [
            InlineKeyboardButton(text="🔑 Получить код для входа", callback_data="refresh_code"),
            InlineKeyboardButton(text="📦 Скачать Sonora", callback_data="dl_menu"),
        ],
        [
            InlineKeyboardButton(text="💬 Обратная связь", callback_data="feedback_start"),
            InlineKeyboardButton(text="◀️ Главное меню", callback_data="back_home"),
        ],
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def get_status_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🔄 Обновить статус", callback_data="status_menu"),
                InlineKeyboardButton(text="📈 Живая статистика", callback_data="stats_menu"),
            ],
            [
                InlineKeyboardButton(text="📦 Скачать Sonora", callback_data="dl_menu"),
                InlineKeyboardButton(text="◀️ Главное меню", callback_data="back_home"),
            ],
        ]
    )


def get_stats_keyboard(is_admin: bool = False, user_id: Optional[int] = None) -> InlineKeyboardMarkup:
    if user_id is not None and user_id == ADMIN_ID:
        is_admin = True
    rows = [
        [
            InlineKeyboardButton(text="🔄 Обновить статистику", callback_data="stats_menu"),
            InlineKeyboardButton(text="📊 Статус серверов", callback_data="status_menu"),
        ]
    ]
    if is_admin:
        rows.append([
            InlineKeyboardButton(text="☁️ Синхронизировать KV", callback_data="adm_sync_kv"),
            InlineKeyboardButton(text="🔐 Админ-панель", callback_data="admin_panel"),
        ])
    rows.append([InlineKeyboardButton(text="◀️ Главное меню", callback_data="back_home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def get_bot_commands_list():
    from aiogram import types
    return [
        types.BotCommand(command="start", description="🏠 Главное меню Sonora"),
        types.BotCommand(command="stats", description="📈 Живая статистика пользователей"),
        types.BotCommand(command="reports", description="🐞 Баги и отчеты (Admin)"),
        types.BotCommand(command="bugs", description="🐞 Просмотр багов и репортов (Admin)"),
        types.BotCommand(command="set_email", description="📧 Настройка Resend / SMTP (Admin)"),
        types.BotCommand(command="download", description="📦 Скачать файлы (Windows & Android)"),
        types.BotCommand(command="code", description="🔑 Получить код для входа"),
        types.BotCommand(command="profile", description="👤 Личный кабинет и статистика"),
        types.BotCommand(command="feedback", description="💬 Сообщить о баге / Идея"),
        types.BotCommand(command="privacy", description="🛡️ Политика конфиденциальности"),
        types.BotCommand(command="terms", description="📜 Условия использования"),
        types.BotCommand(command="status", description="📊 Статус серверов и сервисов"),
        types.BotCommand(command="features", description="✨ Возможности плеера"),
        types.BotCommand(command="help", description="❓ Инструкция по авторизации"),
    ]


class _DefaultRuntime:
    def __init__(self):
        from auth_otp import email_otp_manager, email_service, session_manager
        from reports import reports_manager
        from users_stats import user_manager

        self.user_manager = user_manager
        self.session_manager = session_manager
        self.reports_manager = reports_manager
        self.email_service = email_service
        self.email_otp_manager = email_otp_manager
        self.AVATARS_DIR = AVATARS_DIR
        self.DOWNLOADS_DIR = DOWNLOADS_DIR
        self.user_last_menu = user_last_menu
        self.user_feedback_state = user_feedback_state
        self.download_telegram_avatar = download_telegram_avatar


def register_bot_handlers(dp, bot, runtime=None) -> dict:
    """Registers all aiogram message and callback handlers on dp and returns handler references."""
    from aiogram import F, types
    from aiogram.filters import Command, CommandStart
    from aiogram.types import FSInputFile as _FSInputFile
    from aiogram.types import InlineKeyboardButton as _Btn
    from aiogram.types import InlineKeyboardMarkup as _Markup

    rt = runtime if runtime is not None else _DefaultRuntime()

    def _um():
        return rt.user_manager

    def _sm():
        return rt.session_manager

    def _rm():
        return rt.reports_manager

    def _email_svc():
        return rt.email_service

    def _email_otp():
        return rt.email_otp_manager

    def _last_menu():
        return rt.user_last_menu

    def _fb_state():
        return rt.user_feedback_state

    def _avatars_dir():
        return rt.AVATARS_DIR

    def _downloads_dir():
        return getattr(rt, "DOWNLOADS_DIR", DOWNLOADS_DIR)

    def _site_url() -> str:
        if "SONORA_SITE_URL" in os.environ:
            return resolve_site_url(os.environ.get("SONORA_SITE_URL"))
        rt_url = getattr(rt, "SONORA_SITE_URL", None)
        if rt_url is not None and rt_url != SONORA_SITE_URL:
            return resolve_site_url(rt_url)
        return get_site_url()

    def _find_dl(filename: str) -> Optional[str]:
        fn = getattr(rt, "find_download_file", find_download_file)
        if fn is find_download_file:
            fn = _config_kv.find_download_file
        return fn(filename, downloads_dir=_downloads_dir())

    async def _ensure_dl(filename: str) -> Optional[str]:
        fn = getattr(rt, "ensure_download_file", ensure_download_file)
        if fn is ensure_download_file:
            fn = _config_kv.ensure_download_file
        return await fn(filename, downloads_dir=_downloads_dir())

    async def _dl_avatar(uid: int) -> Optional[str]:
        fn = getattr(rt, "download_telegram_avatar", download_telegram_avatar)
        return await fn(bot, uid)

    async def safe_edit_or_resend(event_or_message, text: str, reply_markup: Optional[_Markup] = None):
        msg = event_or_message.message if hasattr(event_or_message, "message") else event_or_message
        if msg is None:
            return
        chat = getattr(msg, "chat", None)
        chat_id = getattr(chat, "id", None)
        if not hasattr(msg, "answer") or not hasattr(msg, "edit_text"):
            if chat_id is not None:
                try:
                    new_m = await bot.send_message(chat_id=chat_id, text=text, reply_markup=reply_markup)
                    _last_menu()[chat_id] = new_m.message_id
                except Exception as e2:
                    logger.error(f"Failed to deliver message to chat {chat_id}: {e2}")
            return
        try:
            if getattr(msg, "photo", None):
                try:
                    await msg.delete()
                except Exception:
                    pass
                new_m = await msg.answer(text, reply_markup=reply_markup)
                _last_menu()[chat_id] = new_m.message_id
            else:
                await msg.edit_text(text, reply_markup=reply_markup)
                _last_menu()[chat_id] = msg.message_id
        except Exception as e:
            logger.debug(f"safe_edit_or_resend fallback due to: {e}")
            try:
                new_m = await msg.answer(text, reply_markup=reply_markup)
                _last_menu()[chat_id] = new_m.message_id
            except Exception as e2:
                logger.error(f"Failed to deliver fallback message: {e2}")

    async def handle_user_command(message: types.Message, text: str, reply_markup: _Markup):
        chat_id = message.chat.id
        try:
            await message.delete()
        except Exception:
            pass
        last_id = _last_menu().get(chat_id)
        if last_id:
            try:
                await bot.delete_message(chat_id=chat_id, message_id=last_id)
            except Exception:
                pass
        try:
            new_msg = await bot.send_message(chat_id=chat_id, text=text, reply_markup=reply_markup, parse_mode="HTML")
            _last_menu()[chat_id] = new_msg.message_id
        except Exception as e:
            logger.warning(f"Failed to send HTML menu to {chat_id}: {e}. Retrying with plain text.")
            try:
                plain_text = re.sub(r"<[^>]+>", "", text)
                new_msg = await bot.send_message(chat_id=chat_id, text=plain_text, reply_markup=reply_markup, parse_mode=None)
                _last_menu()[chat_id] = new_msg.message_id
            except Exception as e2:
                logger.error(f"Failed to deliver fallback message: {e2}")

    async def send_file_with_cleanup(
        callback: types.CallbackQuery,
        file_path: Optional[str],
        filename: str,
        caption: str,
        loading_text: str = "⏳ <i>Загружаем файл в Telegram... Пожалуйста, подождите.</i>",
        reply_markup: Optional[_Markup] = None,
        fallback_markup: Optional[_Markup] = None,
        auto_download: bool = True,
        _already_answered: bool = False,
    ):
        answered = _already_answered

        async def _answer_once(text: str = "", show_alert: bool = False):
            nonlocal answered
            if answered:
                return
            answered = True
            try:
                if text:
                    await callback.answer(text, show_alert=show_alert)
                else:
                    await callback.answer(show_alert=show_alert)
            except Exception as ans_err:
                logger.debug(f"callback.answer ignored for {filename}: {ans_err}")

        if not callback.message or not hasattr(callback.message, "answer"):
            await _answer_once("⚠️ Сообщение устарело. Откройте /download", show_alert=True)
            return

        upload_limit = get_telegram_upload_limit_bytes()
        gh_url = get_release_asset_url(filename) or f"{GITHUB_RELEASE_BASE_URL}/{filename}"
        asset_resolved = resolve_release_asset(filename)

        def _build_direct_kb() -> _Markup:
            if fallback_markup is not None:
                return fallback_markup
            return _Markup(
                inline_keyboard=[
                    [_Btn(text=f"⬇️ Скачать {filename} с GitHub", url=gh_url)],
                    [_Btn(text="◀️ Меню загрузок", callback_data="dl_menu")],
                ]
            )

        has_local = bool(file_path and os.path.isfile(file_path) and os.path.getsize(file_path) > 0)
        if not has_local:
            found_local = _find_dl(filename)
            if found_local and os.path.isfile(found_local):
                file_path = found_local
                has_local = True

        known_size = os.path.getsize(file_path) if has_local else (get_release_asset_size(filename) or 0)
        if known_size >= upload_limit:
            mb_size = round(known_size / (1024 * 1024), 1)
            limit_mb = round(upload_limit / (1024 * 1024))
            text = (
                f"{caption}\n\n"
                f"⚠️ <b>Размер файла ({mb_size} МБ) превышает лимит отправки через Telegram бота ({limit_mb} МБ).</b>\n\n"
                f"🚀 Скачайте файл по прямой ссылке с максимальной скоростью:"
            )
            await _answer_once()
            try:
                await callback.message.answer(text, reply_markup=_build_direct_kb())
            except Exception as send_err:
                logger.warning(f"Failed to send size-limit notice for {filename}: {send_err}")
            return

        if not has_local and (not auto_download or not asset_resolved):
            await _answer_once(f"⚠️ Файл {filename} не найден на сервере", show_alert=True)
            return

        await _answer_once(f"⏳ Отправка {filename}...")
        chat_id = callback.message.chat.id
        status_msg = None
        try:
            status_msg = await callback.message.answer(loading_text)
            if not has_local:
                downloaded_path = await _ensure_dl(filename)
                if not downloaded_path or not os.path.isfile(downloaded_path):
                    await callback.message.answer(
                        f"⚠️ Не удалось загрузить <b>{html.escape(filename)}</b> для отправки в чат.\n\n"
                        f"🚀 Скачайте файл напрямую с GitHub Releases:",
                        reply_markup=_build_direct_kb(),
                    )
                    return
                file_path = downloaded_path

            size_bytes = os.path.getsize(file_path)
            if size_bytes >= upload_limit:
                mb_size = round(size_bytes / (1024 * 1024), 1)
                limit_mb = round(upload_limit / (1024 * 1024))
                text = (
                    f"{caption}\n\n"
                    f"⚠️ <b>Размер файла ({mb_size} МБ) превышает лимит отправки через Telegram бота ({limit_mb} МБ).</b>\n\n"
                    f"🚀 Скачайте файл по прямой ссылке с максимальной скоростью:"
                )
                await callback.message.answer(text, reply_markup=_build_direct_kb())
                return

            await bot.send_chat_action(chat_id=chat_id, action="upload_document")
            await callback.message.answer_document(
                _FSInputFile(file_path, filename=filename),
                caption=caption,
                reply_markup=reply_markup,
            )
        except Exception as e:
            logger.error(f"Error sending document {filename}: {e}")
            try:
                await callback.message.answer(
                    f"⚠️ Не удалось передать файл напрямую в чат ({html.escape(str(e))}).\n\n"
                    f"Вы можете скачать его по прямой ссылке:",
                    reply_markup=_build_direct_kb(),
                )
            except Exception as fb_err:
                logger.warning(f"Failed to send fallback link for {filename}: {fb_err}")
        finally:
            if status_msg:
                try:
                    await status_msg.delete()
                except Exception:
                    pass

    def extract_tg_identity(from_user) -> Tuple[int, str, str, str, str]:
        uid = from_user.id
        real_username = (from_user.username or "").lstrip("@").strip()
        real_first = (from_user.first_name or "").strip() or f"user_{uid}"
        real_last = (from_user.last_name or "").strip()
        session_handle = real_username or str(uid)
        return uid, real_username, real_first, real_last, session_handle

    async def touch_tg_user_if_missing(from_user):
        uid, uname, fname, lname, _ = extract_tg_identity(from_user)
        if not await _um().is_registered(tg_id=uid, handle=uname):
            await _um().upsert_user(uid, username=uname, first_name=fname, last_name=lname, source="bot")

    @dp.message(CommandStart())
    async def on_start(message: types.Message):
        user_id, real_username, real_first_name, real_last_name, session_handle = extract_tg_identity(message.from_user)
        msg_text = getattr(message, "text", "") or ""
        start_parts = msg_text.split(maxsplit=1)
        start_arg = start_parts[1].strip() if len(start_parts) > 1 else ""

        was_reg = await _um().is_registered(tg_id=user_id, handle=real_username)
        avatar_file = await _dl_avatar(user_id)

        user = await _um().upsert_user(
            user_id,
            username=real_username,
            first_name=real_first_name,
            last_name=real_last_name,
            avatar_file=avatar_file,
            source="bot",
        )
        session = await _sm().generate_otp(session_handle, telegram_id=user_id)

        is_auth_deeplink = start_arg.lower().startswith(("auth", "login"))
        if was_reg:
            text = format_registered_welcome(
                user.get("first_name") or real_first_name,
                user.get("username") or "",
                session.code,
                session.remaining_seconds,
                telegram_id=user_id,
            )
        else:
            text = format_new_registration_card(
                user.get("first_name") or real_first_name,
                user.get("username") or "",
                session.code,
                session.remaining_seconds,
                telegram_id=user_id,
            )
            if is_auth_deeplink:
                text += "\n\n⚡ <i>Аккаунт автоматически создан по ссылке входа из приложения!</i>"

        await handle_user_command(message, text, reply_markup=get_user_keyboard(user_id=user_id))

    @dp.message(Command("register"))
    @dp.callback_query(F.data == "do_register")
    async def on_register(event: types.TelegramObject):
        message = event if isinstance(event, types.Message) else event.message
        user_id, real_username, real_first_name, real_last_name, session_handle = extract_tg_identity(event.from_user)

        is_reg = await _um().is_registered(tg_id=user_id, handle=real_username)
        avatar_file = await _dl_avatar(user_id)

        user = await _um().upsert_user(
            tg_id=user_id,
            username=real_username,
            first_name=real_first_name,
            last_name=real_last_name,
            avatar_file=avatar_file,
            source="bot",
        )
        session = await _sm().generate_otp(session_handle, telegram_id=user_id)
        badge_html, login_hint = _format_account_badge(user.get("username") or "", user_id)

        if is_reg:
            text = (
                f"⚠️ <b>Вы уже зарегистрированы в Sonora Music!</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━━━\n"
                f"👤 Ваш профиль: <b>{html.escape(str(user.get('display_name') or real_first_name))}</b> ({badge_html})\n"
                f"📅 Дата создания: <b>{html.escape(str(user.get('registered_at', ''))[:10])}</b>\n\n"
                f"Повторная регистрация не требуется. Чтобы войти в плеер, используйте актуальный код подтверждения:\n\n"
                f"🔑 👉 <code>{session.code}</code> 👈 <i>(нажмите, чтобы скопировать)</i>\n\n"
                f"⏱️ Действителен 10 минут. Вставьте его в Sonora (логин: <code>{html.escape(login_hint)}</code>)."
            )
            cb_msg = "Вы уже зарегистрированы!"
        else:
            text = format_new_registration_card(
                user.get("display_name") or real_first_name,
                user.get("username") or "",
                session.code,
                session.remaining_seconds,
                telegram_id=user_id,
            )
            cb_msg = "🎉 Регистрация завершена!"

        if isinstance(event, types.CallbackQuery):
            await safe_edit_or_resend(event, text, reply_markup=get_user_keyboard(user_id=user_id))
            await event.answer(cb_msg)
        else:
            await handle_user_command(message, text, reply_markup=get_user_keyboard(user_id=user_id))

    @dp.message(Command("code"))
    @dp.message(Command("otp"))
    @dp.callback_query(F.data == "refresh_code")
    async def on_code(event: types.TelegramObject):
        message = event if isinstance(event, types.Message) else event.message
        user_id, real_username, real_first_name, real_last_name, session_handle = extract_tg_identity(event.from_user)

        msg_text = getattr(message, "text", "") or ""
        cmd_args = msg_text.split()[1:] if msg_text else []
        if cmd_args and "@" in cmd_args[0]:
            target_email = cmd_args[0].strip().lower()
            _, _, _, email_code = await _email_otp().create_or_refresh_otp(target_email)
            code_to_show = email_code or (await _email_otp().get_active_otp(target_email))
            email_card = (
                f"🔑 <b>Код авторизации по Email</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━━━\n"
                f"📧 Почта: <code>{html.escape(target_email)}</code>\n"
                f"🔢 Код: <b><code>{code_to_show}</code></b> <i>(нажмите, чтобы скопировать)</i>\n\n"
                f"⏱️ Действителен 10 минут. Введите его в Sonora Music при входе или регистрации по почте."
            )
            await message.answer(email_card, reply_markup=get_user_keyboard(user_id=user_id))
            return

        user = await _um().upsert_user(
            user_id,
            username=real_username,
            first_name=real_first_name,
            last_name=real_last_name,
            source="bot",
        )
        session = await _sm().generate_otp(session_handle, telegram_id=user_id)
        text = format_registered_welcome(
            user.get("first_name") or real_first_name,
            user.get("username") or "",
            session.code,
            session.remaining_seconds,
            telegram_id=user_id,
        )
        if isinstance(event, types.CallbackQuery):
            await safe_edit_or_resend(event, text, reply_markup=get_user_keyboard(user_id=user_id))
            await event.answer("✅ Новый код авторизации сгенерирован!")
        else:
            await handle_user_command(message, text, reply_markup=get_user_keyboard(user_id=user_id))

    @dp.message(Command("profile"))
    @dp.callback_query(F.data == "my_profile")
    async def on_profile(event: types.TelegramObject):
        message = event if isinstance(event, types.Message) else event.message
        user_id, real_username, real_first_name, real_last_name, _ = extract_tg_identity(event.from_user)

        avatar_file = await _dl_avatar(user_id)
        user = await _um().upsert_user(
            user_id,
            username=real_username,
            first_name=real_first_name,
            last_name=real_last_name,
            avatar_file=avatar_file,
            source="bot",
        )
        badge_html, _ = _format_account_badge(user.get("username") or "", user_id)
        linked_email = user.get("linked_email") or user.get("email") or ""
        email_line = f"• <b>Email:</b> <code>{html.escape(linked_email)}</code>\n" if linked_email else ""
        sync_line = "• <b>Cloud Sync:</b> ☁️ Включён\n" if user.get("cloud_sync_used") else ""

        text = (
            f"👤 <b>Ваш профиль в Sonora Music:</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━━━\n"
            f"• <b>Имя:</b> {html.escape(str(user.get('display_name') or real_first_name))}\n"
            f"• <b>Telegram:</b> {badge_html}\n"
            f"• <b>Telegram ID:</b> <code>{user.get('telegram_id')}</code>\n"
            f"{email_line}"
            f"{sync_line}"
            f"• <b>Статус:</b> 🟢 Активен (Hi-Fi доступ без рекламы)\n"
            f"• <b>Дата регистрации:</b> {html.escape(str(user.get('registered_at', ''))[:10])}\n"
            f"• <b>Количество входов:</b> {user.get('login_count', 0)}\n\n"
            f"🖼️ <i>Ваша аватарка из Telegram синхронизирована с плеером Sonora.</i>"
        )

        kb = get_profile_keyboard(user_id=user_id)
        if user.get("avatar_file"):
            avatar_path = os.path.join(_avatars_dir(), user["avatar_file"])
            if os.path.isfile(avatar_path):
                if isinstance(event, types.CallbackQuery):
                    try:
                        await event.message.delete()
                    except Exception:
                        pass
                    new_m = await message.answer_photo(_FSInputFile(avatar_path), caption=text, reply_markup=kb)
                    _last_menu()[new_m.chat.id] = new_m.message_id
                    await event.answer()
                    return
                try:
                    await message.delete()
                except Exception:
                    pass
                last_id = _last_menu().get(message.chat.id)
                if last_id:
                    try:
                        await bot.delete_message(chat_id=message.chat.id, message_id=last_id)
                    except Exception:
                        pass
                new_m = await message.answer_photo(_FSInputFile(avatar_path), caption=text, reply_markup=kb)
                _last_menu()[new_m.chat.id] = new_m.message_id
                return

        if isinstance(event, types.CallbackQuery):
            await safe_edit_or_resend(event, text, reply_markup=kb)
            await event.answer()
        else:
            await handle_user_command(message, text, reply_markup=kb)

    @dp.message(Command("download", "app", "get"))
    @dp.callback_query(F.data.startswith("dl_"))
    async def on_download(event: types.TelegramObject):
        await touch_tg_user_if_missing(event.from_user)
        text = format_downloads_menu()
        if isinstance(event, types.CallbackQuery):
            await safe_edit_or_resend(event, text, reply_markup=get_download_keyboard())
            await event.answer()
        else:
            await handle_user_command(event, text, reply_markup=get_download_keyboard())

    @dp.message(Command("status"))
    @dp.callback_query(F.data == "status_menu")
    async def on_status(event: types.TelegramObject):
        await touch_tg_user_if_missing(event.from_user)
        uptime = get_uptime_string()
        stats = await _um().get_live_stats(force_refresh=True)
        users_count = int(stats.get("total_users", len(_um()._users)))
        text = format_status_card(users_count, uptime, stats=stats)
        if isinstance(event, types.CallbackQuery):
            await safe_edit_or_resend(event, text, reply_markup=get_status_keyboard())
            await event.answer("🔄 Статус и статистика обновлены")
        else:
            await handle_user_command(event, text, reply_markup=get_status_keyboard())

    @dp.message(Command("stats"))
    @dp.callback_query(F.data == "stats_menu")
    async def on_stats(event: types.TelegramObject):
        await touch_tg_user_if_missing(event.from_user)
        uptime = get_uptime_string()
        stats = await _um().get_live_stats(force_refresh=True)
        text = format_stats_card(stats, uptime)
        kb = get_stats_keyboard(user_id=event.from_user.id)
        if isinstance(event, types.CallbackQuery):
            await safe_edit_or_resend(event, text, reply_markup=kb)
            await event.answer("📈 Статистика обновлена")
        else:
            await handle_user_command(event, text, reply_markup=kb)

    @dp.message(Command("features", "info"))
    @dp.callback_query(F.data == "features_menu")
    async def on_features(event: types.TelegramObject):
        await touch_tg_user_if_missing(event.from_user)
        text = format_features_card()
        if isinstance(event, types.CallbackQuery):
            await safe_edit_or_resend(event, text, reply_markup=get_back_keyboard())
            await event.answer()
        else:
            await handle_user_command(event, text, reply_markup=get_back_keyboard())

    @dp.message(Command("help"))
    @dp.callback_query(F.data == "help_login")
    async def on_help(event: types.TelegramObject):
        await touch_tg_user_if_missing(event.from_user)
        text = format_help_card()
        kb = _Markup(
            inline_keyboard=[
                [_Btn(text="🔑 Получить код", callback_data="refresh_code")],
                [_Btn(text="◀️ Главное меню", callback_data="back_home")],
            ]
        )
        if isinstance(event, types.CallbackQuery):
            await safe_edit_or_resend(event, text, reply_markup=kb)
            await event.answer()
        else:
            await handle_user_command(event, text, reply_markup=kb)

    @dp.callback_query(F.data == "back_home")
    async def on_back_home(callback: types.CallbackQuery):
        user_id, real_username, real_first_name, real_last_name, session_handle = extract_tg_identity(callback.from_user)
        user = await _um().upsert_user(
            user_id,
            username=real_username,
            first_name=real_first_name,
            last_name=real_last_name,
            source="bot",
        )
        session = await _sm().get_latest_session(session_handle)
        if not session:
            session = await _sm().generate_otp(session_handle, telegram_id=user_id)
        text = format_registered_welcome(
            user.get("first_name") or real_first_name,
            user.get("username") or "",
            session.code,
            session.remaining_seconds,
            telegram_id=user_id,
        )
        await safe_edit_or_resend(callback, text, reply_markup=get_user_keyboard(user_id=user_id))
        await callback.answer()

    async def _send_windows_setup(callback: types.CallbackQuery, _already_answered: bool = False):
        filename = "Sonora-v3.0.0-Setup.exe"
        setup_path = _find_dl(filename)
        setup_url = get_release_asset_url(filename) or f"{GITHUB_RELEASE_BASE_URL}/{filename}"
        portable_url = get_release_asset_url("Sonora-v3.0.0-Windows-x64-Portable.zip") or (
            f"{GITHUB_RELEASE_BASE_URL}/Sonora-v3.0.0-Windows-x64-Portable.zip"
        )
        kb = _Markup(
            inline_keyboard=[
                [_Btn(text="⬇️ Прямая ссылка Setup.exe (30.6 МБ)", url=setup_url)],
                [_Btn(text="📦 Windows Portable (.zip, 38.6 МБ)", url=portable_url)],
                [_Btn(text="◀️ Меню загрузок", callback_data="dl_menu")],
            ]
        )
        await send_file_with_cleanup(
            callback=callback,
            file_path=setup_path,
            filename=filename,
            caption=(
                "💻 <b>Официальный установщик Sonora Music v3.0.0 для Windows (Setup .exe, 30.6 МБ)</b>\n\n"
                "1 клик для установки, ярлык на рабочем столе, Студия кастомизации, Aura Glow, живые фоны и поддержка Hi-Res FLAC."
            ),
            reply_markup=kb,
            fallback_markup=kb,
            _already_answered=_already_answered,
        )

    async def _send_android_apk(
        callback: types.CallbackQuery,
        filename: str,
        _already_answered: bool = False,
    ):
        apk_path = _find_dl(filename)
        arm64_url = get_release_asset_url("Sonora-v3.0.0-Android-arm64-v8a.apk") or (
            f"{GITHUB_RELEASE_BASE_URL}/Sonora-v3.0.0-Android-arm64-v8a.apk"
        )
        uni_url = get_release_asset_url("Sonora-v3.0.0-Android.apk") or (
            f"{GITHUB_RELEASE_BASE_URL}/Sonora-v3.0.0-Android.apk"
        )
        low_fn = filename.lower()
        is_armv7 = "armeabi-v7a" in low_fn or "armv7" in low_fn
        arch_label = (
            "armeabi-v7a, 46.6 МБ"
            if is_armv7
            else ("arm64-v8a, 49.3 МБ" if "arm64" in low_fn else "Universal APK, 139.1 МБ")
        )
        caption = (
            f"📱 <b>Официальный APK Sonora Music v3.0.0 для Android ({arch_label})</b>\n\n"
            "Студия кастомизации, Aura Glow, живые фоны, синхронные тексты LRC и 18 платформ без рекламы.\n\n"
            f"🔗 <b>Другие сборки на GitHub Releases:</b>\n"
            f"• <a href=\"{arm64_url}\">ARM64 (49.3 МБ, для современных 64-bit)</a>\n"
            f"• <a href=\"{uni_url}\">Universal APK (139.1 МБ, все архитектуры)</a>"
        )
        await send_file_with_cleanup(
            callback=callback,
            file_path=apk_path,
            filename=filename,
            caption=caption,
            reply_markup=get_apk_variants_keyboard(include_armv7_chat=False),
            fallback_markup=get_apk_variants_keyboard(
                include_armv7_chat=not is_armv7,
                include_armv7_url=is_armv7,
            ),
            _already_answered=_already_answered,
        )

    @dp.callback_query(F.data.in_(["send_setup", "send_setup_doc"]))
    async def on_send_setup_doc_callback(callback: types.CallbackQuery):
        await _send_windows_setup(callback)

    @dp.callback_query(F.data == "send_portable")
    async def on_send_portable_callback(callback: types.CallbackQuery):
        filename = "Sonora-v3.0.0-Windows-x64-Portable.zip"
        portable_path = _find_dl(filename)
        portable_url = get_release_asset_url(filename) or f"{GITHUB_RELEASE_BASE_URL}/{filename}"
        setup_url = get_release_asset_url("Sonora-v3.0.0-Setup.exe") or (
            f"{GITHUB_RELEASE_BASE_URL}/Sonora-v3.0.0-Setup.exe"
        )
        kb = _Markup(
            inline_keyboard=[
                [_Btn(text="⬇️ Прямая ссылка Portable (.zip, 38.6 МБ)", url=portable_url)],
                [_Btn(text="💻 Windows Setup (.exe, 30.6 МБ)", url=setup_url)],
                [_Btn(text="◀️ Меню загрузок", callback_data="dl_menu")],
            ]
        )
        await send_file_with_cleanup(
            callback=callback,
            file_path=portable_path,
            filename=filename,
            caption=(
                "📦 <b>Портативная версия Sonora Music v3.0.0 для Windows x64 (.zip, 38.6 МБ)</b>\n\n"
                "Не требует установки — просто распакуйте архив и запустите Sonora."
            ),
            reply_markup=kb,
            fallback_markup=kb,
        )

    @dp.callback_query(F.data.in_(["send_apk", "send_apk_doc"]))
    async def on_send_apk_doc_callback(callback: types.CallbackQuery):
        target_apk = (
            "Sonora-v3.0.0-Android.apk"
            if has_custom_telegram_api_server()
            else "Sonora-v3.0.0-Android-armeabi-v7a.apk"
        )
        await _send_android_apk(callback, target_apk)

    @dp.callback_query(F.data == "send_apk_armv7")
    async def on_send_apk_armv7_callback(callback: types.CallbackQuery):
        await _send_android_apk(callback, "Sonora-v3.0.0-Android-armeabi-v7a.apk")

    @dp.callback_query(F.data == "send_apk_arm64")
    async def on_send_apk_arm64_callback(callback: types.CallbackQuery):
        await _send_android_apk(callback, "Sonora-v3.0.0-Android-arm64-v8a.apk")

    @dp.callback_query(F.data == "send_all")
    async def on_send_all_callback(callback: types.CallbackQuery):
        await _send_windows_setup(callback)
        target_apk = (
            "Sonora-v3.0.0-Android.apk"
            if has_custom_telegram_api_server()
            else "Sonora-v3.0.0-Android-armeabi-v7a.apk"
        )
        await _send_android_apk(callback, target_apk, _already_answered=True)

    @dp.message(Command("privacy"))
    @dp.callback_query(F.data == "privacy_menu")
    async def on_privacy_menu_call(event: types.TelegramObject):
        text = (
            "🛡️ <b>Политика конфиденциальности Sonora Music</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "Sonora спроектирована по принципу абсолютной приватности:\n\n"
            "• <b>Без рекламы и телеметрии:</b> В приложении нет сторонних рекламных SDK, скрытых трекеров и шпионских модулей.\n"
            "• <b>Авторизация без паролей:</b> Вход по одноразовым 6-значным OTP-кодам Telegram — мы не храним ваши пароли.\n"
            "• <b>Защищенная медиатека:</b> Плейлисты и избранные треки шифруются и синхронизируются через Cloudflare KV, дублируясь локально в памяти устройства.\n"
            "• <b>Открытые стриминги:</b> Запросы к музыкальным сервисам (YouTube Music, SoundCloud, Deezer) выполняются исключительно для получения открытого аудиопотока.\n\n"
            "<i>С полной официальной версией документа можно ознакомиться на нашем сайте:</i>"
        )
        site_url = _site_url()
        kb = _Markup(
            inline_keyboard=[
                [_Btn(text="🌐 Открыть на сайте (/privacy)", url=f"{site_url}/privacy")],
                [_Btn(text="◀️ Главное меню", callback_data="back_home")],
            ]
        )
        if isinstance(event, types.CallbackQuery):
            await safe_edit_or_resend(event, text, reply_markup=kb)
            await event.answer()
        else:
            await handle_user_command(event, text, reply_markup=kb)

    @dp.message(Command("terms"))
    @dp.callback_query(F.data == "terms_menu")
    async def on_terms_menu_call(event: types.TelegramObject):
        text = (
            "📜 <b>Условия использования Sonora Music</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "• Sonora — свободный независимый плеер для персонального некоммерческого прослушивания аудиозаписей.\n"
            "• Все авторские права на музыкальные произведения, обложки и товарные знаки принадлежат соответствующим правообладателям и платформам.\n"
            "• Приложение предоставляется на условиях «КАК ЕСТЬ» (AS IS).\n\n"
            "<i>Полная версия пользовательского соглашения на сайте:</i>"
        )
        site_url = _site_url()
        kb = _Markup(
            inline_keyboard=[
                [_Btn(text="🌐 Открыть на сайте (/terms)", url=f"{site_url}/terms")],
                [_Btn(text="◀️ Главное меню", callback_data="back_home")],
            ]
        )
        if isinstance(event, types.CallbackQuery):
            await safe_edit_or_resend(event, text, reply_markup=kb)
            await event.answer()
        else:
            await handle_user_command(event, text, reply_markup=kb)

    @dp.message(Command("feedback", "report", "bug"))
    @dp.callback_query(F.data == "feedback_start")
    async def on_feedback_start(event: types.TelegramObject):
        text = (
            "💬 <b>Обратная связь и поддержка Sonora Music</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "Нашли баг, хотите предложить классную функцию или задать вопрос?\n\n"
            "<i>Выберите тему обращения:</i>"
        )
        kb = _Markup(
            inline_keyboard=[
                [_Btn(text="🐞 Сообщить о баге", callback_data="fb_cat_bug")],
                [_Btn(text="💡 Предложить идею", callback_data="fb_cat_idea")],
                [_Btn(text="❓ Задать вопрос", callback_data="fb_cat_question")],
                [_Btn(text="◀️ Главное меню", callback_data="back_home")],
            ]
        )
        if isinstance(event, types.CallbackQuery):
            await safe_edit_or_resend(event, text, reply_markup=kb)
            await event.answer()
        else:
            await handle_user_command(event, text, reply_markup=kb)

    @dp.callback_query(F.data.startswith("fb_cat_"))
    async def on_feedback_cat(callback: types.CallbackQuery):
        cat = callback.data.replace("fb_cat_", "")
        chat_id = callback.message.chat.id
        cat_name = "баге" if cat == "bug" else ("идее" if cat == "idea" else "вопросе")
        _fb_state()[chat_id] = {"stage": "waiting_text", "category": cat}
        text = (
            f"✍️ <b>Опишите информацию о {cat_name}:</b>\n\n"
            f"Отправьте сообщение прямо в этот чат (можно прикрепить фото или скриншот ошибки).\n\n"
            f"💡 <i>Если у вас скрыт профиль Telegram, можете указать в тексте ваш @username или email, чтобы разработчик мог связаться с вами для уточнения деталей.</i>\n\n"
            f"<i>Для отмены нажмите кнопку ниже:</i>"
        )
        kb = _Markup(inline_keyboard=[[_Btn(text="❌ Отменить", callback_data="back_home")]])
        await safe_edit_or_resend(callback, text, reply_markup=kb)
        await callback.answer()

    @dp.message(Command("admin"))
    @dp.callback_query(F.data == "admin_panel")
    async def on_admin_panel(event: types.TelegramObject):
        user_id = event.from_user.id
        if user_id != ADMIN_ID:
            text = "⛔ <b>Доступ ограничен.</b>\nПанель управления доступна только администратору проекта Sonora Music."
            if isinstance(event, types.CallbackQuery):
                await event.answer("Доступ ограничен", show_alert=True)
            else:
                await event.answer(text)
            return

        reports = await _rm().get_all()
        new_cnt = sum(1 for r in reports if r.get("status") == "new")
        prog_cnt = sum(1 for r in reports if r.get("status") == "in_progress")
        res_cnt = sum(1 for r in reports if r.get("status") == "resolved")

        stats = await _um().get_live_stats(force_refresh=True)
        bd = stats.get("breakdown") or {}
        act = stats.get("activity") or {}
        st = stats.get("storage") or {}
        kv_badge = "🟢 KV OK" if st.get("kv_connected") else "🟡 Local Cache"

        text = (
            f"🔐 <b>Панель управления Sonora Admin</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━━━\n"
            f"👤 <b>Администратор:</b> @wezreg (ID: <code>{ADMIN_ID}</code>)\n\n"
            f"📈 <b>Аудитория ({kv_badge}):</b>\n"
            f"• 👥 Всего уникальных: <b>{int(stats.get('total_users', 0))}</b>\n"
            f"• 🤖 TG-бот: <b>{int(stats.get('telegram_bot_users', 0))}</b> | 📱 Приложение: <b>{int(stats.get('app_users', 0))}</b>\n"
            f"• 🧩 Email: <b>{int(bd.get('email', 0))}</b> | Google: <b>{int(bd.get('google', 0))}</b> | TG: <b>{int(bd.get('telegram', 0))}</b> | Cloud: <b>{int(bd.get('cloud_sync', 0))}</b>\n"
            f"• ⚡ Онлайн (≤15м): <b>{int(act.get('online_now', 0))}</b> | За 24ч: <b>{int(act.get('active_24h', 0))}</b>\n\n"
            f"🐞 <b>Обращения и баги ({len(reports)}):</b>\n"
            f"🔴 Новых: <b>{new_cnt}</b> | 🟡 В работе: <b>{prog_cnt}</b> | 🟢 Решено: <b>{res_cnt}</b>\n\n"
            f"<i>Выберите раздел для управления:</i>"
        )
        kb = _Markup(
            inline_keyboard=[
                [
                    _Btn(text="📈 Статистика пользователей", callback_data="stats_menu"),
                    _Btn(text="☁️ Синхронизировать KV", callback_data="adm_sync_kv"),
                ],
                [_Btn(text="🐞 Баги и отчеты (Списком)", callback_data="adm_list_0_all")],
                [
                    _Btn(text=f"🔴 Новые ({new_cnt})", callback_data="adm_list_0_new"),
                    _Btn(text=f"🟡 В работе ({prog_cnt})", callback_data="adm_list_0_in_progress"),
                ],
                [
                    _Btn(text=f"🟢 Решенные ({res_cnt})", callback_data="adm_list_0_resolved"),
                    _Btn(text=f"📁 Все тикеты ({len(reports)})", callback_data="adm_list_0_all"),
                ],
                [_Btn(text="📧 Настройки Email (Resend / SMTP)", callback_data="adm_email_settings")],
                [_Btn(text="◀️ В главное меню", callback_data="back_home")],
            ]
        )
        if isinstance(event, types.CallbackQuery):
            await safe_edit_or_resend(event, text, reply_markup=kb)
            await event.answer()
        else:
            await handle_user_command(event, text, reply_markup=kb)

    @dp.callback_query(F.data == "adm_sync_kv")
    async def on_admin_sync_kv(callback: types.CallbackQuery):
        if callback.from_user.id != ADMIN_ID:
            await callback.answer("Доступ ограничен", show_alert=True)
            return
        stats = await _um().sync_with_kv(run_migration=True)
        text = format_stats_card(stats, get_uptime_string())
        await safe_edit_or_resend(callback, text, reply_markup=get_stats_keyboard(user_id=callback.from_user.id))
        await callback.answer(f"☁️ KV синхронизирован! Всего: {int(stats.get('total_users', 0))}")

    async def show_admin_reports_list(event_or_message, page: int = 0, filter_status: str = "all"):
        all_reports = await _rm().get_all()
        new_cnt = sum(1 for r in all_reports if r.get("status") == "new")
        prog_cnt = sum(1 for r in all_reports if r.get("status") == "in_progress")
        res_cnt = sum(1 for r in all_reports if r.get("status") == "resolved")
        all_cnt = len(all_reports)

        filtered = [r for r in all_reports if filter_status == "all" or r.get("status") == filter_status]
        total = len(filtered)
        per_page = 3
        total_pages = max(1, (total + per_page - 1) // per_page)
        page = max(0, min(page, total_pages - 1))

        start = page * per_page
        page_items = filtered[start : start + per_page]

        status_titles = {
            "all": "Все тикеты",
            "new": "🔴 Новые",
            "in_progress": "🟡 В работе",
            "resolved": "🟢 Решенные",
        }
        filter_name = status_titles.get(filter_status, filter_status)

        text_lines = [
            "🐞 <b>Центр обработки багов и отчетов Sonora</b>",
            "━━━━━━━━━━━━━━━━━━━━━━",
            f"📊 <b>Фильтр:</b> {filter_name} | Стр. {page + 1}/{total_pages} (Всего: {total})",
            "",
        ]

        if not page_items:
            text_lines.append("<i>В данной категории нет обращений.</i>")
        else:
            for idx, r in enumerate(page_items, start=start + 1):
                tid = r.get("ticket_id", "???")
                cat_icon = "🐞" if r.get("category") == "bug" else ("💡" if r.get("category") == "idea" else "❓")
                cat_name = "Баг" if r.get("category") == "bug" else ("Идея" if r.get("category") == "idea" else "Вопрос")
                st = r.get("status", "new")
                st_icon = "🔴" if st == "new" else ("🟡" if st == "in_progress" else "🟢")
                st_name = "Новый" if st == "new" else ("В работе" if st == "in_progress" else "Решено")
                name = html.escape(r.get("name") or "Аноним")
                contact = html.escape(r.get("contact") or "Не указан")
                date = str(r.get("timestamp", ""))[:16].replace("T", " ")
                raw_msg = r.get("message") or ""
                msg_preview = html.escape(raw_msg[:200]) + ("..." if len(raw_msg) > 200 else "")

                text_lines.extend([
                    "━━━━━━━━━━━━━━━━━━━━━━",
                    f"<b>#{idx}. Тикет <code>#{tid}</code></b> {cat_icon} {cat_name} | {st_icon} <b>{st_name}</b>",
                    f"📅 <code>{date}</code> | 💻 <code>{html.escape(r.get('version', 'v3.0.0'))}</code> | 🌐 {r.get('source', 'website')}",
                    f"👤 <b>От:</b> {name} (<code>{contact}</code>)",
                    f"📝 <i>«{msg_preview}»</i>",
                ])

        kb_rows = []
        for r in page_items:
            tid = r.get("ticket_id", "???")
            direct_tg_url = build_author_tg_url(r.get("contact"), r.get("telegram_id"))
            if direct_tg_url:
                kb_rows.append([_Btn(text=f"💬 Написать автору #{tid}", url=direct_tg_url)])
            kb_rows.append([
                _Btn(text="✅ Принять (Решено)", callback_data=f"adm_st_{tid}_resolved_{page}_{filter_status}"),
                _Btn(text="🟡 В работе", callback_data=f"adm_st_{tid}_in_progress_{page}_{filter_status}"),
                _Btn(text="🗑️ Удалить", callback_data=f"adm_del_{tid}_{page}_{filter_status}"),
            ])

        nav_row = []
        if page > 0:
            nav_row.append(_Btn(text="◀️ Назад", callback_data=f"adm_list_{page - 1}_{filter_status}"))
        if total_pages > 1:
            nav_row.append(_Btn(text=f"📄 {page + 1}/{total_pages}", callback_data="noop"))
        if page < total_pages - 1:
            nav_row.append(_Btn(text="Вперед ▶️", callback_data=f"adm_list_{page + 1}_{filter_status}"))
        if nav_row:
            kb_rows.append(nav_row)

        kb_rows.append([
            _Btn(text=f"🔴 ({new_cnt})", callback_data="adm_list_0_new"),
            _Btn(text=f"🟡 ({prog_cnt})", callback_data="adm_list_0_in_progress"),
            _Btn(text=f"🟢 ({res_cnt})", callback_data="adm_list_0_resolved"),
            _Btn(text=f"📁 Все ({all_cnt})", callback_data="adm_list_0_all"),
        ])
        kb_rows.append([
            _Btn(text=f"🗑️ Удалить все решенные ({res_cnt})", callback_data="adm_clear_resolved"),
            _Btn(text="🗑️ Удалить ВСЕ отчеты", callback_data="adm_clear_all_confirm"),
        ])
        kb_rows.append([
            _Btn(text="🔄 Обновить", callback_data=f"adm_list_{page}_{filter_status}"),
            _Btn(text="◀️ В главное меню", callback_data="back_home"),
        ])

        final_text = "\n".join(text_lines)
        kb = _Markup(inline_keyboard=kb_rows)
        if isinstance(event_or_message, types.CallbackQuery):
            await safe_edit_or_resend(event_or_message, final_text, reply_markup=kb)
            await event_or_message.answer()
        else:
            await handle_user_command(event_or_message, final_text, reply_markup=kb)

    @dp.message(Command("reports", "bugs", "report", "bug"))
    @dp.message(F.text.func(lambda t: t and t.strip().lower() in [
        "🐞 баги и отчеты", "баги и отчеты", "баги", "репорты", "отчеты", "/reports", "/bugs", "/report", "/bug"
    ]))
    async def on_cmd_reports(message: types.Message):
        if message.from_user.id != ADMIN_ID:
            await message.answer("⛔ Данный раздел доступен только администратору.")
            return
        await show_admin_reports_list(message, page=0, filter_status="all")

    @dp.callback_query(F.data.startswith("adm_list_"))
    async def on_admin_list(callback: types.CallbackQuery):
        if callback.from_user.id != ADMIN_ID:
            await callback.answer("Доступ ограничен", show_alert=True)
            return
        page, filter_status = parse_adm_list_callback(callback.data)
        await show_admin_reports_list(callback, page=page, filter_status=filter_status)

    @dp.callback_query(F.data.startswith("adm_view_"))
    async def on_admin_view(callback: types.CallbackQuery):
        if callback.from_user.id != ADMIN_ID:
            await callback.answer("Доступ ограничен", show_alert=True)
            return

        tid, page, filter_status = parse_adm_view_callback(callback.data)
        report = await _rm().get_by_ticket(tid)
        if not report:
            await callback.answer("Тикет не найден в текущей базе.", show_alert=True)
            callback.data = f"adm_list_{page}_{filter_status}"
            await on_admin_list(callback)
            return

        st = report.get("status", "new")
        st_text = "🔴 Новый" if st == "new" else ("🟡 В работе" if st == "in_progress" else "🟢 Решено")
        cat_text = "🐞 Баг" if report.get("category") == "bug" else ("💡 Идея" if report.get("category") == "idea" else "❓ Вопрос")
        tg_url = build_author_tg_url(report.get("contact"), report.get("telegram_id"))

        text = (
            f"📑 <b>Тикет #{tid}</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━━━\n"
            f"<b>Категория:</b> {cat_text}\n"
            f"<b>Статус:</b> {st_text}\n"
            f"<b>Дата:</b> <code>{str(report.get('timestamp', ''))[:19].replace('T', ' ')}</code>\n"
            f"<b>Источник:</b> {report.get('source', 'website')}\n"
            f"<b>Отправитель:</b> {html.escape(report.get('name') or '')} (<code>{html.escape(report.get('contact') or 'Не указан')}</code>)\n"
            f"<b>Версия:</b> <code>{html.escape(report.get('version') or '')}</code>\n\n"
            f"📝 <b>Сообщение:</b>\n<i>{html.escape(report.get('message') or '')}</i>"
        )

        view_rows = []
        if tg_url:
            view_rows.append([_Btn(text="💬 Написать автору в Telegram", url=tg_url)])
        view_rows.extend([
            [
                _Btn(text="✅ Решено", callback_data=f"adm_st_{tid}_resolved_{page}_{filter_status}"),
                _Btn(text="🟡 В работе", callback_data=f"adm_st_{tid}_in_progress_{page}_{filter_status}"),
                _Btn(text="🔴 Новый", callback_data=f"adm_st_{tid}_new_{page}_{filter_status}"),
            ],
            [_Btn(text="🗑️ Удалить этот отчет", callback_data=f"adm_del_{tid}_{page}_{filter_status}")],
            [_Btn(text="◀️ Назад к списку", callback_data=f"adm_list_{page}_{filter_status}")],
        ])
        await safe_edit_or_resend(callback, text, reply_markup=_Markup(inline_keyboard=view_rows))
        await callback.answer()

    @dp.callback_query(F.data.startswith("adm_st_"))
    async def on_admin_change_st(callback: types.CallbackQuery):
        if callback.from_user.id != ADMIN_ID:
            await callback.answer("Доступ ограничен", show_alert=True)
            return

        tid, new_st, page, filter_status = parse_adm_st_callback(callback.data)
        st_label = "Решено" if new_st == "resolved" else ("В работе" if new_st == "in_progress" else "Новый")
        st_icon = "🟢" if new_st == "resolved" else ("🟡" if new_st == "in_progress" else "🔴")

        success = await _rm().update_status(tid, new_st)
        msg_text = callback.message.text or ""
        is_list_view = "Центр обработки багов" in msg_text or "Обращения (" in msg_text
        is_detail_view = "📑 Тикет #" in msg_text

        if success:
            await callback.answer(f"✅ Статус тикета #{tid} изменен на: {st_label}", show_alert=False)
            if is_list_view:
                await show_admin_reports_list(callback, page=page, filter_status=filter_status)
            elif is_detail_view:
                updated_report = await _rm().get_by_ticket(tid)
                if updated_report:
                    callback.data = f"adm_view_{tid}_{page}_{filter_status}"
                    await on_admin_view(callback)
                else:
                    await show_admin_reports_list(callback, page=page, filter_status=filter_status)
            else:
                try:
                    next_st = "in_progress" if new_st == "resolved" else "resolved"
                    next_btn_text = "🟡 В работе" if new_st == "resolved" else "🟢 Решено"
                    alert_kb = _Markup(
                        inline_keyboard=[
                            [
                                _Btn(text=next_btn_text, callback_data=f"adm_st_{tid}_{next_st}_0_all"),
                                _Btn(text="🗑️ Удалить", callback_data=f"adm_del_{tid}_0_all"),
                            ],
                            [_Btn(text="🐞 Список всех отчетов", callback_data="adm_list_0_all")],
                        ]
                    )
                    base_msg = msg_text.split("Обновление статуса:")[0].rstrip() if "Обновление статуса:" in msg_text else msg_text
                    new_body = (
                        f"{base_msg}\n\n"
                        f"━━━━━━━━━━━━━━━━━━━━━━\n"
                        f"Обновление статуса: {st_icon} <b>{st_label}</b>"
                    )
                    await callback.message.edit_text(new_body, reply_markup=alert_kb, parse_mode="HTML")
                except Exception:
                    pass
        else:
            await callback.answer(f"ℹ️ Статус записи #{tid} обновлен ({st_label}). Запись из архива.", show_alert=False)
            if is_list_view or is_detail_view:
                await show_admin_reports_list(callback, page=page, filter_status=filter_status)
            else:
                try:
                    base_msg = msg_text.split("Обновление:")[0].rstrip() if "Обновление:" in msg_text else msg_text
                    new_body = (
                        f"{base_msg}\n\n"
                        f"━━━━━━━━━━━━━━━━━━━━━━\n"
                        f"<b>Обновление:</b> {st_icon} <b>{st_label}</b> (обработано администратором)\n"
                        f"<i>Запись обработана и сохранена в архиве.</i>"
                    )
                    kb = _Markup(
                        inline_keyboard=[
                            [_Btn(text="🗑️ Удалить это сообщение", callback_data=f"adm_del_{tid}_{page}_{filter_status}")],
                            [_Btn(text="🐞 Список всех отчетов", callback_data="adm_list_0_all")],
                        ]
                    )
                    await callback.message.edit_text(new_body, reply_markup=kb, parse_mode="HTML")
                except Exception:
                    pass

    @dp.callback_query(F.data.startswith("adm_del_"))
    async def on_admin_del_ticket(callback: types.CallbackQuery):
        if callback.from_user.id != ADMIN_ID:
            await callback.answer("Доступ ограничен", show_alert=True)
            return

        tid, page, filter_status = parse_adm_del_callback(callback.data)
        await _rm().delete_report(tid)

        msg_text = callback.message.text or ""
        is_list_view = "Центр обработки багов" in msg_text or "Обращения (" in msg_text
        is_detail_view = "📑 Тикет #" in msg_text or "Тикет #" in msg_text

        if is_list_view or is_detail_view:
            await callback.answer(f"🗑️ Отчет #{tid} успешно удален!", show_alert=False)
            await show_admin_reports_list(callback, page=page, filter_status=filter_status)
        else:
            await callback.answer(f"🗑️ Запись #{tid} удалена!", show_alert=False)
            try:
                await callback.message.delete()
            except Exception:
                try:
                    await callback.message.edit_text(
                        f"🗑️ <i>Запись #{tid} успешно удалена администратором.</i>",
                        reply_markup=None,
                        parse_mode="HTML",
                    )
                except Exception:
                    pass

    @dp.callback_query(F.data == "adm_clear_resolved")
    async def on_admin_clear_resolved(callback: types.CallbackQuery):
        if callback.from_user.id != ADMIN_ID:
            await callback.answer("Доступ ограничен", show_alert=True)
            return
        deleted_cnt = await _rm().delete_resolved_reports()
        await callback.answer(f"🗑️ Удалено решенных отчетов: {deleted_cnt}", show_alert=True)
        await show_admin_reports_list(callback, page=0, filter_status="all")

    @dp.callback_query(F.data == "adm_clear_all_confirm")
    async def on_admin_clear_all_confirm(callback: types.CallbackQuery):
        if callback.from_user.id != ADMIN_ID:
            await callback.answer("Доступ ограничен", show_alert=True)
            return
        reports = await _rm().get_all()
        total = len(reports)
        if total == 0:
            await callback.answer("В базе нет отчетов для удаления.", show_alert=True)
            return
        text = (
            f"⚠️ <b>Внимание: Удаление ВСЕХ отчетов</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━━━\n"
            f"Вы действительно хотите навсегда удалить <b>все {total} обращений</b> из базы данных?\n"
            f"Это действие невозможно отменить."
        )
        kb = _Markup(
            inline_keyboard=[
                [_Btn(text="🗑️ Да, удалить ВСЕ отчеты", callback_data="adm_clear_all_do")],
                [_Btn(text="❌ Отмена", callback_data="adm_list_0_all")],
            ]
        )
        await safe_edit_or_resend(callback, text, reply_markup=kb)
        await callback.answer()

    @dp.callback_query(F.data == "adm_clear_all_do")
    async def on_admin_clear_all_do(callback: types.CallbackQuery):
        if callback.from_user.id != ADMIN_ID:
            await callback.answer("Доступ ограничен", show_alert=True)
            return
        deleted_cnt = await _rm().delete_all_reports()
        await callback.answer(f"🗑️ Все отчеты ({deleted_cnt} шт.) удалены из базы!", show_alert=True)
        await show_admin_reports_list(callback, page=0, filter_status="all")

    def format_email_settings_card() -> Tuple[str, _Markup]:
        svc = _email_svc()
        resend_st = "✅ Настроен" if svc.is_resend_configured else "❌ Не настроен"
        smtp_st = "✅ Настроен" if svc.is_smtp_configured else "❌ Не настроен"
        resend_key_disp = f"<code>{svc.resend_api_key[:7]}...</code>" if svc.resend_api_key else "<i>не задан</i>"
        smtp_host_disp = f"<code>{svc.host}:{svc.port}</code>" if svc.host else "<i>не задан</i>"

        text = (
            f"📧 <b>Настройка отправки Email (Resend API & SMTP)</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━━━\n"
            f"<b>Текущий статус сервиса:</b>\n"
            f"• <b>Resend API:</b> {resend_st} ({resend_key_disp})\n"
            f"• <b>Отправитель Resend:</b> <code>{svc.resend_from}</code>\n"
            f"• <b>SMTP:</b> {smtp_st} ({smtp_host_disp})\n"
            f"• <b>SMTP User:</b> <code>{svc.user or 'не указан'}</code>\n\n"
            f"<b>Как настроить без перезапуска сервера:</b>\n\n"
            f"1️⃣ <b>Resend API (рекомендуется — 100% доставка без блокировок):</b>\n"
            f"<code>/set_email resend re_123456789...</code>\n"
            f"или с вашим адресом:\n"
            f"<code>/set_email resend re_123456789... support@mydomain.com</code>\n\n"
            f"2️⃣ <b>SMTP (Gmail / Yandex / Mail.ru):</b>\n"
            f"<code>/set_email smtp user@gmail.com app_password</code>\n\n"
            f"3️⃣ <b>Проверка доставки письма:</b>\n"
            f"<code>/set_email test ваша_почта@domain.com</code>\n\n"
            f"4️⃣ <b>Сброс в демо-режим:</b>\n"
            f"<code>/set_email reset</code>"
        )
        kb = _Markup(
            inline_keyboard=[
                [_Btn(text="🐞 Баги и отчеты", callback_data="adm_list_0_all")],
                [_Btn(text="◀️ В меню админа", callback_data="admin_panel")],
            ]
        )
        return text, kb

    @dp.callback_query(F.data == "adm_email_settings")
    async def on_admin_email_settings_cb(callback: types.CallbackQuery):
        if callback.from_user.id != ADMIN_ID:
            await callback.answer("Доступ ограничен", show_alert=True)
            return
        text, kb = format_email_settings_card()
        await safe_edit_or_resend(callback, text, reply_markup=kb)
        await callback.answer()

    @dp.message(Command("set_email"))
    async def on_cmd_set_email(message: types.Message):
        if message.from_user.id != ADMIN_ID:
            await message.answer("⛔ Данная команда доступна только администратору.")
            return

        svc = _email_svc()
        text_parts = (message.text or "").strip().split()
        if len(text_parts) == 1 or (len(text_parts) > 1 and text_parts[1].lower() in ("help", "?", "info")):
            text, kb = format_email_settings_card()
            await message.answer(text, reply_markup=kb, parse_mode="HTML")
            return

        subcmd = text_parts[1].lower()
        if subcmd == "resend" or text_parts[1].startswith("re_"):
            api_key = text_parts[1] if text_parts[1].startswith("re_") else (text_parts[2] if len(text_parts) > 2 else "")
            from_email = None
            if text_parts[1].startswith("re_") and len(text_parts) > 2:
                from_email = " ".join(text_parts[2:])
            elif not text_parts[1].startswith("re_") and len(text_parts) > 3:
                from_email = " ".join(text_parts[3:])

            if not api_key:
                await message.answer("❌ Укажите API ключ: <code>/set_email resend re_123456789...</code>", parse_mode="HTML")
                return
            svc.configure_resend(api_key, from_email)
            await message.answer(
                f"✅ <b>Resend API успешно настроен!</b>\n"
                f"• Ключ: <code>{api_key[:8]}...</code>\n"
                f"• Отправитель: <code>{svc.resend_from}</code>\n\n"
                f"Коды подтверждения теперь отправляются через Resend API без перезапуска сервера.\n"
                f"Отправьте <code>/set_email test ваша_почта@domain.com</code> для проверки доставки.",
                parse_mode="HTML",
            )
        elif subcmd == "smtp":
            if len(text_parts) < 3:
                await message.answer(
                    "❌ Формат:\n"
                    "• Gmail/Yandex/Mail.ru: <code>/set_email smtp user@domain.com пароль</code>\n"
                    "• Свои настройки: <code>/set_email smtp host port user пароль</code>",
                    parse_mode="HTML",
                )
                return

            if "@" in text_parts[2]:
                user = text_parts[2]
                raw_pw_parts = text_parts[3:]
                if not raw_pw_parts:
                    await message.answer("❌ Укажите пароль: <code>/set_email smtp user@domain.com пароль</code>", parse_mode="HTML")
                    return
                joined = "".join(raw_pw_parts)
                pw = joined if (len(joined) == 16 and joined.isalnum()) else " ".join(raw_pw_parts)
                svc.configure_smtp("", 0, user, pw)
            elif len(text_parts) >= 5:
                host = text_parts[2]
                port = int(text_parts[3]) if text_parts[3].isdigit() else 587
                user = text_parts[4]
                raw_pw_parts = text_parts[5:]
                joined = "".join(raw_pw_parts)
                pw = joined if (len(joined) == 16 and joined.isalnum()) else " ".join(raw_pw_parts)
                svc.configure_smtp(host, port, user, pw)
            else:
                await message.answer("❌ Недостаточно параметров. Формат: <code>/set_email smtp host port user пароль</code>", parse_mode="HTML")
                return

            await message.answer(
                f"✅ <b>SMTP успешно настроен!</b>\n"
                f"• Хост: <code>{svc.host}:{svc.port}</code>\n"
                f"• Пользователь: <code>{svc.user}</code>\n\n"
                f"Отправьте <code>/set_email test ваша_почта@domain.com</code> для проверки доставки.",
                parse_mode="HTML",
            )
        elif subcmd == "test":
            target_email = text_parts[2] if len(text_parts) > 2 else ""
            if not target_email or "@" not in target_email:
                await message.answer("❌ Укажите email для теста: <code>/set_email test name@example.com</code>", parse_mode="HTML")
                return
            wait_msg = await message.answer(f"⏳ Отправка тестового письма на <code>{target_email}</code>...", parse_mode="HTML")
            test_code = f"{secrets.randbelow(900000) + 100000}"
            ok, msg = await svc.send_otp(target_email, test_code)
            if ok:
                await wait_msg.edit_text(
                    f"✅ <b>Тестовое письмо успешно отправлено!</b>\n"
                    f"• Получатель: <code>{target_email}</code>\n"
                    f"• Код: <b>{test_code}</b>\n"
                    f"• Ответ: <i>{msg}</i>\n\n"
                    f"Проверьте «Входящие» и «Спам».",
                    parse_mode="HTML",
                )
            else:
                await wait_msg.edit_text(
                    f"❌ <b>Ошибка при отправке письма:</b>\n"
                    f"• Получатель: <code>{target_email}</code>\n"
                    f"• Детали ошибки: <code>{msg}</code>",
                    parse_mode="HTML",
                )
        elif subcmd == "reset":
            svc.reset_config()
            await message.answer("🔄 <b>Настройки email сброшены.</b> Сервер вернулся в демо-режим.", parse_mode="HTML")
        else:
            await message.answer(f"Неизвестный параметр: <code>{subcmd}</code>. Используйте <code>/set_email</code>.", parse_mode="HTML")

    @dp.callback_query(F.data == "noop")
    async def on_noop(callback: types.CallbackQuery):
        await callback.answer()

    @dp.message()
    async def on_any_incoming_message(message: types.Message):
        chat_id = message.chat.id
        if chat_id in _fb_state():
            state = _fb_state().pop(chat_id)
            cat = state.get("category", "bug")
            user_id = message.from_user.id
            user_name = message.from_user.full_name or message.from_user.first_name or f"User_{user_id}"
            user_username = message.from_user.username
            contact_handle = f"@{user_username}" if user_username else f"ID: {user_id}"
            user_text = message.text or message.caption or "Скриншот без текстового описания"

            email_match = re.search(r"[\w\.-]+@[\w\.-]+\.\w+", user_text)
            tg_match = re.search(r"@([a-zA-Z0-9_]{4,32})", user_text)
            explicit_contact = email_match.group(0) if email_match else (tg_match.group(0) if (tg_match and not user_username) else "")

            saved_contact = explicit_contact or contact_handle
            report = await _rm().add_report(
                category=cat,
                name=user_name,
                contact=saved_contact,
                message=user_text,
                version="Telegram Bot",
                source="telegram",
                telegram_id=user_id,
            )
            tid = report["ticket_id"]

            if ADMIN_ID and user_id != ADMIN_ID:
                cat_name = "БАГ-РЕПОРТ" if cat == "bug" else ("ПРЕДЛОЖЕНИЕ" if cat == "idea" else "ВОПРОС")
                cat_icon = "🐞" if cat == "bug" else ("💡" if cat == "idea" else "❓")
                user_link = f"https://t.me/{user_username}" if user_username else f"tg://user?id={user_id}"
                alert_text = (
                    f"🚨 <b>НОВОЕ ОБРАЩЕНИЕ ИЗ ТЕЛЕГРАМ #{tid}</b>\n"
                    f"━━━━━━━━━━━━━━━━━━━━━━\n"
                    f"<b>Категория:</b> {cat_icon} <b>{cat_name}</b>\n"
                    f"<b>От:</b> <a href=\"{user_link}\">{html.escape(user_name)}</a>\n"
                    f"<b>Обратная связь:</b> <code>{html.escape(saved_contact)}</code>\n"
                    f"<b>Telegram ID:</b> <code>{user_id}</code>\n\n"
                    f"📝 <b>Сообщение:</b>\n<i>{html.escape(user_text)}</i>"
                )
                admin_rows = [
                    [_Btn(text="💬 Написать автору в Telegram", url=user_link)],
                    [
                        _Btn(text="🟢 Решено", callback_data=f"adm_st_{tid}_resolved_0_all"),
                        _Btn(text="🟡 В работе", callback_data=f"adm_st_{tid}_in_progress_0_all"),
                        _Btn(text="🗑️ Удалить", callback_data=f"adm_del_{tid}_0_all"),
                    ],
                    [_Btn(text="🔐 Вся админ-панель", callback_data="admin_panel")],
                ]
                try:
                    await bot.send_message(chat_id=ADMIN_ID, text=alert_text, reply_markup=_Markup(inline_keyboard=admin_rows))
                except Exception as e:
                    logger.warning(f"Failed to alert admin: {e}")

            thanks_text = (
                f"✅ <b>Ваше обращение принято! Номер тикета: <code>#{tid}</code></b>\n\n"
                f"Спасибо за обратную связь! Информация передана разработчикам для анализа и улучшения Sonora Music."
            )
            kb_done = _Markup(inline_keyboard=[[_Btn(text="◀️ В главное меню", callback_data="back_home")]])
            await message.answer(thanks_text, reply_markup=kb_done)
            return

        await on_start(message)

    return {
        "on_start": on_start,
        "on_register": on_register,
        "on_code": on_code,
        "on_profile": on_profile,
        "on_download": on_download,
        "on_status": on_status,
        "on_stats": on_stats,
        "on_admin_panel": on_admin_panel,
        "on_admin_sync_kv": on_admin_sync_kv,
        "send_file_with_cleanup": send_file_with_cleanup,
        "on_send_setup_doc_callback": on_send_setup_doc_callback,
        "on_send_portable_callback": on_send_portable_callback,
        "on_send_apk_doc_callback": on_send_apk_doc_callback,
        "on_send_apk_armv7_callback": on_send_apk_armv7_callback,
        "on_send_apk_arm64_callback": on_send_apk_arm64_callback,
        "on_send_all_callback": on_send_all_callback,
        "on_privacy_menu_call": on_privacy_menu_call,
        "on_terms_menu_call": on_terms_menu_call,
    }
