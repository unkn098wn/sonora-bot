"""Telegram OTP sessions, Email OTP dispatcher, and Google Web Auth HTML."""

import asyncio
import hmac
import json
import os
import secrets
import smtplib
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Dict, Optional, Tuple

from config_kv import (
    EMAIL_CONFIG_PATH,
    LOCKOUT_SECONDS,
    MAX_ATTEMPTS_PER_SESSION,
    MAX_STORED_SESSIONS,
    OTP_TTL_SECONDS,
    logger,
)


@dataclass
class AuthSession:
    handle: str
    code: str
    created_at: float
    session_id: str
    telegram_id: Optional[int] = None
    verified: bool = False
    failed_attempts: int = 0
    locked_until: float = 0.0

    @property
    def is_expired(self) -> bool:
        return (time.time() - self.created_at) > OTP_TTL_SECONDS

    @property
    def is_locked(self) -> bool:
        return time.time() < self.locked_until

    @property
    def remaining_seconds(self) -> int:
        return max(0, int(OTP_TTL_SECONDS - (time.time() - self.created_at)))


class SessionManager:
    """Thread-safe OTP session storage with strict verification and anti-brute-force."""

    def __init__(self):
        self._sessions: Dict[str, AuthSession] = {}
        self._handle_to_session: Dict[str, str] = {}
        self._code_to_session: Dict[str, str] = {}
        self._ip_attempts: Dict[str, Tuple[int, float]] = {}
        self._oauth_sessions: Dict[str, dict] = {}
        self._lock = asyncio.Lock()

    async def generate_otp(
        self,
        handle: str,
        telegram_id: Optional[int] = None,
        session_id: Optional[str] = None,
    ) -> AuthSession:
        async with self._lock:
            self._purge_expired_locked()

            if len(self._sessions) >= MAX_STORED_SESSIONS:
                oldest_sid = min(self._sessions, key=lambda s: self._sessions[s].created_at)
                self._remove_session_locked(oldest_sid)

            clean_handle = handle.lower().lstrip("@").strip()
            code = f"{secrets.randbelow(900000) + 100000}"
            sid = session_id or f"sonora_{clean_handle}_{secrets.token_hex(6)}"

            session = AuthSession(
                handle=clean_handle,
                code=code,
                created_at=time.time(),
                session_id=sid,
                telegram_id=telegram_id,
            )

            self._sessions[sid] = session
            self._handle_to_session[clean_handle] = sid
            self._code_to_session[code] = sid

            logger.info(f"Generated OTP for @{clean_handle} (tg_id={telegram_id}): {code}")
            return session

    async def create_or_refresh_session(
        self,
        handle: str,
        telegram_id: Optional[int] = None,
        cooldown_seconds: int = 60,
    ) -> Tuple[bool, str, int, Optional[str]]:
        async with self._lock:
            self._purge_expired_locked()
            clean_handle = handle.lower().lstrip("@").strip()
            if not clean_handle:
                return False, "Укажите имя пользователя Telegram.", 0, None

            existing_sid = self._handle_to_session.get(clean_handle)
            if existing_sid and existing_sid in self._sessions:
                existing = self._sessions[existing_sid]
                if not existing.is_expired:
                    if existing.is_locked:
                        rem_lock = max(1, int(existing.locked_until - time.time()))
                        return False, f"Слишком много попыток. Подождите {rem_lock} сек.", rem_lock, None
                    elapsed = time.time() - existing.created_at
                    if elapsed < cooldown_seconds:
                        rem_cd = max(1, int(cooldown_seconds - elapsed))
                        return False, f"Код уже сформирован. Повторный запрос через {rem_cd} сек.", rem_cd, existing.code

        session = await self.generate_otp(clean_handle, telegram_id=telegram_id)
        return True, "Код сформирован", cooldown_seconds, session.code

    async def get_latest_session(self, handle: str) -> Optional[AuthSession]:
        async with self._lock:
            self._purge_expired_locked()
            clean_handle = handle.lower().lstrip("@").strip()
            sid = self._handle_to_session.get(clean_handle)
            if sid and sid in self._sessions:
                s = self._sessions[sid]
                if not s.is_expired:
                    return s
            return None

    async def verify_otp(
        self,
        handle: str,
        code: str,
        client_ip: str = "127.0.0.1",
    ) -> Tuple[bool, str, Optional[AuthSession]]:
        """Verifies OTP using constant-time comparison with anti-brute-force lockout."""
        async with self._lock:
            self._purge_expired_locked()

            clean_handle = handle.lower().lstrip("@").strip()
            clean_code = "".join(filter(str.isdigit, str(code)))

            now = time.time()
            if client_ip in self._ip_attempts:
                attempts, reset_at = self._ip_attempts[client_ip]
                if now < reset_at:
                    if attempts >= 20:
                        return False, "Слишком много попыток с вашего IP. Подождите 1 минуту.", None
                    self._ip_attempts[client_ip] = (attempts + 1, reset_at)
                else:
                    self._ip_attempts[client_ip] = (1, now + 60.0)
            else:
                self._ip_attempts[client_ip] = (1, now + 60.0)

            sid = self._handle_to_session.get(clean_handle)
            if not sid or sid not in self._sessions:
                sid = self._code_to_session.get(clean_code)

            if not sid or sid not in self._sessions:
                return False, "Код не найден или устарел. Получите свежий код в @sonoramus1c_bot.", None

            session = self._sessions[sid]
            if session.handle != clean_handle:
                logger.warning(f"⚠ Попытка межсессионного использования кода: @{clean_handle} попытался использовать код @{session.handle}")
                return False, "Код не принадлежит данному пользователю.", None

            if session.is_expired:
                self._remove_session_locked(sid)
                return False, "Срок действия кода истёк (10 минут). Запросите новый код в боте.", None

            if session.is_locked:
                wait_sec = int(session.locked_until - now)
                return False, f"Слишком много неверных попыток. Блокировка на {wait_sec} сек.", None

            is_valid = hmac.compare_digest(session.code.encode(), clean_code.encode())

            if is_valid:
                session.verified = True
                self._remove_session_locked(sid)
                logger.info(f"✓ Успешная верификация OTP для @{clean_handle}")
                return True, "Успешно верифицировано", session

            session.failed_attempts += 1
            remaining = MAX_ATTEMPTS_PER_SESSION - session.failed_attempts
            if session.failed_attempts >= MAX_ATTEMPTS_PER_SESSION:
                session.locked_until = now + LOCKOUT_SECONDS
                logger.warning(f"⚠ Блокировка сессии {sid} (@{clean_handle}) за перебор кодов.")
                return False, f"Превышен лимит попыток. Вход заблокирован на {LOCKOUT_SECONDS // 60} минут.", None

            return False, f"Неверный код. Осталось попыток: {remaining}. Получите код в боте.", None

    def _remove_session_locked(self, sid: str):
        s = self._sessions.pop(sid, None)
        if s:
            if self._handle_to_session.get(s.handle) == sid:
                self._handle_to_session.pop(s.handle, None)
            if self._code_to_session.get(s.code) == sid:
                self._code_to_session.pop(s.code, None)

    def _purge_expired_locked(self):
        now = time.time()
        expired = [sid for sid, s in self._sessions.items() if (now - s.created_at) > OTP_TTL_SECONDS]
        for sid in expired:
            self._remove_session_locked(sid)

    def create_oauth_session(self, session_id: str, provider: str = "google"):
        self._oauth_sessions[session_id] = {
            "session_id": session_id,
            "provider": provider,
            "status": "pending",
            "created_at": time.time(),
            "user": None,
        }

    def complete_oauth_session(self, session_id: str, user_data: dict) -> bool:
        if session_id in self._oauth_sessions:
            self._oauth_sessions[session_id]["status"] = "authorized"
            self._oauth_sessions[session_id]["user"] = user_data
            return True
        return False

    def get_oauth_session(self, session_id: str) -> Optional[dict]:
        return self._oauth_sessions.get(session_id)

    async def background_janitor(self):
        while True:
            try:
                await asyncio.sleep(30)
                async with self._lock:
                    self._purge_expired_locked()
                    now = time.time()
                    expired_ips = [ip for ip, (_, r) in self._ip_attempts.items() if now > r]
                    for ip in expired_ips:
                        self._ip_attempts.pop(ip, None)
                    expired_oauth = [sid for sid, o in self._oauth_sessions.items() if (now - o["created_at"]) > 900]
                    for sid in expired_oauth:
                        self._oauth_sessions.pop(sid, None)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Janitor error: {e}")


