"""HTTP REST API Gateway and Cloudflare Tunnel manager for SonoraAuthBot."""

import asyncio
import base64
import hashlib
import html
import io
import json
import os
import re
import secrets
import time
import urllib.parse
import urllib.request
from typing import Optional

import aiohttp
from aiohttp import web

from auth_otp import GOOGLE_AUTH_PAGE_HTML
from bot_handlers import (
    download_telegram_avatar,
    format_registered_welcome,
    send_telegram_login_alert,
)
import config_kv as _config_kv
from config_kv import (
    ADMIN_ID,
    AVATARS_DIR,
    BASE_DIR,
    BOT_USERNAME,
    DOWNLOADS_DIR,
    HTTP_PORT,
    LIBRARIES_DIR,
    _is_safe_download_filename,
    _utcnow_iso,
    find_download_file,
    get_kv_worker_base_urls,
    get_public_base_url,
    get_release_asset_url,
    is_guest_identifier,
    logger,
)
from reports import build_author_tg_url

try:
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
except ImportError:
    InlineKeyboardMarkup = None
    InlineKeyboardButton = None


class CloudflareTunnelManager:
    """Spins up a lightweight trycloudflare tunnel when running locally without cloud URL."""

    def __init__(self, port: int, base_dir: str):
        self.port = port
        self.base_dir = base_dir
        self.process = None
        self.public_url = None
        self._url_file = os.path.join(base_dir, "data", "public_url.txt")

    async def start(self):
        env_public = os.getenv("RENDER_EXTERNAL_URL") or os.getenv("KOYEB_PUBLIC_DOMAIN") or os.getenv("PUBLIC_URL")
        if env_public:
            if not env_public.startswith("http"):
                env_public = f"https://{env_public}"
            self.public_url = env_public.rstrip("/")
            logger.info(
                "\n" + "=" * 60
                + "\n  SONORA CLOUD GATEWAY ACTIVE (Production Server):"
                + f"\n  {self.public_url}"
                + "\n  Serving 24/7 in the cloud without local PC requirement!"
                + "\n" + "=" * 60
            )
            asyncio.create_task(self._publish_gateway_url(self.public_url))
            return

        try:
            cmd = ["cloudflared", "tunnel", "--url", f"http://127.0.0.1:{self.port}", "--no-autoupdate"]
            self.process = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            asyncio.create_task(self._read_tunnel_url())
        except Exception as e:
            logger.info(f"Cloudflare Tunnel not started (local mode active): {e}")

    async def _read_tunnel_url(self):
        pattern = re.compile(r"https://[a-zA-Z0-9-]+\.trycloudflare\.com")
        start_time = time.time()
        while self.process and self.process.returncode is None and (time.time() - start_time < 30):
            line_bytes = await self.process.stderr.readline()
            if not line_bytes:
                break
            line = line_bytes.decode(errors="ignore")
            m = pattern.search(line)
            if m:
                self.public_url = m.group(0)
                logger.info(
                    "\n" + "=" * 60
                    + "\n  SONORA PUBLIC HTTPS GATEWAY (Cloudflare Tunnel):"
                    + f"\n  {self.public_url}"
                    + "\n  Mobile phones can now connect from anywhere worldwide!"
                    + "\n" + "=" * 60
                )
                asyncio.create_task(self._publish_gateway_url(self.public_url))
                break

    async def _publish_gateway_url(self, url: str):
        try:
            os.makedirs(os.path.join(self.base_dir, "data"), exist_ok=True)
            with open(self._url_file, "w", encoding="utf-8") as f:
                f.write(url)
        except Exception as e:
            logger.debug(f"Failed to write public_url.txt: {e}")

        gateway_data = {
            "gateway_url": url,
            "status": "online",
            "updated_at": _utcnow_iso(),
            "description": "Sonora Music Live Public Gateway",
        }
        for candidate_dir in (
            os.path.join(self.base_dir, "..", "Sonora-Website"),
            os.path.join(self.base_dir, "..", "Sonora", "assets"),
        ):
            if os.path.isdir(candidate_dir):
                try:
                    with open(os.path.join(candidate_dir, "gateway.json"), "w", encoding="utf-8") as f:
                        json.dump(gateway_data, f, indent=2, ensure_ascii=False)
                except Exception:
                    pass

        github_token = os.getenv("GITHUB_TOKEN", "").strip()
        if not github_token:
            return
        api_url = "https://api.github.com/repos/unkn098wn/sonora-website/contents/gateway.json"
        try:
            encoded = base64.b64encode(json.dumps(gateway_data, indent=2, ensure_ascii=False).encode()).decode()
            headers = {
                "Authorization": f"token {github_token}",
                "User-Agent": "Sonora-Bot-TunnelManager",
                "Accept": "application/vnd.github.v3+json",
            }
            sha = None
            try:
                get_req = urllib.request.Request(api_url, headers=headers)
                with urllib.request.urlopen(get_req, timeout=5) as resp:
                    sha = json.loads(resp.read().decode()).get("sha")
            except Exception:
                pass

            body = {"message": f"chore: update live gateway URL to {url}", "content": encoded}
            if sha:
                body["sha"] = sha
            put_req = urllib.request.Request(api_url, data=json.dumps(body).encode(), headers=headers, method="PUT")
            with urllib.request.urlopen(put_req, timeout=6) as resp:
                if resp.status in (200, 201):
                    logger.info(f"Successfully published live gateway URL to GitHub: {url}")
        except Exception as e:
            logger.warning(f"Could not publish gateway URL to GitHub: {e}")


tunnel_manager = CloudflareTunnelManager(HTTP_PORT, BASE_DIR)


class _DefaultHttpRuntime:
    def __init__(self):
        from auth_otp import email_otp_manager, email_service, session_manager
        from reports import reports_manager
        from users_stats import user_manager

        self.user_manager = user_manager
        self.session_manager = session_manager
        self.reports_manager = reports_manager
        self.email_service = email_service
        self.email_otp_manager = email_otp_manager
        self.tunnel_manager = tunnel_manager
        self.AVATARS_DIR = AVATARS_DIR
        self.DOWNLOADS_DIR = DOWNLOADS_DIR
        self.LIBRARIES_DIR = LIBRARIES_DIR
        self.active_bot_instance = None
        self.download_telegram_avatar = download_telegram_avatar
        self.send_telegram_login_alert = send_telegram_login_alert