session_manager = SessionManager()


class EmailService:
    """Universal Email Dispatcher supporting Resend API (HTTP REST) and SMTP
    with auto-detection for Gmail, Yandex, Mail.ru, and runtime persistence.
    """

    def __init__(self, config_file: str = EMAIL_CONFIG_PATH):
        self.config_file = config_file
        self.resend_api_key = os.getenv("RESEND_API_KEY", "").strip()
        self.resend_from = os.getenv("RESEND_FROM", "").strip() or "Sonora Music <onboarding@resend.dev>"

        self.host = os.getenv("SMTP_HOST", "").strip()
        self.port = int(os.getenv("SMTP_PORT", "0") or "0")
        self.user = os.getenv("SMTP_USER", "").strip()
        self.password = os.getenv("SMTP_PASSWORD", "").strip()
        self.from_name = os.getenv("SMTP_FROM_NAME", "Sonora Music").strip()
        self.from_email = os.getenv("SMTP_FROM_EMAIL", "").strip() or self.user

        self._load_config()
        self._auto_detect()

    def _load_config(self):
        if os.path.isfile(self.config_file):
            try:
                with open(self.config_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    if data.get("resend_api_key"):
                        self.resend_api_key = str(data["resend_api_key"]).strip()
                    if data.get("resend_from"):
                        self.resend_from = str(data["resend_from"]).strip()
                    if data.get("smtp_host"):
                        self.host = str(data["smtp_host"]).strip()
                    if data.get("smtp_port"):
                        self.port = int(data["smtp_port"])
                    if data.get("smtp_user"):
                        self.user = str(data["smtp_user"]).strip()
                    if data.get("smtp_password"):
                        self.password = str(data["smtp_password"]).strip()
                    if data.get("smtp_from_name"):
                        self.from_name = str(data["smtp_from_name"]).strip()
                    if data.get("smtp_from_email"):
                        self.from_email = str(data["smtp_from_email"]).strip()
            except Exception as e:
                logger.error(f"Failed to load email config from {self.config_file}: {e}")

    def save_config(self):
        try:
            os.makedirs(os.path.dirname(self.config_file), exist_ok=True)
            data = {
                "resend_api_key": self.resend_api_key,
                "resend_from": self.resend_from,
                "smtp_host": self.host,
                "smtp_port": self.port,
                "smtp_user": self.user,
                "smtp_password": self.password,
                "smtp_from_name": self.from_name,
                "smtp_from_email": self.from_email,
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
            with open(self.config_file, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            logger.info(f"Saved email configuration to {self.config_file}")

            if self.resend_api_key:
                os.environ["RESEND_API_KEY"] = self.resend_api_key
            if self.resend_from:
                os.environ["RESEND_FROM"] = self.resend_from
            if self.host:
                os.environ["SMTP_HOST"] = self.host
            if self.port:
                os.environ["SMTP_PORT"] = str(self.port)
            if self.user:
                os.environ["SMTP_USER"] = self.user
            if self.password:
                os.environ["SMTP_PASSWORD"] = self.password
        except Exception as e:
            logger.error(f"Failed to save email config: {e}")

    def configure_resend(self, api_key: str, from_email: Optional[str] = None):
        self.resend_api_key = api_key.strip()
        if from_email and from_email.strip():
            self.resend_from = from_email.strip()
        self.save_config()

    def configure_smtp(
        self,
        host: str,
        port: int,
        user: str,
        password: str,
        from_name: Optional[str] = None,
        from_email: Optional[str] = None,
    ):
        self.host = host.strip()
        self.port = port
        self.user = user.strip()
        self.password = password.strip()
        if from_name:
            self.from_name = from_name.strip()
        if from_email:
            self.from_email = from_email.strip()
        self._auto_detect()
        self.save_config()

    def reset_config(self):
        self.resend_api_key = ""
        self.host = ""
        self.port = 0
        self.user = ""
        self.password = ""
        if os.path.isfile(self.config_file):
            try:
                os.remove(self.config_file)
            except Exception:
                pass
        self._auto_detect()

    def _auto_detect(self):
        if self.user and not self.host:
            domain = self.user.split("@")[-1].lower() if "@" in self.user else ""
            if "gmail.com" in domain:
                self.host = "smtp.gmail.com"
                self.port = 587
            elif any(y in domain for y in ("yandex.ru", "ya.ru", "yandex.com")):
                self.host = "smtp.yandex.ru"
                self.port = 465
            elif any(m in domain for m in ("mail.ru", "inbox.ru", "bk.ru", "list.ru")):
                self.host = "smtp.mail.ru"
                self.port = 465
            elif any(o in domain for o in ("outlook.com", "hotmail.com")):
                self.host = "smtp.office365.com"
                self.port = 587
        if not self.port and self.host:
            self.port = 465 if ("yandex" in self.host or "mail.ru" in self.host) else 587
        if not self.from_email and self.user:
            self.from_email = self.user

    @property
    def is_resend_configured(self) -> bool:
        return bool(self.resend_api_key)

    @property
    def is_smtp_configured(self) -> bool:
        return bool(self.host and self.user and self.password)

    @property
    def is_configured(self) -> bool:
        return self.is_resend_configured or self.is_smtp_configured

    def _build_html_template(self, code: str) -> str:
        return f"""<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
</head>
<body style="margin:0;padding:28px 12px;background:#080A0E;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;">
  <div style="max-width:440px;margin:0 auto;background:#10131A;border:1px solid rgba(255,255,255,0.12);border-radius:24px;padding:36px 28px;text-align:center;box-shadow:0 24px 60px rgba(0,0,0,0.8);">
    <div style="display:inline-block;width:56px;height:56px;line-height:56px;border-radius:18px;background:linear-gradient(135deg,#00E5FF,#0077FF);color:#FFFFFF;font-size:26px;font-weight:900;margin-bottom:16px;">S</div>
    <h1 style="margin:0 0 6px 0;color:#FFFFFF;font-size:22px;font-weight:900;letter-spacing:4px;">SONORA</h1>
    <p style="margin:0 0 24px 0;color:#8F96A3;font-size:13px;letter-spacing:0.4px;">Hi-Fi стриминг нового поколения</p>
    <div style="background:#06080C;border:1px solid rgba(0,229,255,0.35);border-radius:16px;padding:22px;margin-bottom:24px;">
      <div style="color:#8F96A3;font-size:11px;text-transform:uppercase;letter-spacing:1.5px;margin-bottom:8px;">Ваш код подтверждения</div>
      <div style="color:#00E5FF;font-size:38px;font-weight:900;letter-spacing:12px;font-family:Consolas,Monaco,monospace;">{code}</div>
    </div>
    <p style="margin:0 0 16px 0;color:#FFFFFF;font-size:13px;line-height:1.5;">Введите этот код в приложении Sonora для входа в свой аккаунт.</p>
    <p style="margin:0;color:#6C7584;font-size:11.5px;line-height:1.4;">Срок действия: <b>10 минут</b>.<br>Если вы не отправляли запрос, просто проигнорируйте письмо.</p>
  </div>
</body>
</html>"""

    @staticmethod
    def _build_plain_text(code: str) -> str:
        return (
            f"Здравствуйте!\n\n"
            f"Ваш код подтверждения для входа в Sonora Music:\n"
            f"{code}\n\n"
            f"Код действителен в течение 10 минут.\n"
            f"Если вы не запрашивали данный код, проигнорируйте это письмо.\n\n"
            f"— Команда Sonora Music"
        )

    def _send_resend_sync(self, to_email: str, code: str) -> Tuple[bool, str]:
        if not self.resend_api_key:
            return False, "Resend API key is not configured"
        try:
            sender = self.resend_from
            if "@" not in sender:
                sender = f"{sender} <onboarding@resend.dev>"
            body = {
                "from": sender,
                "to": [to_email],
                "subject": f"Sonora Music — Код подтверждения: {code}",
                "html": self._build_html_template(code),
                "text": self._build_plain_text(code),
            }
            req = urllib.request.Request(
                "https://api.resend.com/emails",
                data=json.dumps(body).encode("utf-8"),
                headers={
                    "Authorization": f"Bearer {self.resend_api_key}",
                    "Content-Type": "application/json",
                    "User-Agent": "Sonora-Music-Bot/2.9.0",
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=12) as resp:
                raw_read = resp.read()
                resp_text = raw_read.decode("utf-8") if isinstance(raw_read, bytes) else str(raw_read)
                resp_json = json.loads(resp_text) if isinstance(resp_text, str) and resp_text else {}
                logger.info(f"Successfully sent OTP email to {to_email} via Resend API (id: {resp_json.get('id')})")
                return True, "Письмо с кодом успешно отправлено на почту через Resend API."
        except urllib.error.HTTPError as he:
            err_body = he.read().decode("utf-8", errors="ignore")
            logger.error(f"Resend HTTP error ({he.code}): {err_body}")
            try:
                err_json = json.loads(err_body)
                err_msg = err_json.get("message") or err_json.get("error") or err_body
            except Exception:
                err_msg = err_body
            return False, f"Resend API Error ({he.code}): {err_msg}"
        except Exception as e:
            logger.error(f"Resend send exception to {to_email}: {e}")
            return False, f"Resend Exception: {e}"

    def _send_smtp_sync(self, to_email: str, code: str) -> Tuple[bool, str]:
        if not self.is_smtp_configured:
            return False, "SMTP не настроен полностью (требуются host, user, password)."
        try:
            msg = MIMEMultipart("alternative")
            msg["Subject"] = f"Sonora Music — Код подтверждения: {code}"
            msg["From"] = f"{self.from_name} <{self.from_email}>" if self.from_name else self.from_email
            msg["To"] = to_email
            msg.attach(MIMEText(self._build_plain_text(code), "plain", "utf-8"))
            msg.attach(MIMEText(self._build_html_template(code), "html", "utf-8"))

            if self.port == 465:
                with smtplib.SMTP_SSL(self.host, self.port, timeout=12) as server:
                    server.login(self.user, self.password)
                    server.send_message(msg)
            else:
                with smtplib.SMTP(self.host, self.port, timeout=12) as server:
                    server.ehlo()
                    server.starttls()
                    server.ehlo()
                    server.login(self.user, self.password)
                    server.send_message(msg)

            logger.info(f"Successfully sent OTP email to {to_email} via SMTP {self.host}:{self.port}")
            return True, "Письмо с кодом успешно отправлено на почту через SMTP."
        except Exception as e:
            logger.error(f"Failed to send email to {to_email} via SMTP ({self.host}:{self.port}): {e}")
            return False, f"Ошибка отправки через SMTP ({e})."

    def _send_sync(self, to_email: str, code: str) -> Tuple[bool, str]:
        if self.is_resend_configured:
            ok, msg = self._send_resend_sync(to_email, code)
            if ok:
                return True, msg
            logger.warning(f"Resend attempt failed: {msg}. Checking SMTP fallback...")
            if self.is_smtp_configured:
                smtp_ok, smtp_msg = self._send_smtp_sync(to_email, code)
                if smtp_ok:
                    return True, smtp_msg
            return False, msg

        if self.is_smtp_configured:
            return self._send_smtp_sync(to_email, code)

        logger.info(
            "\n" + "=" * 60
            + f"\n[DEMO EMAIL OTP] No Resend API key or SMTP configured."
            + f"\nTarget Email: {to_email}"
            + f"\nVerification Code: [{code}]"
            + "\nValid for 10 minutes."
            + "\n(Configure via /set_email in Sonora Telegram Bot)"
            + "\n" + "=" * 60
        )
        return True, f"Код подтверждения сгенерирован: {code} (демо-режим сервера)"

    async def send_otp(self, to_email: str, code: str) -> Tuple[bool, str]:
        return await asyncio.to_thread(self._send_sync, to_email, code)


email_service = EmailService()


@dataclass
class EmailOtpSession:
    email: str
    code: str
    created_at: float
    failed_attempts: int = 0
    locked_until: float = 0.0

    @property
    def is_expired(self) -> bool:
        return (time.time() - self.created_at) > 600.0

    @property
    def is_locked(self) -> bool:
        return time.time() < self.locked_until

    @property
    def cooldown_seconds(self) -> int:
        return max(0, int(60.0 - (time.time() - self.created_at)))


class EmailOtpManager:
    """Manages 6-digit email OTP sessions with rate limits, lockouts and constant-time checks."""

    def __init__(self):
        self._sessions: Dict[str, EmailOtpSession] = {}
        self._lock = asyncio.Lock()

    async def create_or_refresh_otp(self, email: str) -> Tuple[bool, str, int, Optional[str]]:
        clean_email = email.lower().strip()
        async with self._lock:
            existing = self._sessions.get(clean_email)
            if existing and not existing.is_expired:
                if existing.is_locked:
                    rem = int(existing.locked_until - time.time())
                    return False, f"Слишком много попыток. Подождите {rem} сек.", rem, None
                if existing.cooldown_seconds > 0:
                    return (
                        False,
                        f"Код уже отправлен. Повторный запрос через {existing.cooldown_seconds} сек.",
                        existing.cooldown_seconds,
                        existing.code,
                    )

            code = f"{secrets.randbelow(900000) + 100000}"
            self._sessions[clean_email] = EmailOtpSession(
                email=clean_email,
                code=code,
                created_at=time.time(),
            )
            return True, "Код сформирован", 60, code

    async def verify_otp(self, email: str, input_code: str) -> Tuple[bool, str]:
        clean_email = email.lower().strip()
        clean_code = "".join(filter(str.isdigit, input_code.strip()))

        async with self._lock:
            session = self._sessions.get(clean_email)
            if not session:
                return False, "Код подтверждения не запрашивался или срок действия истёк."
            if session.is_expired:
                del self._sessions[clean_email]
                return False, "Срок действия кода истёк. Запросите новый код."
            if session.is_locked:
                rem = int(session.locked_until - time.time())
                return False, f"Превышено число попыток ввода. Подождите {rem} сек."

            if secrets.compare_digest(session.code, clean_code):
                del self._sessions[clean_email]
                return True, "Код успешно подтверждён"

            session.failed_attempts += 1
            if session.failed_attempts >= 5:
                session.locked_until = time.time() + 300.0
                return False, "Неверный код. Аккаунт временно заблокирован на 5 минут из соображений безопасности."
            return False, f"Неверный код подтверждения. Осталось попыток: {5 - session.failed_attempts}"

    async def get_active_otp(self, email: str) -> Optional[str]:
        clean_email = email.lower().strip()
        async with self._lock:
            s = self._sessions.get(clean_email)
            if s and not s.is_expired and not s.is_locked:
                return s.code
            return None


email_otp_manager = EmailOtpManager()


GOOGLE_AUTH_PAGE_HTML = """<!DOCTYPE html>
<html lang="ru">
<head>
  <meta charset="utf-8">
  <title>Sonora Music — Авторизация Google</title>
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <style>
    * { margin: 0; padding: 0; box-sizing: border-box; font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; }
    body { background: #080A0F; color: #FFFFFF; min-height: 100vh; display: flex; align-items: center; justify-content: center; padding: 20px; }
    .card { background: #12151D; border: 1px solid rgba(255,255,255,0.12); border-radius: 24px; width: 100%; max-width: 440px; padding: 36px 30px; box-shadow: 0 20px 50px rgba(0,0,0,0.8); text-align: center; }
    .logo-badge { display: inline-flex; align-items: center; justify-content: center; width: 64px; height: 64px; background: #FFFFFF; border-radius: 20px; box-shadow: 0 8px 24px rgba(0,0,0,0.4); margin-bottom: 20px; }
    .logo-badge svg { width: 36px; height: 36px; }
    h1 { font-size: 22px; font-weight: 800; margin-bottom: 8px; color: #FFFFFF; }
    p.sub { font-size: 13px; color: #94A3B8; margin-bottom: 24px; line-height: 1.5; }
    .btn-google-official {
      width: 100%; padding: 14px; border-radius: 12px; border: 1px solid rgba(255,255,255,0.2);
      font-size: 14px; font-weight: 700; cursor: pointer; transition: 0.2s; display: flex;
      align-items: center; justify-content: center; gap: 10px; background: #FFFFFF; color: #1F2937;
      text-decoration: none; margin-bottom: 16px;
    }
    .btn-google-official:hover { background: #F1F5F9; }
    .input-field { width: 100%; background: rgba(0,0,0,0.5); border: 1px solid rgba(255,255,255,0.18); border-radius: 12px; padding: 13px 15px; color: #FFF; font-size: 13px; margin-bottom: 12px; outline: none; }
    .input-field:focus { border-color: #4285F4; }
    .btn-submit { width: 100%; padding: 14px; border-radius: 12px; border: none; font-size: 14px; font-weight: 700; cursor: pointer; transition: 0.2s; display: flex; align-items: center; justify-content: center; gap: 10px; background: #4285F4; color: #FFFFFF; margin-top: 6px; }
    .btn-submit:hover { background: #3367D6; }
    .success-box { display: none; padding: 20px 0; }
    .success-icon { width: 68px; height: 68px; border-radius: 50%; background: #10B981; color: white; display: inline-flex; align-items: center; justify-content: center; font-size: 36px; margin-bottom: 16px; }
  </style>
</head>
<body>
  <div class="card">
    <div id="authForm">
      <div class="logo-badge">
        <svg viewBox="0 0 24 24">
          <path fill="#4285F4" d="M22.56 12.25c0-.78-.07-1.53-.2-2.25H12v4.26h5.92c-.26 1.37-1.04 2.53-2.21 3.31v2.77h3.57c2.08-1.92 3.28-4.74 3.28-8.09z"/>
          <path fill="#34A853" d="M12 23c2.97 0 5.46-.98 7.28-2.66l-3.57-2.77c-.98.66-2.23 1.06-3.71 1.06-2.86 0-5.29-1.93-6.16-4.53H2.18v2.84C3.99 20.53 7.7 23 12 23z"/>
          <path fill="#FBBC05" d="M5.84 14.09c-.22-.66-.35-1.36-.35-2.09s.13-1.43.35-2.09V7.06H2.18C1.43 8.55 1 10.22 1 12s.43 3.45 1.18 4.94l2.85-2.22.81-.63z"/>
          <path fill="#EA4335" d="M12 5.38c1.62 0 3.06.56 4.21 1.64l3.15-3.15C17.45 2.09 14.97 1 12 1 7.7 1 3.99 3.47 2.18 7.06l3.66 2.84c.87-2.6 3.3-4.52 6.16-4.52z"/>
        </svg>
      </div>
      <h1>Вход через Google</h1>
      <p class="sub">Вход в приложение <b>Sonora Music Desktop</b> через ваш личный Google аккаунт.</p>
      <a href="https://accounts.google.com/signin/v2/identifier?service=lso&flowName=GlifWebSignIn" target="_blank" class="btn-google-official">
        <svg style="width: 20px; height: 20px;" viewBox="0 0 24 24"><path fill="#4285F4" d="M22.56 12.25c0-.78-.07-1.53-.2-2.25H12v4.26h5.92c-.26 1.37-1.04 2.53-2.21 3.31v2.77h3.57c2.08-1.92 3.28-4.74 3.28-8.09z"/><path fill="#34A853" d="M12 23c2.97 0 5.46-.98 7.28-2.66l-3.57-2.77c-.98.66-2.23 1.06-3.71 1.06-2.86 0-5.29-1.93-6.16-4.53H2.18v2.84C3.99 20.53 7.7 23 12 23z"/><path fill="#FBBC05" d="M5.84 14.09c-.22-.66-.35-1.36-.35-2.09s.13-1.43.35-2.09V7.06H2.18C1.43 8.55 1 10.22 1 12s.43 3.45 1.18 4.94l2.85-2.22.81-.63z"/><path fill="#EA4335" d="M12 5.38c1.62 0 3.06.56 4.21 1.64l3.15-3.15C17.45 2.09 14.97 1 12 1 7.7 1 3.99 3.47 2.18 7.06l3.66 2.84c.87-2.6 3.3-4.52 6.16-4.52z"/></svg>
        Войти на accounts.google.com
      </a>
      <div style="font-size: 11px; color: #64748B; margin: 14px 0 10px; font-weight: 600;">ВАШИ ДАННЫЕ GOOGLE ДЛЯ ПРИЛОЖЕНИЯ</div>
      <input type="text" id="customName" class="input-field" placeholder="Ваше имя (необязательно, по умолчанию user_XXXX)">
      <input type="email" id="customEmail" class="input-field" placeholder="Ваш Google Email (например: name@gmail.com)" required>
      <button class="btn-submit" onclick="submitAuth()">Подтвердить вход в Sonora</button>
    </div>
    <div id="successBox" class="success-box">
      <div class="success-icon">✓</div>
      <h1>Вход выполнен!</h1>
      <p class="sub" id="successDesc">Вы успешно авторизованы в Sonora Music.</p>
      <div style="font-size: 12px; color: #10B981; font-weight: 700; margin-top: 14px;">Приложение автоматически переключилось в ваш профиль. Вы можете закрыть эту вкладку.</div>
    </div>
  </div>
  <script>
    const urlParams = new URLSearchParams(window.location.search);
    const sessionId = urlParams.get('session_id') || 'demo_session';
    async function submitAuth() {
      const email = document.getElementById('customEmail').value.trim();
      if (!email || !email.includes('@')) {
        alert('Пожалуйста, укажите ваш Google Email адрес.');
        return;
      }
      const emailPrefix = email.split('@')[0].replace(/[^a-zA-Z0-9_]/g, '');
      const name = document.getElementById('customName').value.trim() || ('user_' + (emailPrefix || 'guest'));
      const avatarUrl = 'https://ui-avatars.com/api/?name=' + encodeURIComponent(name) + '&background=4285F4&color=fff&size=512';
      try {
        const resp = await fetch('/api/google-complete', {
          method: 'POST',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({ session_id: sessionId, email: email, name: name, avatar_url: avatarUrl })
        });
        const res = await resp.json();
        if (res.success) {
          document.getElementById('authForm').style.display = 'none';
          const desc = document.getElementById('successDesc');
          desc.textContent = '';
          desc.append('Вы вошли как ');
          const b = document.createElement('b');
          b.textContent = name;
          desc.append(b, ' (' + email + ').');
          document.getElementById('successBox').style.display = 'block';
        } else {
          alert('Ошибка: ' + res.error);
        }
      } catch (e) {
        alert('Ошибка связи с сервисом: ' + e);
      }
    }
  </script>
</body>
</html>
"""