@web.middleware
async def cors_middleware(request: web.Request, handler):
    cors_hdrs = {
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Allow-Methods": "GET, POST, OPTIONS, HEAD",
        "Access-Control-Allow-Headers": "Content-Type, Authorization, X-Requested-With, Accept, X-Sonora-Key",
    }
    if request.method == "OPTIONS":
        return web.Response(status=200, headers=cors_hdrs)
    try:
        response = await handler(request)
    except web.HTTPException as ex:
        ex.headers.update(cors_hdrs)
        raise
    response.headers.update(cors_hdrs)
    return response


def create_http_app(runtime=None) -> web.Application:
    rt = runtime if runtime is not None else _DefaultHttpRuntime()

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

    def _tunnel():
        return rt.tunnel_manager

    def _bot():
        return rt.active_bot_instance

    async def _send_login_alert(tg_id: int, handle: str, device: Optional[str] = None, client_time: Optional[str] = None):
        fn = getattr(rt, "send_telegram_login_alert", send_telegram_login_alert)
        try:
            return await fn(tg_id, handle, device=device, client_time=client_time)
        except TypeError:
            return await fn(tg_id, handle, device=device, client_time=client_time, bot_instance=_bot())

    async def resolve_registered_user(identifier: str) -> Optional[dict]:
        clean = (identifier or "").lower().lstrip("@").strip()
        if not clean:
            return None
        user = await _um().get_by_handle(clean)
        if not user and clean.isdigit():
            user = await _um().get_by_telegram_id(int(clean))
        if not user:
            parsed_tg = _um()._extract_tg_id_from_identifier(clean)
            user = await _um().hydrate_single_from_kv(
                handle=clean if not parsed_tg else "",
                tg_id=parsed_tg,
            )
        return user

    def _library_file_path(account_id: str) -> str:
        clean_id = account_id.lower().replace("@", "_").replace(":", "_").replace("/", "_")
        return os.path.join(getattr(rt, "LIBRARIES_DIR", LIBRARIES_DIR), f"{clean_id}.json")

    async def handle_health(request: Optional[web.Request] = None) -> web.Response:
        if request is not None and request.query.get("refresh") == "1":
            stats = await _um().get_live_stats(force_refresh=True)
        else:
            stats = _um()._cached_kv_stats or _um().compute_local_stats()
        return web.json_response({
            "status": "online",
            "service": "SonoraAuthBot Gateway",
            "version": "2.8.0",
            "bot_username": BOT_USERNAME,
            "users_count": _um().get_cached_total_users(),
            "stats": stats,
            "time": _utcnow_iso(),
        })

    async def handle_stats_api(request: web.Request) -> web.Response:
        force = request.query.get("refresh", "1") != "0"
        return web.json_response(await _um().get_live_stats(force_refresh=force))

    async def handle_user_track(request: web.Request) -> web.Response:
        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"success": False, "error": "Invalid JSON"}, status=400)
        user = await _um().upsert_app_event(payload)
        if user is None:
            return web.json_response({"success": True, "ignored": "guest"})
        return web.json_response({
            "success": True,
            "user_id": user.get("user_id"),
            "total_users": _um().get_cached_total_users(),
        })

    async def handle_check_user(request: web.Request) -> web.Response:
        handle = request.query.get("handle", "").strip()
        if not handle:
            return web.json_response({"success": False, "error": "Параметр handle обязателен"}, status=400)
        clean_handle = handle.lower().lstrip("@")
        user = await resolve_registered_user(clean_handle)
        if user:
            return web.json_response({
                "exists": True,
                "registered": True,
                "handle": f"@{user['username']}" if user.get("username") else "",
                "telegram_id": user.get("telegram_id"),
                "display_name": user.get("display_name", ""),
                "avatar_url": f"{get_public_base_url()}/api/avatar/{clean_handle}",
                "registered_at": user.get("registered_at"),
            })
        return web.json_response({
            "exists": False,
            "registered": False,
            "handle": f"@{clean_handle}",
            "message": "Пользователь не зарегистрирован в Sonora. Требуется регистрация через бота.",
        })

    async def handle_library_sync_get(request: web.Request) -> web.Response:
        account_id = (request.query.get("account_id") or request.query.get("user_id") or "").strip()
        if not account_id:
            return web.json_response({"success": False, "error": "Missing account_id parameter"}, status=400)

        local_path = _library_file_path(account_id)
        if os.path.isfile(local_path):
            try:
                with open(local_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                return web.json_response({
                    "success": True,
                    "account_id": account_id,
                    "library": data.get("library") or data,
                    "updated_at": data.get("updated_at"),
                    "source": "local_mirror",
                })
            except Exception as e:
                logger.warning(f"Error reading local library for {account_id}: {e}")

        for base_url in get_kv_worker_base_urls():
            try:
                cf_url = f"{base_url}/api/library/sync?account_id={urllib.parse.quote(account_id)}"
                async with aiohttp.ClientSession() as session:
                    async with session.get(cf_url, headers={"User-Agent": "SonoraAuthBot/2.8.0"}, timeout=aiohttp.ClientTimeout(total=5)) as resp:
                        if resp.status == 200:
                            cf_data = await resp.json()
                            if cf_data.get("library"):
                                try:
                                    with open(local_path, "w", encoding="utf-8") as f:
                                        json.dump(cf_data, f, ensure_ascii=False, indent=2)
                                except Exception:
                                    pass
                            return web.json_response(cf_data)
            except Exception as e:
                logger.debug(f"CF KV fallback get error ({base_url}): {e}")

        return web.json_response({"success": True, "account_id": account_id, "library": None})

    async def handle_library_sync_post(request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"success": False, "error": "Invalid JSON"}, status=400)

        account_id = (body.get("account_id") or body.get("user_id") or "").strip()
        library = body.get("library")
        if not account_id or not library:
            return web.json_response({"success": False, "error": "Missing account_id or library"}, status=400)

        local_path = _library_file_path(account_id)
        now_iso = _utcnow_iso()
        record = {"account_id": account_id, "library": library, "updated_at": now_iso}
        try:
            with open(local_path, "w", encoding="utf-8") as f:
                json.dump(record, f, ensure_ascii=False, indent=2)
        except Exception as e:
            logger.error(f"Failed to save local library for {account_id}: {e}")

        if not is_guest_identifier(account_id):
            asyncio.create_task(_um().upsert_app_event({
                "account_id": account_id,
                "source": "cloud_sync",
                "event": "sync",
            }))

        async def mirror_to_cf():
            for base_url in get_kv_worker_base_urls():
                try:
                    cf_url = f"{base_url}/api/library/sync"
                    async with aiohttp.ClientSession() as session:
                        async with session.post(
                            cf_url,
                            json={"account_id": account_id, "library": library},
                            headers={"User-Agent": "SonoraAuthBot/2.8.0"},
                            timeout=aiohttp.ClientTimeout(total=5),
                        ) as resp:
                            if 200 <= resp.status < 300:
                                break
                except Exception as e:
                    logger.debug(f"Mirror to Cloudflare KV error ({base_url}): {e}")

        asyncio.create_task(mirror_to_cf())
        playlist_count = len(library.get("playlists", [])) if isinstance(library.get("playlists"), list) else 0
        favorite_count = len(library.get("favorites", [])) if isinstance(library.get("favorites"), list) else 0
        return web.json_response({
            "success": True,
            "account_id": account_id,
            "saved_at": now_iso,
            "playlist_count": playlist_count,
            "favorite_count": favorite_count,
        })

    async def handle_feedback_post(request: web.Request) -> web.Response:
        headers = {"Access-Control-Allow-Origin": "*"}
        try:
            body = await request.json()
            category = (body.get("category") or "bug").strip().lower()
            name = (body.get("name") or "Слушатель Sonora").strip()
            contact = (body.get("contact") or "").strip()
            message = (body.get("message") or "").strip()
            version = (body.get("version") or "v2.8.0").strip()
            source = (body.get("source") or "website").strip()

            if not message:
                return web.json_response({"success": False, "error": "Текст обращения не может быть пустым"}, status=400, headers=headers)

            report = await _rm().add_report(
                category=category, name=name, contact=contact, message=message, version=version, source=source
            )
            ticket_id = report["ticket_id"]
            logger.info(f"New feedback received #{ticket_id} [{category}] from {name} ({contact})")

            bot_inst = _bot()
            if bot_inst and ADMIN_ID:
                icon = "🐞" if category == "bug" else ("💡" if category == "idea" else "❓")
                cat_name = "БАГ-РЕПОРТ" if category == "bug" else ("ПРЕДЛОЖЕНИЕ" if category == "idea" else "ВОПРОС")
                contact_display = html.escape(contact) if contact else "Не указан"
                tg_url = build_author_tg_url(contact)

                alert_text = (
                    f"🚨 <b>НОВОЕ ОБРАЩЕНИЕ С САЙТА #{ticket_id}</b>\n"
                    f"━━━━━━━━━━━━━━━━━━━━━━\n"
                    f"<b>Категория:</b> {icon} <b>{cat_name}</b>\n"
                    f"<b>Отправитель:</b> {html.escape(name)}\n"
                    f"<b>Обратная связь:</b> <code>{contact_display}</code>\n"
                    f"<b>Платформа/версия:</b> <code>{html.escape(version)}</code>\n"
                    f"<b>Источник:</b> {source}\n\n"
                    f"📝 <b>Сообщение:</b>\n<i>{html.escape(message)}</i>"
                )
                admin_rows = []
                if tg_url:
                    admin_rows.append([InlineKeyboardButton(text="💬 Написать автору в Telegram", url=tg_url)])
                admin_rows.extend([
                    [
                        InlineKeyboardButton(text="🟢 Решено", callback_data=f"adm_st_{ticket_id}_resolved_0_all"),
                        InlineKeyboardButton(text="🟡 В работе", callback_data=f"adm_st_{ticket_id}_in_progress_0_all"),
                        InlineKeyboardButton(text="🗑️ Удалить", callback_data=f"adm_del_{ticket_id}_0_all"),
                    ],
                    [InlineKeyboardButton(text="🔐 Вся админ-панель", callback_data="admin_panel")],
                ])
                try:
                    await bot_inst.send_message(chat_id=ADMIN_ID, text=alert_text, reply_markup=InlineKeyboardMarkup(inline_keyboard=admin_rows))
                except Exception as ex:
                    logger.warning(f"Failed to deliver Telegram notification to admin {ADMIN_ID}: {ex}")

            return web.json_response({"success": True, "ticket_id": ticket_id, "message": "Обращение успешно отправлено"}, headers=headers)
        except Exception as e:
            logger.error(f"Error handling /api/feedback: {e}")
            return web.json_response({"success": False, "error": str(e)}, status=500, headers=headers)

    async def handle_feedback_get(request: web.Request) -> web.Response:
        headers = {"Access-Control-Allow-Origin": "*"}
        try:
            reports = await _rm().get_all(status=request.query.get("status"))
            return web.json_response({"success": True, "total": len(reports), "reports": reports}, headers=headers)
        except Exception as e:
            logger.error(f"Error handling GET /api/feedback: {e}")
            return web.json_response({"success": False, "error": str(e)}, status=500, headers=headers)

    async def handle_request_otp(request: web.Request) -> web.Response:
        try:
            data = await request.json()
            handle = data.get("handle", "").strip()
            if not handle:
                return web.json_response({"success": False, "error": "Поле handle обязательно"}, status=400)
            clean_handle = handle.lower().lstrip("@")
            user = await resolve_registered_user(clean_handle)
            if not user:
                return web.json_response({
                    "success": False,
                    "error": "user_not_registered",
                    "message": f"Пользователь @{clean_handle} ещё не зарегистрирован в Sonora. Откройте @{BOT_USERNAME} и нажмите «Зарегистрироваться».",
                }, status=404)

            tg_id = user.get("telegram_id")
            session_key = (user.get("username") or "").lstrip("@").strip() or (str(tg_id) if tg_id else clean_handle)
            session = await _sm().generate_otp(session_key, telegram_id=tg_id)
            bot_inst = _bot()
            if tg_id and bot_inst:
                welcome_text = format_registered_welcome(
                    user.get("first_name") or user.get("display_name") or clean_handle,
                    user.get("username") or "",
                    session.code,
                    session.remaining_seconds,
                    telegram_id=tg_id,
                )

                async def _send_otp_push():
                    try:
                        await bot_inst.send_message(tg_id, welcome_text)
                        logger.info(f"✓ OTP успешно отправлен в Telegram пользователю @{clean_handle} (ID: {tg_id})")
                    except Exception as ex:
                        logger.warning(f"Не удалось отправить push с кодом пользователю {tg_id}: {ex}")

                asyncio.create_task(_send_otp_push())

            return web.json_response({
                "success": True,
                "handle": f"@{clean_handle}",
                "expires_in": session.remaining_seconds,
                "message": "Код сгенерирован. Проверьте сообщения в Telegram.",
            })
        except Exception as e:
            return web.json_response({"success": False, "error": str(e)}, status=500)

    async def _send_email_otp_common(
        raw_email: str,
        invalid_email_msg: str,
        tg_id_resolver,
        push_title: str,
        push_body_hint: str,
        demo_hint: str,
    ) -> web.Response:
        if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", raw_email):
            return web.json_response({"success": False, "error": invalid_email_msg}, status=400)

        success, msg, cooldown, code = await _email_otp().create_or_refresh_otp(raw_email)
        if not success:
            return web.json_response({"success": False, "error": msg, "cooldown": cooldown}, status=429)

        svc = _email_svc()
        send_ok, send_msg = await svc.send_otp(raw_email, code)
        bot_inst = _bot()
        tg_id = await tg_id_resolver(raw_email)
        if tg_id and bot_inst:
            try:
                if svc.is_configured and send_ok:
                    msg_text = (
                        f"📨 <b>{push_title}</b>\n"
                        f"━━━━━━━━━━━━━━━━━━━━━━\n"
                        f"📧 Почта: <code>{raw_email}</code>\n\n"
                        f"{push_body_hint}"
                    )
                else:
                    msg_text = (
                        f"⚠️ <b>Внимание: Почтовый шлюз сервера не настроен!</b>\n"
                        f"━━━━━━━━━━━━━━━━━━━━━━\n"
                        f"📧 Почта: <code>{raw_email}</code>\n"
                        f"Сервер работает без подключённого Resend API / SMTP.\n\n"
                        f"🔑 Временный код для разработчика: <b>{code}</b>\n\n"
                        f"<i>{demo_hint}</i>"
                    )
                await bot_inst.send_message(chat_id=tg_id, text=msg_text, parse_mode="HTML")
            except Exception as push_err:
                logger.warning(f"Could not send Telegram push for email OTP: {push_err}")

        is_demo = not svc.is_configured
        resp_msg = (
            "Письмо с кодом подтверждения отправлено на вашу почту. Проверьте «Входящие» и «Спам»."
            if (send_ok and not is_demo)
            else (send_msg if send_ok else f"Код подтверждения: {code}")
        )
        return web.json_response({
            "success": True,
            "message": resp_msg,
            "code": code if (is_demo or not send_ok) else None,
            "is_demo": is_demo,
            "send_ok": send_ok,
            "email": raw_email,
            "cooldown": cooldown,
            "expires_in": 600,
        })

    async def handle_send_email_otp(request: web.Request) -> web.Response:
        try:
            data = await request.json()
            raw_email = str(data.get("email", "")).strip().lower()

            async def _resolve_tg(email_addr: str) -> Optional[int]:
                u = await _um().get_by_email(email_addr)
                return int(u["telegram_id"]) if (u and u.get("telegram_id")) else None

            return await _send_email_otp_common(
                raw_email=raw_email,
                invalid_email_msg="Введите корректный адрес электронной почты (например, name@gmail.com).",
                tg_id_resolver=_resolve_tg,
                push_title="Запрос входа по Email в Sonora Music",
                push_body_hint="Код подтверждения отправлен на вашу электронную почту. Пожалуйста, проверьте папку «Входящие» (и папку «Спам»).\n\n<i>Если вы не запрашивали вход, проигнорируйте это уведомление.</i>",
                demo_hint="Администратор: для отправки реальных писем используйте команду /set_email resend &lt;ключ&gt;",
            )
        except Exception as e:
            logger.error(f"Error in handle_send_email_otp: {e}")
            return web.json_response({"success": False, "error": str(e)}, status=500)

    async def handle_verify_email_otp(request: web.Request) -> web.Response:
        try:
            data = await request.json()
            raw_email = str(data.get("email", "")).strip().lower()
            code = str(data.get("code", "")).strip()
            display_name = str(data.get("display_name", "")).strip()
            password_hash = data.get("password_hash")
            salt = data.get("salt")

            if not raw_email or not code:
                return web.json_response({"success": False, "error": "Поля email и code обязательны."}, status=400)

            is_valid, msg = await _email_otp().verify_otp(raw_email, code)
            if not is_valid:
                return web.json_response({"success": False, "verified": False, "error": msg}, status=401)

            existing = await _um().get_by_email(raw_email) or await _um().hydrate_single_from_kv(email=raw_email)
            is_new = existing is None
            device = str(data.get("device", "")).strip() or None
            app_version = str(data.get("app_version", "")).strip() or None
            user = await _um().upsert_email_user(
                email=raw_email,
                display_name=display_name,
                password_hash=password_hash,
                salt=salt,
                device=device,
                app_version=app_version,
            )

            canonical_user_id = user.get("user_id") or (
                f"tg_{user.get('telegram_id')}"
                if user.get("telegram_id")
                else f"email_{hashlib.sha256(raw_email.encode()).hexdigest()[:8]}"
            )
            tg_id = user.get("telegram_id")
            if tg_id and _bot():
                client_time = str(data.get("client_time", "")).strip()
                asyncio.create_task(_send_login_alert(tg_id, raw_email, device=device or "", client_time=client_time))

            return web.json_response({
                "success": True,
                "verified": True,
                "user_id": canonical_user_id,
                "email": raw_email,
                "linked_email": raw_email,
                "linked_telegram": user.get("linked_telegram") or (f"@{user.get('username')}".replace("@@", "@") if user.get("username") else None),
                "display_name": user.get("display_name"),
                "username": user.get("username"),
                "is_new_user": is_new,
                "has_password": bool(user.get("password_hash")),
                "message": "Почта успешно подтверждена!",
            })
        except Exception as e:
            logger.error(f"Error in handle_verify_email_otp: {e}")
            return web.json_response({"success": False, "error": str(e)}, status=500)

    async def handle_set_password(request: web.Request) -> web.Response:
        try:
            data = await request.json()
            raw_email = str(data.get("email", "")).strip().lower()
            password_hash = str(data.get("password_hash", "")).strip()
            salt = str(data.get("salt", "")).strip()
            if not raw_email or not password_hash:
                return web.json_response({"success": False, "error": "Поля email и password_hash обязательны."}, status=400)
            if await _um().set_email_password(raw_email, password_hash, salt):
                return web.json_response({"success": True, "message": "Пароль успешно установлен."})
            return web.json_response({"success": False, "error": "Пользователь не найден."}, status=404)
        except Exception as e:
            return web.json_response({"success": False, "error": str(e)}, status=500)

    async def handle_public_endpoint(_request: web.Request) -> web.Response:
        tm = _tunnel()
        url = tm.public_url
        if not url and os.path.isfile(tm._url_file):
            try:
                with open(tm._url_file, "r", encoding="utf-8") as f:
                    url = f.read().strip()
            except Exception:
                pass
        return web.json_response({
            "success": True,
            "public_url": url,
            "local_url": f"http://127.0.0.1:{HTTP_PORT}",
        })

    async def handle_link_email(request: web.Request) -> web.Response:
        try:
            data = await request.json()
            raw_email = str(data.get("email", "")).strip().lower()
            user_id = str(data.get("user_id", "")).strip()
            tg_handle = str(data.get("telegram_handle", "")).strip().lstrip("@")

            async def _resolve_link_tg(email_addr: str) -> Optional[int]:
                for candidate in (
                    user_id.replace("tg_", "").replace("email_", "").strip(),
                    tg_handle,
                ):
                    if not candidate:
                        continue
                    if candidate.isdigit():
                        return int(candidate)
                    u = await _um().get_by_handle(candidate)
                    if u and u.get("telegram_id"):
                        return int(u["telegram_id"])
                    if candidate.lower() == "wezreg":
                        return ADMIN_ID
                u = await _um().get_by_email(email_addr)
                return int(u["telegram_id"]) if (u and u.get("telegram_id")) else None

            return await _send_email_otp_common(
                raw_email=raw_email,
                invalid_email_msg="Введите корректный адрес электронной почты.",
                tg_id_resolver=_resolve_link_tg,
                push_title="Привязка Email в Sonora Music",
                push_body_hint="Код подтверждения отправлен на указанный электронный адрес. Проверьте папку «Входящие» (и папку «Спам»).\n\n<i>Действителен 10 минут. Введите код из письма в приложении Sonora для завершения привязки.</i>",
                demo_hint="Настройте Resend API командой: /set_email resend &lt;ключ&gt;",
            )
        except Exception as e:
            logger.error(f"Error in handle_link_email: {e}")
            return web.json_response({"success": False, "error": str(e)}, status=500)

    async def handle_link_telegram(request: web.Request) -> web.Response:
        try:
            data = await request.json()
            handle = str(data.get("telegram_handle", "")).lstrip("@").strip()
            if not handle:
                return web.json_response({"success": False, "error": "Укажите имя пользователя Telegram."}, status=400)

            clean_handle = handle.lower()
            target_user = await resolve_registered_user(clean_handle)
            tg_id = target_user.get("telegram_id") if target_user else None
            session_key = (
                ((target_user.get("username") or "").lstrip("@").strip() or str(tg_id))
                if target_user
                else clean_handle
            )

            success, msg, cooldown, code = await _sm().create_or_refresh_session(session_key, telegram_id=tg_id)
            if not success:
                return web.json_response({"success": False, "error": msg, "cooldown": cooldown}, status=429)

            pushed = False
            bot_inst = _bot()
            if tg_id and bot_inst and code:
                try:
                    await bot_inst.send_message(
                        chat_id=int(tg_id),
                        text=(
                            f"🔗 <b>Привязка Telegram к аккаунту Sonora Music</b>\n"
                            f"━━━━━━━━━━━━━━━━━━━━━━\n"
                            f"🔑 Ваш код подтверждения:\n"
                            f"👉 <code>{code}</code> 👈  <i>(нажмите, чтобы скопировать)</i>\n\n"
                            f"⏱️ Действителен 10 минут. Вставьте этот код в приложении Sonora."
                        ),
                        parse_mode="HTML",
                    )
                    pushed = True
                except Exception as push_err:
                    logger.warning(f"Could not push link-telegram OTP to {tg_id}: {push_err}")

            return web.json_response({
                "success": True,
                "pushed": pushed,
                "message": (
                    "Код подтверждения отправлен в ваш Telegram (@sonoramus1c_bot)."
                    if pushed
                    else "Код сгенерирован. Откройте @sonoramus1c_bot и нажмите «Получить код входа»."
                ),
                "cooldown": cooldown,
            })
        except Exception as e:
            logger.error(f"Error in handle_link_telegram: {e}")
            return web.json_response({"success": False, "error": str(e)}, status=500)

    async def handle_verify_link(request: web.Request) -> web.Response:
        try:
            data = await request.json()
            user_id = str(data.get("user_id", "")).strip()
            link_type = str(data.get("type", "")).strip().lower()
            target = str(data.get("target", "")).strip()
            code = str(data.get("code", "")).strip()
            client_ip = request.remote or "127.0.0.1"

            if not user_id or not target or not code:
                return web.json_response({"success": False, "verified": False, "error": "Заполните все поля."}, status=400)

            if link_type == "email":
                clean_email = target.lower()
                is_valid, msg = await _email_otp().verify_otp(clean_email, code)
                if not is_valid:
                    return web.json_response({"success": False, "verified": False, "error": msg}, status=401)
                user = await _um().link_email_to_user(user_id, clean_email)
                return web.json_response({
                    "success": True,
                    "verified": True,
                    "message": "Почта успешно привязана к аккаунту!",
                    "linked_email": clean_email,
                    "user_id": user.get("user_id"),
                })

            if link_type == "telegram":
                clean_handle = target.lstrip("@").lower()
                is_valid, msg, _ = await _sm().verify_otp(clean_handle, code, client_ip=client_ip)
                if not is_valid and msg.startswith("Код не найден"):
                    resolved = await resolve_registered_user(clean_handle)
                    if resolved:
                        alt_key = (resolved.get("username") or "").lstrip("@").lower() or (
                            str(resolved.get("telegram_id")) if resolved.get("telegram_id") else ""
                        )
                        if alt_key and alt_key != clean_handle:
                            is_valid, msg, _ = await _sm().verify_otp(alt_key, code, client_ip=client_ip)
                if not is_valid:
                    return web.json_response({"success": False, "verified": False, "error": msg}, status=401)
                user = await _um().link_telegram_to_user(user_id, clean_handle)
                return web.json_response({
                    "success": True,
                    "verified": True,
                    "message": "Telegram успешно привязан к аккаунту!",
                    "linked_telegram": user.get("linked_telegram") or f"@{clean_handle}",
                    "user_id": user.get("user_id"),
                })

            return web.json_response({"success": False, "verified": False, "error": "Неизвестный тип привязки."}, status=400)
        except Exception as e:
            logger.error(f"Error in handle_verify_link: {e}")
            return web.json_response({"success": False, "error": str(e)}, status=500)

    async def handle_version(_request: web.Request) -> web.Response:
        return web.json_response({
            "version": "2.8.0",
            "build_number": 8,
            "tag_name": "v2.8.0",
            "release_notes": "Sonora 2.8.0: Живой учёт пользователей и статистика бота через Cloudflare KV; исправленная мобильная вёрстка плеера и безопасная парковка маскота; 6 новых танцев (Rampage, Renegade, Get Sturdy, Wednesday, Apple Dance, Moonwalk/Breakdance) и переработка старых 6; умное распознавание характера трека и дропов; расширенная кастомизация маскота (одежда, кроссовки, глаза, наушники, аксессуары, ауры) в Студии; починенная проверка обновлений.",
            "download_url_windows": "https://github.com/unkn098wn/sonora-website/releases/download/v2.8.0/Sonora-v2.8.0-Setup.exe",
            "download_url_android": "https://github.com/unkn098wn/sonora-website/releases/download/v2.8.0/Sonora-v2.8.0-Android.apk",
            "assets": [
                {
                    "name": "Sonora-v2.8.0-Setup.exe",
                    "browser_download_url": "https://github.com/unkn098wn/sonora-website/releases/download/v2.8.0/Sonora-v2.8.0-Setup.exe",
                    "size": 31982167,
                },
                {
                    "name": "Sonora-v2.8.0-Android-arm64-v8a.apk",
                    "browser_download_url": "https://github.com/unkn098wn/sonora-website/releases/download/v2.8.0/Sonora-v2.8.0-Android-arm64-v8a.apk",
                    "size": 51699293,
                },
                {
                    "name": "Sonora-v2.8.0-Android-armeabi-v7a.apk",
                    "browser_download_url": "https://github.com/unkn098wn/sonora-website/releases/download/v2.8.0/Sonora-v2.8.0-Android-armeabi-v7a.apk",
                    "size": 48864317,
                },
                {
                    "name": "Sonora-v2.8.0-Android.apk",
                    "browser_download_url": "https://github.com/unkn098wn/sonora-website/releases/download/v2.8.0/Sonora-v2.8.0-Android.apk",
                    "size": 145439085,
                },
                {
                    "name": "checksums.sha256",
                    "browser_download_url": "https://github.com/unkn098wn/sonora-website/releases/download/v2.8.0/checksums.sha256",
                    "size": 1113,
                },
            ],
        })

    async def handle_playlist_youtube(request: web.Request) -> web.Response:
        list_id = request.query.get("list_id", "").strip()
        if not list_id:
            return web.json_response({"success": False, "error": "Параметр list_id обязателен"}, status=400)

        m = re.search(r"[?&]list=([a-zA-Z0-9_-]+)", list_id)
        if m:
            list_id = m.group(1)

        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
                payload = {
                    "context": {"client": {"clientName": "WEB", "clientVersion": "2.20241101.01.00", "hl": "ru", "gl": "US"}},
                    "browseId": "VL" + list_id,
                }
                headers = {
                    "Content-Type": "application/json",
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
                }
                async with session.post("https://www.youtube.com/youtubei/v1/browse?prettyPrint=false", json=payload, headers=headers) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        header = data.get("header", {})
                        title = "YouTube Плейлист"
                        if "pageHeaderRenderer" in header:
                            title = header["pageHeaderRenderer"].get("pageTitle", title)
                        elif "playlistHeaderRenderer" in header:
                            title = header["playlistHeaderRenderer"].get("title", {}).get("simpleText", title)

                        tracks = []
                        seen = set()

                        def walk(obj):
                            if isinstance(obj, dict):
                                if "lockupViewModel" in obj:
                                    lvm = obj["lockupViewModel"]
                                    vid = lvm.get("contentId")
                                    if vid and len(vid) == 11 and vid not in seen:
                                        seen.add(vid)
                                        meta = lvm.get("metadata", {}).get("lockupMetadataViewModel", {})
                                        t = meta.get("title", {}).get("content", "")
                                        if not t:
                                            lbl = lvm.get("rendererContext", {}).get("accessibilityContext", {}).get("label", "")
                                            t = lbl.split(" 2 минуты")[0].split(" 3 минуты")[0]
                                        art = "YouTube"
                                        rows = meta.get("metadata", {}).get("contentMetadataViewModel", {}).get("metadataRows", [])
                                        if rows and isinstance(rows, list):
                                            parts = rows[0].get("metadataParts", [])
                                            if parts and "text" in parts[0]:
                                                art = parts[0]["text"].get("content", "YouTube")
                                        tracks.append({
                                            "id": vid, "videoId": vid, "title": t, "artist": art,
                                            "durationSeconds": 180, "artworkUrl": f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
                                        })
                                elif "playlistVideoRenderer" in obj:
                                    pvr = obj["playlistVideoRenderer"]
                                    vid = pvr.get("videoId")
                                    if vid and vid not in seen:
                                        seen.add(vid)
                                        t = pvr.get("title", {}).get("runs", [{}])[0].get("text", "") or pvr.get("title", {}).get("simpleText", "")
                                        art = pvr.get("shortBylineText", {}).get("runs", [{}])[0].get("text", "") or "YouTube"
                                        tracks.append({
                                            "id": vid, "videoId": vid, "title": t, "artist": art,
                                            "durationSeconds": 180, "artworkUrl": f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
                                        })
                                for v in obj.values():
                                    walk(v)
                            elif isinstance(obj, list):
                                for i in obj:
                                    walk(i)

                        walk(data)
                        if tracks:
                            return web.json_response({"success": True, "title": title, "tracks": tracks})
        except Exception as e:
            logger.warning(f"Direct InnerTube failed for {list_id}: {e}")

        for inst in (
            "https://inv.nadeko.net",
            "https://invidious.jing.rocks",
            "https://invidious.nerdvpn.de",
            "https://yewtu.be",
            "https://vid.puffyan.us",
        ):
            try:
                async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=6)) as session:
                    async with session.get(f"{inst}/api/v1/playlists/{list_id}", headers={"User-Agent": "Mozilla/5.0"}) as resp:
                        if resp.status == 200:
                            data = await resp.json()
                            videos = data.get("videos", [])
                            if videos:
                                tracks = [
                                    {
                                        "id": v.get("videoId"),
                                        "videoId": v.get("videoId"),
                                        "title": v.get("title"),
                                        "artist": v.get("author", "YouTube"),
                                        "durationSeconds": v.get("lengthSeconds", 180),
                                        "artworkUrl": f"https://i.ytimg.com/vi/{v.get('videoId')}/hqdefault.jpg",
                                    }
                                    for v in videos
                                    if v.get("videoId") and v.get("title")
                                ]
                                return web.json_response({
                                    "success": True,
                                    "title": data.get("title", "YouTube Плейлист"),
                                    "tracks": tracks,
                                })
            except Exception:
                continue

        return web.json_response({"success": False, "error": "Не удалось загрузить плейлист с серверов YouTube"}, status=502)

    async def handle_verify_otp(request: web.Request) -> web.Response:
        try:
            data = await request.json()
            handle = data.get("handle", "").strip()
            code = str(data.get("code", "")).strip()
            device = str(data.get("device", "")).strip()
            app_version = str(data.get("app_version", "")).strip() or None
            client_time = str(data.get("client_time", "")).strip()

            if not handle or not code:
                return web.json_response({"success": False, "error": "Поля handle и code обязательны"}, status=400)

            clean_handle = handle.lower().lstrip("@")
            client_ip = request.remote or "127.0.0.1"

            user = await resolve_registered_user(clean_handle)
            if not user:
                return web.json_response({
                    "success": False,
                    "verified": False,
                    "error": f"Пользователь @{clean_handle} не зарегистрирован в Sonora. Откройте бота @{BOT_USERNAME} и нажмите «Зарегистрироваться».",
                }, status=404)

            tg_id = user.get("telegram_id")
            is_valid, msg, _ = await _sm().verify_otp(clean_handle, code, client_ip=client_ip)
            if not is_valid and msg.startswith("Код не найден"):
                alt_candidates = []
                if user.get("username"):
                    alt_candidates.append(str(user["username"]).lstrip("@").lower())
                if tg_id:
                    alt_candidates.append(str(tg_id))
                for alt in alt_candidates:
                    if alt and alt != clean_handle:
                        is_valid, msg, _ = await _sm().verify_otp(alt, code, client_ip=client_ip)
                        if is_valid:
                            break

            if is_valid:
                if tg_id:
                    await _um().record_login(tg_id, source="app", device=device or None, app_version=app_version)
                    if _bot():
                        alert_label = (user.get("username") or "").strip() or str(tg_id)
                        asyncio.create_task(_send_login_alert(tg_id, alert_label, device=device, client_time=client_time))

                avatar_file = user.get("avatar_file")
                avatar_handle = (user.get("username") or "").lstrip("@") or (str(tg_id) if tg_id else clean_handle)
                canonical_user_id = user.get("user_id") or (f"tg_{tg_id}" if tg_id else f"tg_{clean_handle}")
                display_handle = f"@{user['username']}" if user.get("username") else (f"@{clean_handle}" if clean_handle else f"id{tg_id}")
                return web.json_response({
                    "success": True,
                    "verified": True,
                    "user_id": canonical_user_id,
                    "handle": display_handle,
                    "telegram_id": tg_id,
                    "first_name": user.get("first_name", ""),
                    "display_name": user.get("display_name", clean_handle),
                    "avatar_url": f"{get_public_base_url()}/api/avatar/{avatar_handle}",
                    "has_avatar": bool(avatar_file),
                    "linked_email": user.get("linked_email") or user.get("email"),
                    "linked_telegram": f"@{user['username']}" if user.get("username") else display_handle,
                    "message": "Успешная авторизация в Sonora Music",
                })

            return web.json_response({"success": False, "verified": False, "error": msg}, status=401)
        except Exception as e:
            logger.error(f"Error in handle_verify_otp: {e}")
            return web.json_response({"success": False, "error": str(e)}, status=500)

    async def handle_serve_avatar(request: web.Request) -> web.Response:
        handle = request.match_info.get("handle", "").strip().lower().lstrip("@")
        user = await resolve_registered_user(handle)
        avatars_dir = os.path.abspath(rt.AVATARS_DIR)
        bot_inst = _bot()

        if user:
            avatar_file = user.get("avatar_file")
            if avatar_file:
                path = os.path.abspath(os.path.join(avatars_dir, avatar_file))
                if os.path.commonpath([avatars_dir, path]) == avatars_dir and os.path.isfile(path):
                    return web.FileResponse(path, headers={"Content-Type": "image/jpeg", "Cache-Control": "public, max-age=86400"})

            tg_id = user.get("telegram_id")
            if tg_id and bot_inst:
                try:
                    dl_fn = getattr(rt, "download_telegram_avatar", download_telegram_avatar)
                    new_av = await dl_fn(bot_inst, tg_id)
                    if new_av:
                        new_path = os.path.abspath(os.path.join(avatars_dir, new_av))
                        if os.path.commonpath([avatars_dir, new_path]) == avatars_dir and os.path.isfile(new_path):
                            await _um().update_user(tg_id, avatar_file=new_av)
                            return web.FileResponse(new_path, headers={"Content-Type": "image/jpeg", "Cache-Control": "public, max-age=86400"})
                except Exception as e:
                    logger.warning(f"On-demand avatar fetch error for {handle}: {e}")

        try:
            from PIL import Image, ImageDraw
            img = Image.new("RGB", (256, 256), color=(15, 17, 22))
            draw = ImageDraw.Draw(img)
            draw.ellipse([8, 8, 248, 248], fill=(0, 229, 255))
            draw.ellipse([32, 32, 224, 224], fill=(15, 17, 22))
            draw.ellipse([96, 96, 160, 160], fill=(0, 229, 255))
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=90)
            return web.Response(body=buf.getvalue(), content_type="image/jpeg", headers={"Cache-Control": "public, max-age=3600"})
        except Exception:
            tiny_jpeg = base64.b64decode("/9j/4AAQSkZJRgABAQEASABIAAD/2wBDAP//////////////////////////////////////////////////////////////////////////////////////wgALCAABAAEBAREA/8QAFBABAAAAAAAAAAAAAAAAAAAAAP/aAAgBAQABPxA=")
            return web.Response(body=tiny_jpeg, content_type="image/jpeg")

    async def handle_google_auth_page(request: web.Request) -> web.Response:
        session_id = request.query.get("session_id", f"gauth_{secrets.token_hex(8)}")
        _sm().create_oauth_session(session_id, provider="google")
        return web.Response(text=GOOGLE_AUTH_PAGE_HTML, content_type="text/html")

    async def handle_google_complete(request: web.Request) -> web.Response:
        try:
            data = await request.json()
            session_id = data.get("session_id", "").strip()
            email = data.get("email", "").strip()
            name = data.get("name", "").strip()
            avatar_url = data.get("avatar_url", "")
            if not session_id or not email:
                return web.json_response({"success": False, "error": "session_id и email обязательны"}, status=400)

            resolved_name = name or email.split("@")[0]
            user_data = {
                "email": email,
                "name": resolved_name,
                "avatar_url": avatar_url,
                "provider": "google",
                "authorized_at": _utcnow_iso(),
            }
            await _um().upsert_google_user(email=email, display_name=resolved_name, avatar_url=avatar_url or None)
            success = _sm().complete_oauth_session(session_id, user_data)
            return web.json_response({"success": success})
        except Exception as e:
            return web.json_response({"success": False, "error": str(e)}, status=500)

    async def handle_oauth_status(request: web.Request) -> web.Response:
        session_id = request.query.get("session_id", "").strip()
        session = _sm().get_oauth_session(session_id)
        if not session:
            return web.json_response({"status": "not_found", "error": "Сессия не найдена"}, status=404)
        return web.json_response({"status": session["status"], "user": session["user"]})

    async def handle_download_file(request: web.Request) -> web.Response:
        filename = (request.match_info.get("filename", "") or "").strip()
        if not _is_safe_download_filename(filename):
            return web.json_response({"error": "Файл не найден"}, status=404)

        dl_dir = getattr(rt, "DOWNLOADS_DIR", DOWNLOADS_DIR)
        find_fn = getattr(rt, "find_download_file", None)
        if find_fn is None or find_fn is find_download_file:
            find_fn = _config_kv.find_download_file
        local_path = find_fn(filename, downloads_dir=dl_dir)
        if local_path and os.path.isfile(local_path):
            return web.FileResponse(local_path)

        gh_url = get_release_asset_url(filename)
        if gh_url:
            raise web.HTTPFound(location=gh_url)

        return web.json_response({"error": "Файл не найден"}, status=404)

    async def _options_preflight(_req: web.Request) -> web.Response:
        return web.Response(status=200)

    app = web.Application(middlewares=[cors_middleware])
    app.router.add_get("/", handle_health)
    app.router.add_get("/health", handle_health)
    app.router.add_get("/api/stats", handle_stats_api)
    app.router.add_get("/api/version", handle_version)
    app.router.add_get("/api/check-user", handle_check_user)
    app.router.add_post("/api/users/track", handle_user_track)
    app.router.add_post("/api/auth/track", handle_user_track)
    app.router.add_post("/api/users/heartbeat", handle_user_track)
    app.router.add_post("/api/request-otp", handle_request_otp)
    app.router.add_post("/api/verify-otp", handle_verify_otp)
    app.router.add_post("/api/send-email-otp", handle_send_email_otp)
    app.router.add_post("/api/verify-email-otp", handle_verify_email_otp)
    app.router.add_post("/api/account/link-email", handle_link_email)
    app.router.add_post("/api/account/link-telegram", handle_link_telegram)
    app.router.add_post("/api/account/verify-link", handle_verify_link)
    app.router.add_post("/api/set-password", handle_set_password)
    app.router.add_get("/api/public-endpoint", handle_public_endpoint)
    app.router.add_get("/api/playlist/youtube", handle_playlist_youtube)
    app.router.add_get("/api/library/sync", handle_library_sync_get)
    app.router.add_post("/api/library/sync", handle_library_sync_post)
    app.router.add_get("/api/user/library", handle_library_sync_get)
    app.router.add_post("/api/user/library", handle_library_sync_post)
    app.router.add_post("/api/feedback", handle_feedback_post)
    app.router.add_get("/api/feedback", handle_feedback_get)
    app.router.add_get("/api/avatar/{handle}", handle_serve_avatar)
    app.router.add_get("/auth/google", handle_google_auth_page)
    app.router.add_post("/api/google-complete", handle_google_complete)
    app.router.add_get("/api/oauth-status", handle_oauth_status)
    app.router.add_get("/downloads/{filename:.*}", handle_download_file)
    app.router.add_route("OPTIONS", "/{tail:.*}", _options_preflight)
    return app
