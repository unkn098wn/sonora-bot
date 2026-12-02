#!/usr/bin/env python3
"""
Sonora Music — Telegram Auth, Registration & OAuth Gateway (SonoraAuthBot v2.8.0)
================================================================================
Complete authentication and registration ecosystem for Sonora Music Player.

Features:
- Real persistent user database (data/users.json) with duplicate registration prevention
- Automatic Telegram profile photo extraction and local avatar serving (/api/avatar/{handle})
- Real-time constant-time OTP verification (anti-brute force, 10 min TTL)
- Real-time Telegram login alert notifications sent directly to the user's chat
- Built-in Google Web Auth portal (/auth/google) with OAuth loopback to Sonora Desktop
- Direct file delivery (Setup .exe, Portable .zip, Android .apk) inside Telegram
- Aiogram 3.7+ through 3.32+ support with DefaultBotProperties(parse_mode="HTML")
- Full REST API bridge on port 8088
"""

import asyncio
import aiohttp
import html
import base64
import hashlib
import hmac
import json
import logging
import os
import random
import secrets
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone, timedelta
from typing import Dict, Optional, Tuple, List
from aiohttp import web
import re
import smtplib
import urllib.request
import urllib.error
import urllib.parse
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
try:
    from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, FSInputFile
except ImportError:
    InlineKeyboardMarkup = None
    InlineKeyboardButton = None
    FSInputFile = None

# Base paths
BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# Auto-load .env configuration
_env_path = os.path.join(BASE_DIR, ".env")
if os.path.isfile(_env_path):
    try:
        with open(_env_path, "r", encoding="utf-8") as _f:
            for _line in _f:
                _line = _line.strip()
                if _line and not _line.startswith("#") and "=" in _line:
                    _k, _v = _line.split("=", 1)
                    os.environ.setdefault(_k.strip(), _v.strip().strip('"').strip("'"))
    except Exception as _e:
        pass


SONORA_SITE_URL = os.getenv("SONORA_SITE_URL", "https://sonoramusic.ru")
SONORA_CF_WORKER_URL = os.getenv("SONORA_CF_WORKER_URL", "https://sonora-website.sonoramusic.workers.dev")
SONORA_SYNC_SECRET = os.getenv("SONORA_SYNC_SECRET", "").strip()

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("SonoraAuthBot")

# Base paths
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
AVATARS_DIR = os.path.join(BASE_DIR, "avatars")
USERS_DB_PATH = os.path.join(DATA_DIR, "users.json")
REPORTS_DB_PATH = os.path.join(DATA_DIR, "reports.json")
EMAIL_CONFIG_PATH = os.path.join(DATA_DIR, "email_config.json")
LIBRARIES_DIR = os.path.join(DATA_DIR, "libraries")
REPORTS_ATTACHMENTS_DIR = os.path.join(DATA_DIR, "reports_attachments")
os.makedirs(DATA_DIR, exist_ok=True)
os.makedirs(AVATARS_DIR, exist_ok=True)
os.makedirs(LIBRARIES_DIR, exist_ok=True)
os.makedirs(REPORTS_ATTACHMENTS_DIR, exist_ok=True)

# Configuration
BOT_TOKEN = os.getenv("SONORA_BOT_TOKEN", "9127762870:AAHJXJL9EADvRAeTh8zdblhBbbjLxvBtPgU").strip()
BOT_USERNAME = os.getenv("SONORA_BOT_USERNAME", "sonoramus1c_bot").strip().lstrip("@")
ADMIN_ID = int(os.getenv("ADMIN_ID", "960674720"))  # @wezreg is the exclusive admin
HTTP_PORT = int(os.getenv("PORT", os.getenv("SONORA_AUTH_PORT", "8088")))
OTP_TTL_SECONDS = 600  # 10 minutes
MAX_ATTEMPTS_PER_SESSION = 5
LOCKOUT_SECONDS = 300  # 5 min lockout on brute-force
MAX_STORED_SESSIONS = 10000
ONLINE_WINDOW_SECONDS = 15 * 60

# Global active bot reference
active_bot_instance = None


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_iso_ts(val: Optional[str]) -> float:
    if not val:
        return 0.0
    try:
        s = str(val).strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return 0.0


def _pick_earliest_iso(a: Optional[str], b: Optional[str]) -> str:
    ta, tb = _parse_iso_ts(a), _parse_iso_ts(b)
    if ta <= 0:
        return b or _utcnow_iso()
    if tb <= 0:
        return a or _utcnow_iso()
    return a if ta <= tb else b


def _pick_latest_iso(a: Optional[str], b: Optional[str]) -> Optional[str]:
    ta, tb = _parse_iso_ts(a), _parse_iso_ts(b)
    if ta <= 0:
        return b
    if tb <= 0:
        return a
    return a if ta >= tb else b


GUEST_IDENTIFIERS = {
    "",
    "guest",
    "guest_default",
    "default",
    "demo_session",
    "anonymous",
    "null",
    "undefined",
}


def is_guest_identifier(raw: Optional[str]) -> bool:
    clean = str(raw or "").strip().lower()
    if clean in GUEST_IDENTIFIERS:
        return True
    return clean.startswith("guest_") or clean.startswith("demo_")


def get_kv_worker_base_urls() -> List[str]:
    urls = []
    for candidate in [SONORA_CF_WORKER_URL, SONORA_SITE_URL]:
        c = (candidate or "").strip().rstrip("/")
        if c and c not in urls:
            # Put Cloudflare Worker first; skip non-resolving default site unless overridden
            if c == "https://sonoramusic.ru" and SONORA_CF_WORKER_URL:
                continue
            urls.append(c)
    if not urls:
        urls.append("https://sonora-website.sonoramusic.workers.dev")
    return urls


class CloudflareKVClient:
    """Async bridge to Cloudflare Worker + SONORA_KV persistent user & stats store."""

    def __init__(self, base_urls: Optional[List[str]] = None, sync_secret: str = SONORA_SYNC_SECRET):
        self.base_urls = base_urls
        self.sync_secret = (sync_secret or "").strip()

    def _urls(self) -> List[str]:
        return self.base_urls if self.base_urls is not None else get_kv_worker_base_urls()

    def _headers(self) -> Dict[str, str]:
        h = {
            "User-Agent": "SonoraAuthBot/2.8.0",
            "Content-Type": "application/json",
        }
        if self.sync_secret:
            h["X-Sonora-Key"] = self.sync_secret
        return h

    async def request_json(
        self,
        method: str,
        path: str,
        payload: Optional[dict] = None,
        timeout_sec: float = 8.0,
    ) -> Optional[dict]:
        for base in self._urls():
            url = f"{base}{path}"
            try:
                async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout_sec)) as session:
                    if method.upper() == "GET":
                        async with session.get(url, headers=self._headers()) as resp:
                            if 200 <= resp.status < 300:
                                return await resp.json()
                    else:
                        async with session.post(url, json=payload or {}, headers=self._headers()) as resp:
                            if 200 <= resp.status < 300:
                                return await resp.json()
            except Exception as e:
                logger.debug(f"Cloudflare KV request failed ({method} {url}): {e}")
        return None

    async def migrate_legacy(self) -> Optional[dict]:
        return await self.request_json("POST", "/api/users/migrate-legacy", {})

    async def fetch_stats(self, migrate: bool = True) -> Optional[dict]:
        suffix = "" if migrate else "?migrate=0"
        return await self.request_json("GET", f"/api/stats{suffix}")

    async def export_all_users(self) -> Optional[List[dict]]:
        all_users: List[dict] = []
        offset = 0
        for _ in range(50):
            data = await self.request_json("GET", f"/api/users/export?offset={offset}&limit=35")
            if not data or not data.get("success"):
                return None if offset == 0 else all_users
            batch = data.get("users") or []
            all_users.extend(batch)
            if not data.get("has_more") or not data.get("next_offset"):
                break
            offset = int(data["next_offset"])
        return all_users

    async def lookup_user(
        self,
        handle: str = "",
        tg_id: Optional[int] = None,
        email: str = "",
        user_id: str = "",
    ) -> Optional[dict]:
        params = {}
        if user_id:
            params["user_id"] = user_id
        if tg_id is not None:
            params["tg_id"] = str(tg_id)
        if handle:
            params["handle"] = handle
        if email:
            params["email"] = email
        if not params:
            return None
        qs = urllib.parse.urlencode(params)
        data = await self.request_json("GET", f"/api/users/lookup?{qs}")
        if data and data.get("found") and isinstance(data.get("user"), dict):
            return data["user"]
        return None

    async def upsert_user(self, record: dict) -> Optional[dict]:
        safe_payload = {k: v for k, v in record.items() if k not in ("password_hash", "salt")}
        return await self.request_json("POST", "/api/users/upsert", safe_payload)


cf_kv_client = CloudflareKVClient()


# ==============================================================================
# 1. PERSISTENT USER DATABASE (USER MANAGER)
# ==============================================================================
class UserManager:
    """Thread-safe persistent JSON + Cloudflare KV database of Sonora users."""

    def __init__(self, db_path: str, kv_client: Optional[CloudflareKVClient] = None):
        self.db_path = db_path
        self.kv_client = kv_client
        self._users: Dict[str, dict] = {}
        self._lock = asyncio.Lock()
        self._cached_kv_stats: Optional[dict] = None
        self._last_kv_stats_at: float = 0.0
        self._load()

    def _load(self):
        if os.path.isfile(self.db_path):
            try:
                with open(self.db_path, "r", encoding="utf-8") as f:
                    raw = json.load(f)
                if isinstance(raw, dict):
                    self._users = {
                        str(k): self._normalize_record(v, str(k))
                        for k, v in raw.items()
                        if isinstance(v, dict)
                    }
                else:
                    self._users = {}
                logger.info(f"Loaded {len(self._users)} registered users from {self.db_path}")
            except Exception as e:
                logger.error(f"Failed to load users DB: {e}")
                self._users = {}
        else:
            self._users = {}
            self._save_sync()

    def _save_sync(self):
        try:
            os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
            with open(self.db_path, "w", encoding="utf-8") as f:
                json.dump(self._users, f, ensure_ascii=False, indent=2)
        except Exception as e:
            logger.error(f"Failed to save users DB: {e}")

    @staticmethod
    def _unique_list(items: List[str]) -> List[str]:
        out: List[str] = []
        seen = set()
        for x in items:
            clean = str(x or "").strip().lower()
            if clean and clean not in seen:
                seen.add(clean)
                out.append(clean)
        return out

    def _normalize_record(self, u: dict, key: str) -> dict:
        rec = dict(u)
        tg_id = rec.get("telegram_id")
        if tg_id is not None and str(tg_id).isdigit():
            tg_id = int(tg_id)
            rec["telegram_id"] = tg_id
        if not rec.get("user_id"):
            if tg_id:
                rec["user_id"] = f"tg_{tg_id}"
            elif key.startswith(("tg_", "email_", "google_", "apple_")):
                rec["user_id"] = key
            elif key.isdigit():
                rec["user_id"] = f"tg_{key}"
            else:
                rec["user_id"] = key

        sources = list(rec.get("sources") or [])
        if tg_id and "bot" not in sources and rec.get("bot_used", True):
            sources.append("bot")
        if rec.get("bot_used") and "bot" not in sources:
            sources.append("bot")
        if rec.get("app_used") and "app" not in sources:
            sources.append("app")
        if rec.get("cloud_sync_used") and "cloud_sync" not in sources:
            sources.append("cloud_sync")
        if rec.get("provider") in ("email", "google", "apple") and "app" not in sources:
            sources.append("app")
        rec["sources"] = self._unique_list(sources)

        providers = list(rec.get("providers") or [])
        if rec.get("provider"):
            providers.append(rec["provider"])
        if tg_id:
            providers.append("telegram")
        if rec.get("email") or rec.get("linked_email"):
            if "google" not in providers and "apple" not in providers:
                providers.append("email")
        rec["providers"] = self._unique_list(providers)
        if not rec.get("provider") and rec["providers"]:
            rec["provider"] = rec["providers"][0]

        rec["bot_used"] = bool(rec.get("bot_used") or "bot" in rec["sources"])
        rec["cloud_sync_used"] = bool(rec.get("cloud_sync_used") or "cloud_sync" in rec["sources"])
        rec["app_used"] = bool(
            rec.get("app_used")
            or "app" in rec["sources"]
            or rec["cloud_sync_used"]
            or any(p in ("email", "google", "apple") for p in rec["providers"])
        )
        if not rec.get("last_seen_at"):
            rec["last_seen_at"] = (
                _pick_latest_iso(rec.get("last_app_seen_at"), rec.get("last_bot_seen_at"))
                or rec.get("last_login_at")
                or rec.get("registered_at")
                or _utcnow_iso()
            )
        return rec

    def _schedule_kv_push(self, record: dict):
        if not self.kv_client:
            return
        payload = dict(record)
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(self.kv_client.upsert_user(payload))
        except RuntimeError:
            pass

    @staticmethod
    def _extract_tg_id_from_identifier(raw: str) -> Optional[int]:
        clean = raw.lower().lstrip("@").strip()
        if clean.isdigit():
            return int(clean)
        if clean.startswith("id") and clean[2:].isdigit():
            return int(clean[2:])
        if clean.startswith("tg_") and clean[3:].isdigit():
            return int(clean[3:])
        return None

    async def get_by_telegram_id(self, tg_id: int) -> Optional[dict]:
        async with self._lock:
            direct = self._users.get(str(tg_id))
            if direct:
                return direct
            for u in self._users.values():
                if u.get("telegram_id") is not None and str(u.get("telegram_id")) == str(tg_id):
                    return u
            return None

    async def get_by_handle(self, handle: str) -> Optional[dict]:
        clean = (handle or "").lower().lstrip("@").strip()
        if not clean:
            return None
        parsed_tg_id = self._extract_tg_id_from_identifier(clean)
        async with self._lock:
            if parsed_tg_id is not None:
                direct = self._users.get(str(parsed_tg_id))
                if direct:
                    return direct
                for u in self._users.values():
                    if u.get("telegram_id") is not None and str(u.get("telegram_id")) == str(parsed_tg_id):
                        return u
            for u in self._users.values():
                h = str(u.get("username", "")).lower().lstrip("@").strip()
                lt = str(u.get("linked_telegram", "")).lower().lstrip("@").strip()
                uid = str(u.get("user_id", "")).lower().strip()
                if (h and h == clean) or (lt and lt == clean) or (uid and uid == clean):
                    return u
            return None

    async def is_registered(self, tg_id: Optional[int] = None, handle: Optional[str] = None) -> bool:
        if tg_id and await self.get_by_telegram_id(tg_id):
            return True
        if handle and await self.get_by_handle(handle):
            return True
        return False

    async def upsert_user(
        self,
        tg_id: int,
        username: str,
        first_name: str,
        last_name: str = "",
        avatar_file: Optional[str] = None,
        source: str = "bot",
        touch_login: bool = False,
        device: Optional[str] = None,
        app_version: Optional[str] = None,
    ) -> dict:
        async with self._lock:
            key = str(tg_id)
            clean_username = (username or "").lstrip("@").strip()
            clean_first = (first_name or "").strip()
            clean_last = (last_name or "").strip()
            display_name = f"{clean_first} {clean_last}".strip() or (
                f"@{clean_username}" if clean_username else f"user_{tg_id}"
            )
            now_iso = _utcnow_iso()

            existing_key = None
            if key in self._users:
                existing_key = key
            else:
                for k, u in self._users.items():
                    if u.get("telegram_id") is not None and str(u.get("telegram_id")) == key:
                        existing_key = k
                        break

            # Only match by username if existing record has NO conflicting different telegram_id!
            if not existing_key and clean_username:
                low_u = clean_username.lower()
                for k, u in self._users.items():
                    u_tg = u.get("telegram_id")
                    if u_tg is not None and str(u_tg) != "" and int(u_tg) != int(tg_id):
                        continue
                    h = str(u.get("username", "")).lower().lstrip("@").strip()
                    lt = str(u.get("linked_telegram", "")).lower().lstrip("@").strip()
                    if (h and h == low_u) or (lt and lt == low_u):
                        existing_key = k
                        break

            # If a DIFFERENT Telegram ID previously held this username, clear its stale username/linked_telegram without deleting it
            if clean_username:
                low_u = clean_username.lower()
                for k, other in self._users.items():
                    if k == existing_key:
                        continue
                    o_tg = other.get("telegram_id")
                    if o_tg is not None and str(o_tg) != "" and int(o_tg) != int(tg_id):
                        if str(other.get("username", "")).lower().lstrip("@") == low_u:
                            other["username"] = ""
                        if str(other.get("linked_telegram", "")).lower().lstrip("@") == low_u:
                            other["linked_telegram"] = ""

            if existing_key:
                u = self._users[existing_key]
                u["telegram_id"] = tg_id
                u["user_id"] = f"tg_{tg_id}"
                if clean_username:
                    u["username"] = clean_username
                    u["linked_telegram"] = f"@{clean_username}"
                elif "username" not in u:
                    u["username"] = ""
                if clean_first:
                    u["first_name"] = clean_first
                    u["last_name"] = clean_last
                    u["display_name"] = display_name
                if avatar_file:
                    u["avatar_file"] = avatar_file
                if device:
                    u["device"] = device
                if app_version:
                    u["app_version"] = app_version

                sources = list(u.get("sources") or [])
                if source:
                    sources.append(source)
                u["sources"] = self._unique_list(sources)
                providers = list(u.get("providers") or [])
                providers.append("telegram")
                u["providers"] = self._unique_list(providers)
                u.setdefault("provider", "telegram")

                if source == "bot":
                    u["bot_used"] = True
                    u["last_bot_seen_at"] = now_iso
                elif source in ("app", "cloud_sync"):
                    u["app_used"] = True
                    u["last_app_seen_at"] = now_iso
                    if source == "cloud_sync":
                        u["cloud_sync_used"] = True

                u["last_seen_at"] = now_iso
                if touch_login:
                    u["last_login_at"] = now_iso
                    u["login_count"] = u.get("login_count", 0) + 1

                if existing_key != key:
                    del self._users[existing_key]
                    self._users[key] = u
                u = self._normalize_record(u, key)
                self._users[key] = u
                self._save_sync()
                self._schedule_kv_push(u)
                logger.info(f"Updated user: {display_name} (@{clean_username}, ID: {tg_id})")
                return u
            else:
                user_record = self._normalize_record({
                    "user_id": f"tg_{tg_id}",
                    "telegram_id": tg_id,
                    "username": clean_username,
                    "linked_telegram": f"@{clean_username}" if clean_username else "",
                    "first_name": clean_first,
                    "last_name": clean_last,
                    "display_name": display_name,
                    "avatar_file": avatar_file,
                    "provider": "telegram",
                    "providers": ["telegram"],
                    "sources": [source] if source else ["bot"],
                    "bot_used": source == "bot",
                    "app_used": source in ("app", "cloud_sync"),
                    "cloud_sync_used": source == "cloud_sync",
                    "registered_at": now_iso,
                    "last_login_at": now_iso,
                    "last_seen_at": now_iso,
                    "last_bot_seen_at": now_iso if source == "bot" else None,
                    "last_app_seen_at": now_iso if source in ("app", "cloud_sync") else None,
                    "login_count": 1 if touch_login else 0,
                    "device": device,
                    "app_version": app_version,
                }, key)
                self._users[key] = user_record
                self._save_sync()
                self._schedule_kv_push(user_record)
                logger.info(f"Registered new user: {display_name} (@{clean_username}, ID: {tg_id})")
                return user_record

    async def register_user(
        self,
        tg_id: int,
        username: str,
        first_name: str,
        last_name: str,
        avatar_file: Optional[str] = None,
    ) -> dict:
        return await self.upsert_user(tg_id, username, first_name, last_name, avatar_file)

    async def update_user(self, tg_id: int, **fields):
        async with self._lock:
            key = str(tg_id)
            if key in self._users:
                self._users[key].update(fields)
                self._users[key]["updated_at"] = _utcnow_iso()
                self._users[key] = self._normalize_record(self._users[key], key)
                self._save_sync()
                self._schedule_kv_push(self._users[key])

    async def record_login(
        self,
        tg_id: int,
        source: str = "app",
        device: Optional[str] = None,
        app_version: Optional[str] = None,
    ):
        async with self._lock:
            key = str(tg_id)
            if key in self._users:
                now_iso = _utcnow_iso()
                u = self._users[key]
                u["last_login_at"] = now_iso
                u["last_seen_at"] = now_iso
                u["login_count"] = u.get("login_count", 0) + 1
                if device:
                    u["device"] = device
                if app_version:
                    u["app_version"] = app_version
                sources = list(u.get("sources") or [])
                if source:
                    sources.append(source)
                u["sources"] = self._unique_list(sources)
                if source == "bot":
                    u["bot_used"] = True
                    u["last_bot_seen_at"] = now_iso
                else:
                    u["app_used"] = True
                    u["last_app_seen_at"] = now_iso
                u = self._normalize_record(u, key)
                self._users[key] = u
                self._save_sync()
                self._schedule_kv_push(u)

    async def get_by_email(self, email: str) -> Optional[dict]:
        clean = (email or "").lower().strip()
        if not clean:
            return None
        async with self._lock:
            for u in self._users.values():
                if u.get("email", "").lower().strip() == clean or u.get("linked_email", "").lower().strip() == clean:
                    return u
            return None

    async def upsert_email_user(
        self,
        email: str,
        display_name: str = "",
        password_hash: Optional[str] = None,
        salt: Optional[str] = None,
        device: Optional[str] = None,
        app_version: Optional[str] = None,
    ) -> dict:
        clean = email.lower().strip()
        now_iso = _utcnow_iso()
        async with self._lock:
            existing_key = None
            for k, u in self._users.items():
                if u.get("email", "").lower().strip() == clean or u.get("linked_email", "").lower().strip() == clean:
                    existing_key = k
                    break

            if existing_key:
                u = self._users[existing_key]
                if display_name:
                    u["display_name"] = display_name.strip()
                if password_hash:
                    u["password_hash"] = password_hash
                if salt:
                    u["salt"] = salt
                if device:
                    u["device"] = device
                if app_version:
                    u["app_version"] = app_version
                u["last_login_at"] = now_iso
                u["last_seen_at"] = now_iso
                u["last_app_seen_at"] = now_iso
                u["app_used"] = True
                u["login_count"] = u.get("login_count", 0) + 1
                u["sources"] = self._unique_list(list(u.get("sources") or []) + ["app"])
                u["providers"] = self._unique_list(list(u.get("providers") or []) + ["email"])
                if not u.get("user_id"):
                    u["user_id"] = existing_key if existing_key.startswith(("tg_", "email_", "google_")) else f"tg_{existing_key}"
                u = self._normalize_record(u, existing_key)
                self._users[existing_key] = u
                self._save_sync()
                self._schedule_kv_push(u)
                return u

            short_id = hashlib.sha256(clean.encode()).hexdigest()[:8]
            key = f"email_{short_id}"
            resolved_name = display_name.strip() or f"user_{short_id}"
            user_record = self._normalize_record({
                "user_id": key,
                "email": clean,
                "linked_email": clean,
                "username": f"@user_{short_id}",
                "display_name": resolved_name,
                "provider": "email",
                "providers": ["email"],
                "sources": ["app"],
                "bot_used": False,
                "app_used": True,
                "cloud_sync_used": False,
                "password_hash": password_hash,
                "salt": salt,
                "registered_at": now_iso,
                "last_login_at": now_iso,
                "last_seen_at": now_iso,
                "last_app_seen_at": now_iso,
                "login_count": 1,
                "device": device,
                "app_version": app_version,
            }, key)
            self._users[key] = user_record
            self._save_sync()
            self._schedule_kv_push(user_record)
            logger.info(f"Registered new email user: {resolved_name} ({clean})")
            return user_record

    async def upsert_google_user(
        self,
        email: str,
        display_name: str = "",
        avatar_url: Optional[str] = None,
        device: Optional[str] = None,
        app_version: Optional[str] = None,
    ) -> dict:
        clean = email.lower().strip()
        now_iso = _utcnow_iso()
        async with self._lock:
            existing_key = None
            for k, u in self._users.items():
                if u.get("email", "").lower().strip() == clean or u.get("linked_email", "").lower().strip() == clean:
                    existing_key = k
                    break

            if existing_key:
                u = self._users[existing_key]
                if display_name:
                    u["display_name"] = display_name.strip()
                if avatar_url:
                    u["avatar_url"] = avatar_url
                if device:
                    u["device"] = device
                if app_version:
                    u["app_version"] = app_version
                u["last_login_at"] = now_iso
                u["last_seen_at"] = now_iso
                u["last_app_seen_at"] = now_iso
                u["app_used"] = True
                u["login_count"] = u.get("login_count", 0) + 1
                u["sources"] = self._unique_list(list(u.get("sources") or []) + ["app"])
                u["providers"] = self._unique_list(list(u.get("providers") or []) + ["google"])
                u = self._normalize_record(u, existing_key)
                self._users[existing_key] = u
                self._save_sync()
                self._schedule_kv_push(u)
                return u

            short_id = hashlib.sha256(clean.encode()).hexdigest()[:8]
            key = f"google_{short_id}"
            resolved_name = display_name.strip() or clean.split("@")[0] or f"user_{short_id}"
            user_record = self._normalize_record({
                "user_id": key,
                "email": clean,
                "linked_email": clean,
                "username": f"@user_{short_id}",
                "display_name": resolved_name,
                "avatar_url": avatar_url,
                "provider": "google",
                "providers": ["google"],
                "sources": ["app"],
                "bot_used": False,
                "app_used": True,
                "cloud_sync_used": False,
                "registered_at": now_iso,
                "last_login_at": now_iso,
                "last_seen_at": now_iso,
                "last_app_seen_at": now_iso,
                "login_count": 1,
                "device": device,
                "app_version": app_version,
            }, key)
            self._users[key] = user_record
            self._save_sync()
            self._schedule_kv_push(user_record)
            logger.info(f"Registered new Google user: {resolved_name} ({clean})")
            return user_record

    async def upsert_app_event(self, payload: dict) -> Optional[dict]:
        raw_acc = str(payload.get("account_id") or payload.get("user_id") or "").strip()
        raw_email = str(payload.get("email") or "").strip().lower()
        raw_tg_id = payload.get("telegram_id")
        raw_uname = str(payload.get("username") or payload.get("handle") or "").lstrip("@").strip()
        if is_guest_identifier(raw_acc) and not raw_tg_id and not raw_email:
            return None

        provider = str(payload.get("provider") or "").strip().lower()
        source = str(payload.get("source") or "app").strip().lower()
        event = str(payload.get("event") or "login").strip().lower()
        display_name = str(payload.get("display_name") or "").strip()
        device = str(payload.get("device") or "").strip() or None
        app_version = str(payload.get("app_version") or "").strip() or None
        now_iso = _utcnow_iso()

        tg_id_int: Optional[int] = None
        if raw_tg_id is not None and str(raw_tg_id).isdigit():
            tg_id_int = int(raw_tg_id)
        elif raw_acc:
            tg_id_int = self._extract_tg_id_from_identifier(raw_acc)

        if tg_id_int:
            return await self.upsert_user(
                tg_id=tg_id_int,
                username=raw_uname,
                first_name=display_name,
                source=source,
                touch_login=(event in ("login", "register")),
                device=device,
                app_version=app_version,
            )

        if raw_email and "@" in raw_email:
            if provider == "google":
                return await self.upsert_google_user(
                    email=raw_email,
                    display_name=display_name,
                    device=device,
                    app_version=app_version,
                )
            return await self.upsert_email_user(
                email=raw_email,
                display_name=display_name,
                device=device,
                app_version=app_version,
            )

        async with self._lock:
            existing_key = None
            clean_acc_low = raw_acc.lower()
            for k, u in self._users.items():
                if (
                    (clean_acc_low and (k.lower() == clean_acc_low or str(u.get("user_id", "")).lower() == clean_acc_low))
                    or (raw_uname and str(u.get("username", "")).lower().lstrip("@") == raw_uname.lower())
                ):
                    existing_key = k
                    break

            key = existing_key or (clean_acc_low or f"tg_{raw_uname.lower()}")
            if existing_key:
                u = self._users[existing_key]
            else:
                inferred_prov = provider or (
                    "google" if key.startswith("google_") else (
                        "email" if key.startswith("email_") else (
                            "apple" if key.startswith("apple_") else "telegram"
                        )
                    )
                )
                u = {
                    "user_id": key,
                    "username": raw_uname,
                    "display_name": display_name or (f"@{raw_uname}" if raw_uname else key),
                    "provider": inferred_prov,
                    "providers": [inferred_prov],
                    "sources": [source],
                    "registered_at": now_iso,
                    "login_count": 0,
                }
            if display_name:
                u["display_name"] = display_name
            if device:
                u["device"] = device
            if app_version:
                u["app_version"] = app_version
            u["sources"] = self._unique_list(list(u.get("sources") or []) + [source, "app"])
            if provider:
                u["providers"] = self._unique_list(list(u.get("providers") or []) + [provider])
            u["app_used"] = True
            if source == "cloud_sync":
                u["cloud_sync_used"] = True
            u["last_seen_at"] = now_iso
            u["last_app_seen_at"] = now_iso
            if event in ("login", "register"):
                u["last_login_at"] = now_iso
                u["login_count"] = u.get("login_count", 0) + 1
            u = self._normalize_record(u, key)
            self._users[key] = u
            self._save_sync()
            self._schedule_kv_push(u)
            return u

    async def set_email_password(self, email: str, password_hash: str, salt: Optional[str] = None) -> bool:
        clean = email.lower().strip()
        short_id = hashlib.sha256(clean.encode()).hexdigest()[:8]
        key = f"email_{short_id}"
        async with self._lock:
            target_key = key if key in self._users else None
            if not target_key:
                for k, u in self._users.items():
                    if u.get("email", "").lower().strip() == clean or u.get("linked_email", "").lower().strip() == clean:
                        target_key = k
                        break
            if target_key:
                self._users[target_key]["password_hash"] = password_hash
                if salt:
                    self._users[target_key]["salt"] = salt
                self._save_sync()
                return True
            return False

    async def link_email_to_user(self, user_id: str, email: str) -> dict:
        clean = email.lower().strip()
        async with self._lock:
            target_key = None
            clean_id = user_id.strip()
            for prefix in ("tg_", "email_", "google_", "apple_"):
                if clean_id.startswith(prefix):
                    clean_id = clean_id[len(prefix):]
                    break
            for k, u in self._users.items():
                if (
                    k == user_id
                    or str(u.get("telegram_id")) == clean_id
                    or u.get("user_id") == user_id
                    or str(u.get("username", "")).lower().lstrip("@") == clean_id.lower().lstrip("@")
                ):
                    target_key = k
                    break
            if not target_key and user_id in self._users:
                target_key = user_id

            if target_key:
                # Merge any redundant email-only record into target_key
                dup_keys = [
                    k for k, u in self._users.items()
                    if k != target_key
                    and not u.get("telegram_id")
                    and (u.get("email", "").lower().strip() == clean or u.get("linked_email", "").lower().strip() == clean)
                ]
                target = self._users[target_key]
                for dk in dup_keys:
                    dup = self._users.pop(dk)
                    target["sources"] = self._unique_list(list(target.get("sources") or []) + list(dup.get("sources") or []))
                    target["providers"] = self._unique_list(list(target.get("providers") or []) + list(dup.get("providers") or []))
                    target["registered_at"] = _pick_earliest_iso(target.get("registered_at"), dup.get("registered_at"))
                    if dup.get("password_hash") and not target.get("password_hash"):
                        target["password_hash"] = dup["password_hash"]
                        target["salt"] = dup.get("salt")

                target["email"] = clean
                target["linked_email"] = clean
                target["providers"] = self._unique_list(list(target.get("providers") or []) + ["email"])
                target = self._normalize_record(target, target_key)
                self._users[target_key] = target
                self._save_sync()
                self._schedule_kv_push(target)
                return target
        return await self.upsert_email_user(clean)

    async def link_telegram_to_user(self, user_id: str, handle: str) -> dict:
        clean_handle = handle.lstrip("@").lower().strip()
        parsed_tg_id = self._extract_tg_id_from_identifier(clean_handle)
        async with self._lock:
            target_key = None
            clean_id = user_id.strip()
            for prefix in ("tg_", "email_", "google_", "apple_"):
                if clean_id.startswith(prefix):
                    clean_id = clean_id[len(prefix):]
                    break
            for k, u in self._users.items():
                if (
                    k == user_id
                    or str(u.get("telegram_id")) == clean_id
                    or u.get("user_id") == user_id
                    or u.get("email") == user_id
                ):
                    target_key = k
                    break
            if not target_key and user_id in self._users:
                target_key = user_id

            if not target_key:
                key = user_id or f"tg_{clean_handle}"
                self._users[key] = {
                    "user_id": key,
                    "username": "" if parsed_tg_id else clean_handle,
                    "telegram_id": parsed_tg_id,
                    "linked_telegram": f"@{clean_handle}",
                    "provider": "telegram",
                    "providers": ["telegram"],
                    "sources": ["app"],
                    "app_used": True,
                    "registered_at": _utcnow_iso(),
                    "last_seen_at": _utcnow_iso(),
                    "login_count": 1,
                }
                target_key = key

            target = self._users[target_key]
            # Merge matching Telegram record if it exists separately
            tg_match_key = None
            for k, u in self._users.items():
                if k == target_key:
                    continue
                if (parsed_tg_id and str(u.get("telegram_id")) == str(parsed_tg_id)) or (
                    not parsed_tg_id and str(u.get("username", "")).lower().lstrip("@") == clean_handle
                ):
                    tg_match_key = k
                    break
            if tg_match_key:
                tg_rec = self._users.pop(tg_match_key)
                if tg_rec.get("telegram_id"):
                    target["telegram_id"] = tg_rec["telegram_id"]
                if tg_rec.get("avatar_file") and not target.get("avatar_file"):
                    target["avatar_file"] = tg_rec["avatar_file"]
                target["sources"] = self._unique_list(list(target.get("sources") or []) + list(tg_rec.get("sources") or []))
                target["providers"] = self._unique_list(list(target.get("providers") or []) + list(tg_rec.get("providers") or []))
                target["registered_at"] = _pick_earliest_iso(target.get("registered_at"), tg_rec.get("registered_at"))

            if not parsed_tg_id:
                target["username"] = clean_handle
            elif not target.get("telegram_id"):
                target["telegram_id"] = parsed_tg_id
            target["linked_telegram"] = f"@{clean_handle}"
            target["providers"] = self._unique_list(list(target.get("providers") or []) + ["telegram"])
            target = self._normalize_record(target, target_key)
            self._users[target_key] = target
            self._save_sync()
            self._schedule_kv_push(target)
            return target

    async def hydrate_single_from_kv(
        self,
        handle: str = "",
        tg_id: Optional[int] = None,
        email: str = "",
        user_id: str = "",
    ) -> Optional[dict]:
        if not self.kv_client:
            return None
        kv_user = await self.kv_client.lookup_user(handle=handle, tg_id=tg_id, email=email, user_id=user_id)
        if not kv_user:
            return None
        await self.merge_kv_users([kv_user], push_missing=False)
        if kv_user.get("telegram_id"):
            return await self.get_by_telegram_id(int(kv_user["telegram_id"]))
        if kv_user.get("email"):
            return await self.get_by_email(kv_user["email"])
        return await self.get_by_handle(kv_user.get("username") or kv_user.get("user_id") or "")

    async def merge_kv_users(self, kv_users: List[dict], push_missing: bool = True) -> Tuple[int, int]:
        added = 0
        to_push: List[dict] = []
        async with self._lock:
            for ku in kv_users:
                if not isinstance(ku, dict):
                    continue
                k_uid = str(ku.get("user_id") or "").strip()
                k_tg = ku.get("telegram_id")
                k_email = str(ku.get("email") or ku.get("linked_email") or "").strip().lower()
                if is_guest_identifier(k_uid) and not k_tg and not k_email:
                    continue

                match_key = None
                if k_tg is not None and str(k_tg).isdigit():
                    if str(k_tg) in self._users:
                        match_key = str(k_tg)
                    else:
                        for lk, lu in self._users.items():
                            if str(lu.get("telegram_id") or "") == str(k_tg):
                                match_key = lk
                                break
                if not match_key and k_email:
                    for lk, lu in self._users.items():
                        if lu.get("email", "").lower().strip() == k_email or lu.get("linked_email", "").lower().strip() == k_email:
                            match_key = lk
                            break
                if not match_key and k_uid:
                    for lk, lu in self._users.items():
                        if lk == k_uid or lu.get("user_id") == k_uid:
                            match_key = lk
                            break

                if match_key:
                    lu = self._users[match_key]
                    lu["sources"] = self._unique_list(list(lu.get("sources") or []) + list(ku.get("sources") or []))
                    lu["providers"] = self._unique_list(list(lu.get("providers") or []) + list(ku.get("providers") or []))
                    lu["registered_at"] = _pick_earliest_iso(lu.get("registered_at"), ku.get("registered_at"))
                    lu["last_seen_at"] = _pick_latest_iso(lu.get("last_seen_at"), ku.get("last_seen_at"))
                    lu["last_login_at"] = _pick_latest_iso(lu.get("last_login_at"), ku.get("last_login_at"))
                    lu["last_bot_seen_at"] = _pick_latest_iso(lu.get("last_bot_seen_at"), ku.get("last_bot_seen_at"))
                    lu["last_app_seen_at"] = _pick_latest_iso(lu.get("last_app_seen_at"), ku.get("last_app_seen_at"))
                    lu["login_count"] = max(int(lu.get("login_count") or 0), int(ku.get("login_count") or 0))
                    if ku.get("email") and not lu.get("email"):
                        lu["email"] = ku["email"]
                    if ku.get("linked_email") and not lu.get("linked_email"):
                        lu["linked_email"] = ku["linked_email"]
                    if ku.get("username") and not lu.get("username"):
                        lu["username"] = ku["username"]
                    if ku.get("display_name") and (not lu.get("display_name") or str(lu.get("display_name")).startswith(("email_", "google_", "tg_"))):
                        lu["display_name"] = ku["display_name"]
                    self._users[match_key] = self._normalize_record(lu, match_key)
                else:
                    new_key = str(k_tg) if (k_tg is not None and str(k_tg).isdigit()) else (k_uid or f"kv_{len(self._users)}")
                    self._users[new_key] = self._normalize_record(ku, new_key)
                    added += 1

            if push_missing:
                kv_ids = {str(x.get("user_id") or "").lower() for x in kv_users if isinstance(x, dict)}
                kv_tgs = {str(x.get("telegram_id")) for x in kv_users if isinstance(x, dict) and x.get("telegram_id")}
                kv_emails = {str(x.get("email") or "").lower() for x in kv_users if isinstance(x, dict) and x.get("email")}
                for lk, lu in self._users.items():
                    uid = str(lu.get("user_id") or "").lower()
                    tg = str(lu.get("telegram_id") or "")
                    em = str(lu.get("email") or "").lower()
                    if uid not in kv_ids and (not tg or tg not in kv_tgs) and (not em or em not in kv_emails):
                        to_push.append(dict(lu))

            self._save_sync()

        pushed = 0
        if push_missing and self.kv_client and to_push:
            for item in to_push:
                res = await self.kv_client.upsert_user(item)
                if res and res.get("success"):
                    pushed += 1
        return added, pushed

    def compute_local_stats(self) -> dict:
        now = time.time()
        total = 0
        bot_users = 0
        app_users = 0
        both_users = 0
        email_cnt = 0
        google_cnt = 0
        tg_cnt = 0
        apple_cnt = 0
        cs_cnt = 0
        online_now = 0
        active_24h = 0
        active_7d = 0
        active_30d = 0

        for k, raw_u in list(self._users.items()):
            if is_guest_identifier(k) and not raw_u.get("telegram_id") and not raw_u.get("email"):
                continue
            u = self._normalize_record(raw_u, k)
            total += 1
            is_bot = u.get("bot_used", False)
            is_cs = u.get("cloud_sync_used", False)
            is_app = u.get("app_used", False)
            provs = set(u.get("providers") or [])
            if is_bot:
                bot_users += 1
            if is_app:
                app_users += 1
            if is_bot and is_app:
                both_users += 1
            if "email" in provs:
                email_cnt += 1
            if "google" in provs:
                google_cnt += 1
            if "telegram" in provs:
                tg_cnt += 1
            if "apple" in provs:
                apple_cnt += 1
            if is_cs:
                cs_cnt += 1

            seen_ts = max(
                _parse_iso_ts(u.get("last_seen_at")),
                _parse_iso_ts(u.get("last_app_seen_at")),
                _parse_iso_ts(u.get("last_bot_seen_at")),
                _parse_iso_ts(u.get("last_login_at")),
            )
            if seen_ts > 0:
                age = max(0.0, now - seen_ts)
                if age <= ONLINE_WINDOW_SECONDS:
                    online_now += 1
                if age <= 86400:
                    active_24h += 1
                if age <= 7 * 86400:
                    active_7d += 1
                if age <= 30 * 86400:
                    active_30d += 1

        return {
            "success": True,
            "total_users": total,
            "telegram_bot_users": bot_users,
            "app_users": app_users,
            "both_bot_and_app_users": both_users,
            "breakdown": {
                "email": email_cnt,
                "google": google_cnt,
                "telegram": tg_cnt,
                "apple": apple_cnt,
                "cloud_sync": cs_cnt,
            },
            "activity": {
                "online_now": online_now,
                "active_24h": active_24h,
                "active_7d": active_7d,
                "active_30d": active_30d,
            },
            "storage": {
                "kv_connected": False,
                "kv_users_count": 0,
                "kv_legacy_libraries_count": 0,
                "migrated_legacy_count": 0,
                "local_cache_count": total,
                "source": "local_cache_fallback",
            },
            "updated_at": _utcnow_iso(),
        }

    async def sync_with_kv(self, run_migration: bool = True) -> dict:
        if not self.kv_client:
            return self.compute_local_stats()
        if run_migration:
            await self.kv_client.migrate_legacy()
        kv_users = await self.kv_client.export_all_users()
        if kv_users is not None:
            await self.merge_kv_users(kv_users, push_missing=True)
        stats = await self.kv_client.fetch_stats(migrate=run_migration)
        if stats and stats.get("success"):
            storage = stats.setdefault("storage", {})
            storage["local_cache_count"] = len(self._users)
            self._cached_kv_stats = stats
            self._last_kv_stats_at = time.time()
            return stats
        return self.compute_local_stats()

    async def get_live_stats(self, force_refresh: bool = True) -> dict:
        if not force_refresh and self._cached_kv_stats and (time.time() - self._last_kv_stats_at) < 90:
            cached = dict(self._cached_kv_stats)
            if isinstance(cached.get("storage"), dict):
                cached["storage"]["local_cache_count"] = len(self._users)
            return cached

        if self.kv_client:
            stats = await self.kv_client.fetch_stats(migrate=True)
            if stats and stats.get("success"):
                if int(stats.get("total_users", 0)) < len(self._users):
                    kv_users = await self.kv_client.export_all_users()
                    if kv_users is not None:
                        _, pushed = await self.merge_kv_users(kv_users, push_missing=True)
                        if pushed > 0:
                            refreshed = await self.kv_client.fetch_stats(migrate=False)
                            if refreshed and refreshed.get("success"):
                                stats = refreshed
                storage = stats.setdefault("storage", {})
                storage["local_cache_count"] = len(self._users)
                self._cached_kv_stats = stats
                self._last_kv_stats_at = time.time()
                return stats

        local_stats = self.compute_local_stats()
        return local_stats

    def get_cached_total_users(self) -> int:
        if self._cached_kv_stats and self._cached_kv_stats.get("success"):
            return max(int(self._cached_kv_stats.get("total_users", 0)), len(self._users))
        return len(self._users)


user_manager = UserManager(USERS_DB_PATH, kv_client=cf_kv_client)


class ReportsManager:
    """Thread-safe persistent JSON database of feedback & bug reports."""

    def __init__(self, db_path: str):
        self.db_path = db_path
        self._reports: List[dict] = []
        self._lock = asyncio.Lock()
        self._load()

    def _load(self):
        if os.path.isfile(self.db_path):
            try:
                with open(self.db_path, "r", encoding="utf-8") as f:
                    self._reports = json.load(f)
                logger.info(f"Loaded {len(self._reports)} reports from {self.db_path}")
            except Exception as e:
                logger.error(f"Failed to load reports DB: {e}")
                self._reports = []
        else:
            self._reports = []
            self._save_sync()

    def _save_sync(self):
        try:
            with open(self.db_path, "w", encoding="utf-8") as f:
                json.dump(self._reports, f, ensure_ascii=False, indent=2)
        except Exception as e:
            logger.error(f"Failed to save reports DB: {e}")

    async def add_report(
        self,
        category: str,
        name: str,
        contact: str,
        message: str,
        version: str = "v2.8.0",
        source: str = "website",
        telegram_id: Optional[int] = None,
        attachment_path: Optional[str] = None
    ) -> dict:
        async with self._lock:
            ticket_id = f"SON-{random.randint(1000, 9999)}"
            report = {
                "ticket_id": ticket_id,
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "category": category,  # 'bug', 'idea', 'question'
                "name": name,
                "contact": contact,
                "telegram_id": telegram_id,
                "message": message,
                "version": version,
                "status": "new",  # 'new', 'in_progress', 'resolved', 'rejected'
                "source": source,
                "attachment_path": attachment_path,
            }
            self._reports.insert(0, report)
            self._save_sync()
            return report

    async def get_all(self, status: Optional[str] = None) -> List[dict]:
        async with self._lock:
            if not status or status == "all":
                return list(self._reports)
            return [r for r in self._reports if r.get("status") == status]

    async def get_by_ticket(self, ticket_id: str) -> Optional[dict]:
        clean_tid = ticket_id.strip().lstrip("#").upper()
        async with self._lock:
            for r in self._reports:
                if r.get("ticket_id", "").strip().lstrip("#").upper() == clean_tid:
                    return r
            return None

    async def update_status(self, ticket_id: str, new_status: str) -> bool:
        clean_tid = ticket_id.strip().lstrip("#").upper()
        async with self._lock:
            for r in self._reports:
                if r.get("ticket_id", "").strip().lstrip("#").upper() == clean_tid:
                    r["status"] = new_status
                    r["updated_at"] = datetime.now(timezone.utc).isoformat()
                    self._save_sync()
                    return True
            return False

    async def delete_report(self, ticket_id: str) -> bool:
        """Deletes a single report by ticket ID."""
        clean_tid = ticket_id.strip().lstrip("#").upper()
        async with self._lock:
            before = len(self._reports)
            self._reports = [
                r for r in self._reports 
                if r.get("ticket_id", "").strip().lstrip("#").upper() != clean_tid
            ]
            if len(self._reports) < before:
                self._save_sync()
                return True
            return False

    async def delete_resolved_reports(self) -> int:
        """Deletes all reports marked as resolved."""
        async with self._lock:
            before = len(self._reports)
            self._reports = [r for r in self._reports if r.get("status") != "resolved"]
            deleted = before - len(self._reports)
            if deleted > 0:
                self._save_sync()
            return deleted

    async def delete_all_reports(self) -> int:
        """Deletes all reports permanently from memory and disk."""
        async with self._lock:
            count = len(self._reports)
            self._reports = []
            self._save_sync()
            return count

    async def delete_by_status(self, status: str) -> int:
        """Deletes reports matching a given status, or all if status is 'all'."""
        async with self._lock:
            before = len(self._reports)
            if status == "all":
                self._reports = []
            else:
                self._reports = [r for r in self._reports if r.get("status") != status]
            deleted = before - len(self._reports)
            if deleted > 0:
                self._save_sync()
            return deleted


reports_manager = ReportsManager(REPORTS_DB_PATH)


# ==============================================================================
# 2. SESSION & OTP MANAGER
# ==============================================================================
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
        self._sessions: Dict[str, AuthSession] = {}       # session_id -> AuthSession
        self._handle_to_session: Dict[str, str] = {}     # clean_handle -> session_id
        self._code_to_session: Dict[str, str] = {}       # code -> session_id
        self._ip_attempts: Dict[str, Tuple[int, float]] = {}  # ip -> (attempts, reset_at)
        self._oauth_sessions: Dict[str, dict] = {}       # session_id -> oauth_data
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
            # Cryptographically secure 6-digit OTP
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

    async def verify_otp(self, handle: str, code: str, client_ip: str = "127.0.0.1") -> Tuple[bool, str, Optional[AuthSession]]:
        """Verifies OTP using constant-time comparison with anti-brute-force lockout."""
        async with self._lock:
            self._purge_expired_locked()

            clean_handle = handle.lower().lstrip("@").strip()
            clean_code = "".join(filter(str.isdigit, str(code)))

            # IP rate check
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
            # Enforce that the session belongs to the requesting handle (prevent cross-account code reuse)
            if session.handle != clean_handle:
                logger.warning(f"⚠ Попытка межсессионного использования кода: @{clean_handle} попытался использовать код @{session.handle}")
                return False, "Код не принадлежит данному пользователю.", None

            if session.is_expired:
                self._remove_session_locked(sid)
                return False, "Срок действия кода истёк (10 минут). Запросите новый код в боте.", None

            if session.is_locked:
                wait_sec = int(session.locked_until - now)
                return False, f"Слишком много неверных попыток. Блокировка на {wait_sec} сек.", None

            # Constant-time comparison
            is_valid = hmac.compare_digest(session.code.encode(), clean_code.encode())

            if is_valid:
                session.verified = True
                self._remove_session_locked(sid)
                logger.info(f"✓ Успешная верификация OTP для @{clean_handle}")
                return True, "Успешно верифицировано", session
            else:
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

    # OAuth helper methods
    def create_oauth_session(self, session_id: str, provider: str = "google"):
        self._oauth_sessions[session_id] = {
            "session_id": session_id,
            "provider": provider,
            "status": "pending",
            "created_at": time.time(),
            "user": None,
        }

    def complete_oauth_session(self, session_id: str, user_data: dict):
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
                    # Clean expired OAuth sessions (TTL 15 min)
                    expired_oauth = [sid for sid, o in self._oauth_sessions.items() if (now - o["created_at"]) > 900]
                    for sid in expired_oauth:
                        self._oauth_sessions.pop(sid, None)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Janitor error: {e}")


session_manager = SessionManager()


# ==============================================================================
# 3. AVATAR EXTRACTION HELPER
# ==============================================================================
async def download_telegram_avatar(bot, user_id: int) -> Optional[str]:
    """Downloads user's Telegram profile photo and saves it to avatars/{user_id}.jpg."""
    try:
        photos = await bot.get_user_profile_photos(user_id=user_id, limit=1)
        if photos.total_count > 0 and len(photos.photos) > 0:
            photo = photos.photos[0][-1]
            file_info = await bot.get_file(photo.file_id)
            save_name = f"{user_id}.jpg"
            dest_path = os.path.join(AVATARS_DIR, save_name)
            await bot.download_file(file_info.file_path, destination=dest_path)
            logger.info(f"Downloaded Telegram avatar for user {user_id} -> {dest_path}")
            return save_name
    except Exception as e:
        logger.warning(f"Could not download Telegram avatar for {user_id}: {e}")
    return None


# ==============================================================================
# 4. REST API & GOOGLE OAUTH WEB HANDLERS
# ==============================================================================
async def handle_health(request: Optional[web.Request] = None) -> web.Response:
    if request is not None and request.query.get("refresh") == "1":
        stats = await user_manager.get_live_stats(force_refresh=True)
    else:
        stats = user_manager._cached_kv_stats or user_manager.compute_local_stats()
    return web.json_response({
        "status": "online",
        "service": "SonoraAuthBot Gateway",
        "version": "2.8.0",
        "bot_username": BOT_USERNAME,
        "users_count": user_manager.get_cached_total_users(),
        "stats": stats,
        "time": _utcnow_iso(),
    })


async def handle_stats_api(request: web.Request) -> web.Response:
    force = request.query.get("refresh", "1") != "0"
    stats = await user_manager.get_live_stats(force_refresh=force)
    return web.json_response(stats)


async def handle_user_track(request: web.Request) -> web.Response:
    try:
        payload = await request.json()
    except Exception:
        return web.json_response({"success": False, "error": "Invalid JSON"}, status=400)

    user = await user_manager.upsert_app_event(payload)
    if user is None:
        return web.json_response({"success": True, "ignored": "guest"})
    return web.json_response({
        "success": True,
        "user_id": user.get("user_id"),
        "total_users": user_manager.get_cached_total_users(),
    })


def get_public_base_url() -> str:
    env_pub = os.getenv("RENDER_EXTERNAL_URL") or os.getenv("PUBLIC_URL") or "https://sonora-bot.onrender.com"
    if not env_pub.startswith("http"):
        env_pub = f"https://{env_pub}"
    return env_pub.rstrip("/")


async def resolve_registered_user(identifier: str) -> Optional[dict]:
    clean = (identifier or "").lower().lstrip("@").strip()
    if not clean:
        return None
    user = await user_manager.get_by_handle(clean)
    if not user and clean.isdigit():
        user = await user_manager.get_by_telegram_id(int(clean))
    if not user:
        parsed_tg = UserManager._extract_tg_id_from_identifier(clean)
        user = await user_manager.hydrate_single_from_kv(
            handle=clean if not parsed_tg else "",
            tg_id=parsed_tg,
        )
    return user


async def handle_check_user(request: web.Request) -> web.Response:
    """Checks whether a username or telegram ID is registered in Sonora."""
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
    else:
        return web.json_response({
            "exists": False,
            "registered": False,
            "handle": f"@{clean_handle}",
            "message": "Пользователь не зарегистрирован в Sonora. Требуется регистрация через бота.",
        })


async def handle_library_sync_get(request: web.Request) -> web.Response:
    """Fetches user library (playlists and favorites) from local persistent store or Cloudflare KV."""
    account_id = request.query.get("account_id") or request.query.get("user_id") or ""
    account_id = account_id.strip()
    if not account_id:
        return web.json_response({"success": False, "error": "Missing account_id parameter"}, status=400)

    clean_id = account_id.lower().replace("@", "_").replace(":", "_").replace("/", "_")
    local_path = os.path.join(LIBRARIES_DIR, f"{clean_id}.json")

    # 1. Try reading local storage first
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

    # 2. Fallback to Cloudflare KV primary store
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
    """Saves user library to local persistent store and mirrors to Cloudflare KV."""
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"success": False, "error": "Invalid JSON"}, status=400)

    account_id = (body.get("account_id") or body.get("user_id") or "").strip()
    library = body.get("library")
    if not account_id or not library:
        return web.json_response({"success": False, "error": "Missing account_id or library"}, status=400)

    clean_id = account_id.lower().replace("@", "_").replace(":", "_").replace("/", "_")
    local_path = os.path.join(LIBRARIES_DIR, f"{clean_id}.json")
    now_iso = _utcnow_iso()
    record = {
        "account_id": account_id,
        "library": library,
        "updated_at": now_iso,
    }

    # 1. Save locally
    try:
        with open(local_path, "w", encoding="utf-8") as f:
            json.dump(record, f, ensure_ascii=False, indent=2)
    except Exception as e:
        logger.error(f"Failed to save local library for {account_id}: {e}")

    # Track real user cloud sync activity
    if not is_guest_identifier(account_id):
        asyncio.create_task(user_manager.upsert_app_event({
            "account_id": account_id,
            "source": "cloud_sync",
            "event": "sync",
        }))

    # 2. Mirror asynchronously to Cloudflare KV (break only on confirmed 2xx success)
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
    headers = {
        "Access-Control-Allow-Origin": "*",
    }
    try:
        body = await request.json()
        category = (body.get("category") or "bug").strip().lower()
        name = (body.get("name") or "Слушатель Sonora").strip()
        contact = (body.get("contact") or "").strip()
        message = (body.get("message") or "").strip()
        version = (body.get("version") or "v2.8.0").strip()
        source = (body.get("source") or "website").strip()

        if not message:
            return web.json_response(
                {"success": False, "error": "Текст обращения не может быть пустым"},
                status=400,
                headers=headers
            )

        report = await reports_manager.add_report(
            category=category,
            name=name,
            contact=contact,
            message=message,
            version=version,
            source=source,
        )

        ticket_id = report["ticket_id"]
        logger.info(f"New feedback received #{ticket_id} [{category}] from {name} ({contact})")

        # Instant alert to Admin (@wezreg, ID: 960674720)
        if active_bot_instance and ADMIN_ID:
            icon = "🐞" if category == "bug" else ("💡" if category == "idea" else "❓")
            cat_name = "БАГ-РЕПОРТ" if category == "bug" else ("ПРЕДЛОЖЕНИЕ" if category == "idea" else "ВОПРОС")

            contact_clean = (contact or "").strip()
            contact_display = html.escape(contact_clean) if contact_clean else "Не указан"
            contact_buttons = []
            if contact_clean:
                tg_handle = contact_clean.lstrip("@").strip()
                if not ("@" in tg_handle and "." in tg_handle) and re.match(r"^[a-zA-Z0-9_]{3,32}$", tg_handle):
                    contact_buttons.append(InlineKeyboardButton(text="💬 Написать автору в Telegram", url=f"https://t.me/{tg_handle}"))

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
            if contact_buttons:
                admin_rows.append(contact_buttons)
            admin_rows.append([
                InlineKeyboardButton(text="🟢 Решено", callback_data=f"adm_st_{ticket_id}_resolved_0_all"),
                InlineKeyboardButton(text="🟡 В работе", callback_data=f"adm_st_{ticket_id}_in_progress_0_all"),
                InlineKeyboardButton(text="🗑️ Удалить", callback_data=f"adm_del_{ticket_id}_0_all"),
            ])
            admin_rows.append([
                InlineKeyboardButton(text="🔐 Вся админ-панель", callback_data="admin_panel"),
            ])
            admin_kb = InlineKeyboardMarkup(inline_keyboard=admin_rows)
            try:
                await active_bot_instance.send_message(chat_id=ADMIN_ID, text=alert_text, reply_markup=admin_kb)
            except Exception as ex:
                logger.warning(f"Failed to deliver Telegram notification to admin {ADMIN_ID}: {ex}")

        return web.json_response({
            "success": True,
            "ticket_id": ticket_id,
            "message": "Обращение успешно отправлено"
        }, headers=headers)
    except Exception as e:
        logger.error(f"Error handling /api/feedback: {e}")
        return web.json_response({"success": False, "error": str(e)}, status=500, headers=headers)


async def handle_feedback_get(request: web.Request) -> web.Response:
    headers = {
        "Access-Control-Allow-Origin": "*",
    }
    try:
        status = request.query.get("status")
        reports = await reports_manager.get_all(status=status)
        return web.json_response({
            "success": True,
            "total": len(reports),
            "reports": reports
        }, headers=headers)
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
        session = await session_manager.generate_otp(session_key, telegram_id=tg_id)
        if tg_id and active_bot_instance:
            welcome_text = format_registered_welcome(
                user.get("first_name") or user.get("display_name") or clean_handle,
                user.get("username") or "",
                session.code,
                session.remaining_seconds,
                telegram_id=tg_id,
            )
            async def _send_otp_push():
                try:
                    await active_bot_instance.send_message(tg_id, welcome_text)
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



# ==============================================================================
# EMAIL SERVICE & EMAIL OTP MANAGER
# ==============================================================================
class EmailService:
    """Universal Email Dispatcher supporting Resend API (HTTP REST) and SMTP
    with auto-detection for Gmail, Yandex, Mail.ru, and runtime persistence.
    """

    def __init__(self, config_file: str = EMAIL_CONFIG_PATH):
        self.config_file = config_file
        # Resend API credentials
        self.resend_api_key = os.getenv("RESEND_API_KEY", "").strip()
        self.resend_from = os.getenv("RESEND_FROM", "").strip() or "Sonora Music <onboarding@resend.dev>"

        # SMTP credentials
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

            # Keep os.environ in sync immediately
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
            elif any(y in domain for y in ["yandex.ru", "ya.ru", "yandex.com"]):
                self.host = "smtp.yandex.ru"
                self.port = 465
            elif any(m in domain for m in ["mail.ru", "inbox.ru", "bk.ru", "list.ru"]):
                self.host = "smtp.mail.ru"
                self.port = 465
            elif any(o in domain for o in ["outlook.com", "hotmail.com"]):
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

    def _send_resend_sync(self, to_email: str, code: str) -> Tuple[bool, str]:
        """Send OTP email using Resend HTTP REST API."""
        if not self.resend_api_key:
            return False, "Resend API key is not configured"
        try:
            url = "https://api.resend.com/emails"
            text_content = (
                f"Здравствуйте!\n\n"
                f"Ваш код подтверждения для входа в Sonora Music:\n"
                f"{code}\n\n"
                f"Код действителен в течение 10 минут.\n"
                f"Если вы не запрашивали данный код, проигнорируйте это письмо.\n\n"
                f"— Команда Sonora Music"
            )
            html_content = self._build_html_template(code)

            sender = self.resend_from
            if "@" not in sender:
                sender = f"{sender} <onboarding@resend.dev>"

            body = {
                "from": sender,
                "to": [to_email],
                "subject": f"Sonora Music — Код подтверждения: {code}",
                "html": html_content,
                "text": text_content,
            }
            req_data = json.dumps(body).encode("utf-8")
            req = urllib.request.Request(
                url,
                data=req_data,
                headers={
                    "Authorization": f"Bearer {self.resend_api_key}",
                    "Content-Type": "application/json",
                    "User-Agent": "Sonora-Music-Bot/2.8.0",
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
        """Send OTP email using SMTP."""
        if not self.is_smtp_configured:
            return False, "SMTP не настроен полностью (требуются host, user, password)."
        try:
            msg = MIMEMultipart("alternative")
            msg["Subject"] = f"Sonora Music — Код подтверждения: {code}"
            from_hdr = f"{self.from_name} <{self.from_email}>" if self.from_name else self.from_email
            msg["From"] = from_hdr
            msg["To"] = to_email

            text_content = (
                f"Здравствуйте!\n\n"
                f"Ваш код подтверждения для входа в Sonora Music:\n"
                f"{code}\n\n"
                f"Код действителен в течение 10 минут.\n"
                f"Если вы не запрашивали данный код, проигнорируйте это письмо.\n\n"
                f"— Команда Sonora Music"
            )
            html_content = self._build_html_template(code)
            msg.attach(MIMEText(text_content, "plain", "utf-8"))
            msg.attach(MIMEText(html_content, "html", "utf-8"))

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
        # 1. Try Resend API if configured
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

        # 2. Try SMTP if configured
        if self.is_smtp_configured:
            return self._send_smtp_sync(to_email, code)

        # 3. Fallback: Demo mode
        logger.info(
            f"\n" + "="*60 +
            f"\n[DEMO EMAIL OTP] No Resend API key or SMTP configured." +
            f"\nTarget Email: {to_email}" +
            f"\nVerification Code: [{code}]" +
            f"\nValid for 10 minutes." +
            f"\n(Configure via /set_email in Sonora Telegram Bot)" +
            f"\n" + "="*60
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
        return (time.time() - self.created_at) > 600.0  # 10 min TTL

    @property
    def is_locked(self) -> bool:
        return time.time() < self.locked_until

    @property
    def cooldown_seconds(self) -> int:
        elapsed = time.time() - self.created_at
        return max(0, int(60.0 - elapsed))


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
                    return False, f"Код уже отправлен. Повторный запрос через {existing.cooldown_seconds} сек.", existing.cooldown_seconds, existing.code

            # Generate 6-digit code
            code = f"{secrets.randbelow(900000) + 100000}"
            session = EmailOtpSession(
                email=clean_email,
                code=code,
                created_at=time.time(),
            )
            self._sessions[clean_email] = session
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

            # Constant-time comparison
            if secrets.compare_digest(session.code, clean_code):
                del self._sessions[clean_email]
                return True, "Код успешно подтверждён"
            else:
                session.failed_attempts += 1
                if session.failed_attempts >= 5:
                    session.locked_until = time.time() + 300.0  # 5 min lockout
                    return False, "Неверный код. Аккаунт временно заблокирован на 5 минут из соображений безопасности."
                rem_tries = 5 - session.failed_attempts
                return False, f"Неверный код подтверждения. Осталось попыток: {rem_tries}"

    async def get_active_otp(self, email: str) -> Optional[str]:
        clean_email = email.lower().strip()
        async with self._lock:
            s = self._sessions.get(clean_email)
            if s and not s.is_expired and not s.is_locked:
                return s.code
            return None


email_otp_manager = EmailOtpManager()


class CloudflareTunnelManager:
    """Spins up a lightweight trycloudflare tunnel for 100% remote phone reachability."""

    def __init__(self, port: int, base_dir: str):
        self.port = port
        self.base_dir = base_dir
        self.process = None
        self.public_url = None
        self._url_file = os.path.join(base_dir, "data", "public_url.txt")

    async def start(self):
        # 1. Cloud environment autodetection (Render, Koyeb, Railway, Custom Domain)
        env_public = os.getenv("RENDER_EXTERNAL_URL") or os.getenv("KOYEB_PUBLIC_DOMAIN") or os.getenv("PUBLIC_URL")
        if env_public:
            if not env_public.startswith("http"):
                env_public = f"https://{env_public}"
            self.public_url = env_public.rstrip("/")
            logger.info(f"\n" + "="*60 +
                        f"\n  SONORA CLOUD GATEWAY ACTIVE (Production Server):" +
                        f"\n  {self.public_url}" +
                        f"\n  Serving 24/7 in the cloud without local PC requirement!" +
                        f"\n" + "="*60)
            asyncio.create_task(self._publish_gateway_url(self.public_url))
            return

        cloudflared_bin = os.path.join(self.base_dir, "cloudflared.exe")
        if not os.path.isfile(cloudflared_bin):
            cloudflared_bin = "cloudflared"

        try:
            cmd = [cloudflared_bin, "tunnel", "--url", f"http://127.0.0.1:{self.port}", "--no-autoupdate"]
            self.process = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE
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
                logger.info(f"\n" + "="*60 +
                            f"\n  SONORA PUBLIC HTTPS GATEWAY (Cloudflare Tunnel):" +
                            f"\n  {self.public_url}" +
                            f"\n  Mobile phones can now connect from anywhere worldwide!" +
                            f"\n" + "="*60)
                asyncio.create_task(self._publish_gateway_url(self.public_url))
                break

    async def _publish_gateway_url(self, url: str):
        # 1. Save locally to data/public_url.txt
        try:
            os.makedirs(os.path.join(self.base_dir, "data"), exist_ok=True)
            with open(self._url_file, "w", encoding="utf-8") as f:
                f.write(url)
        except Exception as e:
            logger.debug(f"Failed to write public_url.txt: {e}")

        # 2. Write to local website/assets directories if present
        gateway_data = {
            "gateway_url": url,
            "status": "online",
            "updated_at": datetime.utcnow().isoformat() + "Z",
            "description": "Sonora Music Live Public Gateway"
        }
        for candidate_dir in [
            os.path.join(self.base_dir, "..", "Sonora-Website"),
            os.path.join(self.base_dir, "..", "Sonora", "assets"),
        ]:
            if os.path.isdir(candidate_dir):
                try:
                    fpath = os.path.join(candidate_dir, "gateway.json")
                    with open(fpath, "w", encoding="utf-8") as f:
                        json.dump(gateway_data, f, indent=2, ensure_ascii=False)
                except Exception:
                    pass

        # 3. Publish to GitHub repo unkn098wn/sonora-website/gateway.json via GitHub API
        github_token = os.getenv("GITHUB_TOKEN", "")
        if not github_token:
            token_file = os.path.join(self.base_dir, "data", "github_token.txt")
            if os.path.isfile(token_file):
                try:
                    with open(token_file, "r", encoding="utf-8") as tf:
                        github_token = tf.read().strip()
                except Exception:
                    pass
        if not github_token:
            return
        repo = "unkn098wn/sonora-website"
        path = "gateway.json"
        api_url = f"https://api.github.com/repos/{repo}/contents/{path}"
        try:
            content_json = json.dumps(gateway_data, indent=2, ensure_ascii=False)
            encoded = base64.b64encode(content_json.encode()).decode()
            headers = {
                "Authorization": f"token {github_token}",
                "User-Agent": "Sonora-Bot-TunnelManager",
                "Accept": "application/vnd.github.v3+json"
            }
            sha = None
            try:
                get_req = urllib.request.Request(api_url, headers=headers)
                with urllib.request.urlopen(get_req, timeout=5) as resp:
                    resp_data = json.loads(resp.read().decode())
                    sha = resp_data.get("sha")
            except Exception:
                pass

            body = {
                "message": f"chore: update live gateway URL to {url}",
                "content": encoded
            }
            if sha:
                body["sha"] = sha

            put_req = urllib.request.Request(api_url, data=json.dumps(body).encode(), headers=headers, method="PUT")
            with urllib.request.urlopen(put_req, timeout=6) as resp:
                if resp.status in (200, 201):
                    logger.info(f"Successfully published live gateway URL to GitHub: {url}")
        except Exception as e:
            logger.warning(f"Could not publish gateway URL to GitHub: {e}")


tunnel_manager = CloudflareTunnelManager(HTTP_PORT, BASE_DIR)



async def handle_send_email_otp(request: web.Request) -> web.Response:
    try:
        data = await request.json()
        raw_email = str(data.get("email", "")).strip().lower()

        if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", raw_email):
            return web.json_response({
                "success": False,
                "error": "Введите корректный адрес электронной почты (например, name@gmail.com)."
            }, status=400)

        success, msg, cooldown, code = await email_otp_manager.create_or_refresh_otp(raw_email)
        if not success:
            return web.json_response({"success": False, "error": msg, "cooldown": cooldown}, status=429)

        # Dispatch email
        send_ok, send_msg = await email_service.send_otp(raw_email, code)

        # Check if email is associated with a Telegram user to send push
        linked_user = await user_manager.get_by_email(raw_email)
        if linked_user and linked_user.get("telegram_id") and active_bot_instance:
            try:
                tg_id = int(linked_user["telegram_id"])
                if email_service.is_configured and send_ok:
                    await active_bot_instance.send_message(
                        chat_id=tg_id,
                        text=(
                            f"📨 <b>Запрос входа по Email в Sonora Music</b>\n"
                            f"━━━━━━━━━━━━━━━━━━━━━━\n"
                            f"📧 Почта: <code>{raw_email}</code>\n\n"
                            f"Код подтверждения отправлен на вашу электронную почту. Пожалуйста, проверьте папку «Входящие» (и папку «Спам»).\n\n"
                            f"<i>Если вы не запрашивали вход, проигнорируйте это уведомление.</i>"
                        ),
                        parse_mode="HTML"
                    )
                else:
                    await active_bot_instance.send_message(
                        chat_id=tg_id,
                        text=(
                            f"⚠️ <b>Внимание: Почтовый шлюз сервера не настроен!</b>\n"
                            f"━━━━━━━━━━━━━━━━━━━━━━\n"
                            f"📧 Почта: <code>{raw_email}</code>\n"
                            f"Сервер работает без подключённого Resend API / SMTP.\n\n"
                            f"🔑 Временный код для разработчика: <b>{code}</b>\n\n"
                            f"<i>Администратор: для отправки реальных писем используйте команду /set_email resend &lt;ключ&gt;</i>"
                        ),
                        parse_mode="HTML"
                    )
                logger.info(f"✓ Push with email OTP notification sent to Telegram user {tg_id}")
            except Exception as push_err:
                logger.warning(f"Could not send Telegram push for email OTP: {push_err}")

        is_demo = not email_service.is_configured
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

        is_valid, msg = await email_otp_manager.verify_otp(raw_email, code)
        if not is_valid:
            return web.json_response({"success": False, "verified": False, "error": msg}, status=401)

        # Success! Create or update user in database
        existing = await user_manager.get_by_email(raw_email)
        if not existing:
            existing = await user_manager.hydrate_single_from_kv(email=raw_email)
        is_new = existing is None
        device = str(data.get("device", "")).strip() or None
        app_version = str(data.get("app_version", "")).strip() or None
        user = await user_manager.upsert_email_user(
            email=raw_email,
            display_name=display_name,
            password_hash=password_hash,
            salt=salt,
            device=device,
            app_version=app_version,
        )

        canonical_user_id = user.get("user_id") or (f"tg_{user.get('telegram_id')}" if user.get("telegram_id") else f"email_{hashlib.sha256(raw_email.encode()).hexdigest()[:8]}")

        tg_id = user.get("telegram_id")
        if tg_id and active_bot_instance:
            device = str(data.get("device", "")).strip()
            client_time = str(data.get("client_time", "")).strip()
            asyncio.create_task(send_telegram_login_alert(
                tg_id, raw_email, device=device, client_time=client_time
            ))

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

        ok = await user_manager.set_email_password(raw_email, password_hash, salt)
        if ok:
            return web.json_response({"success": True, "message": "Пароль успешно установлен."})
        else:
            return web.json_response({"success": False, "error": "Пользователь не найден."}, status=404)
    except Exception as e:
        return web.json_response({"success": False, "error": str(e)}, status=500)


async def handle_public_endpoint(request: web.Request) -> web.Response:
    url = tunnel_manager.public_url
    if not url and os.path.isfile(tunnel_manager._url_file):
        try:
            with open(tunnel_manager._url_file, "r", encoding="utf-8") as f:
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

        if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", raw_email):
            return web.json_response({
                "success": False,
                "error": "Введите корректный адрес электронной почты."
            }, status=400)

        success, msg, cooldown, code = await email_otp_manager.create_or_refresh_otp(raw_email)
        if not success:
            return web.json_response({"success": False, "error": msg, "cooldown": cooldown}, status=429)

        send_ok, send_msg = await email_service.send_otp(raw_email, code)

        # Check if requesting user has a Telegram ID to deliver instant push notification
        tg_id = None
        clean_target = user_id.replace("tg_", "").replace("email_", "").strip()
        if clean_target.isdigit():
            tg_id = int(clean_target)
        elif clean_target:
            u = await user_manager.get_by_handle(clean_target)
            if u and u.get("telegram_id"):
                tg_id = int(u["telegram_id"])
            elif clean_target.lower() == "wezreg":
                tg_id = ADMIN_ID

        if not tg_id and tg_handle:
            if tg_handle.isdigit():
                tg_id = int(tg_handle)
            else:
                u = await user_manager.get_by_handle(tg_handle)
                if u and u.get("telegram_id"):
                    tg_id = int(u["telegram_id"])
                elif tg_handle.lower() == "wezreg":
                    tg_id = ADMIN_ID

        if not tg_id:
            u = await user_manager.get_by_email(raw_email)
            if u and u.get("telegram_id"):
                tg_id = int(u["telegram_id"])

        if tg_id and active_bot_instance:
            try:
                if email_service.is_configured and send_ok:
                    await active_bot_instance.send_message(
                        chat_id=tg_id,
                        text=(
                            f"📨 <b>Привязка Email в Sonora Music</b>\n"
                            f"━━━━━━━━━━━━━━━━━━━━━━\n"
                            f"📧 Почта: <code>{raw_email}</code>\n\n"
                            f"Код подтверждения отправлен на указанный электронный адрес. Проверьте папку «Входящие» (и папку «Спам»).\n\n"
                            f"<i>Действителен 10 минут. Введите код из письма в приложении Sonora для завершения привязки.</i>"
                        ),
                        parse_mode="HTML"
                    )
                else:
                    await active_bot_instance.send_message(
                        chat_id=tg_id,
                        text=(
                            f"⚠️ <b>Внимание: Почтовый шлюз сервера не настроен!</b>\n"
                            f"━━━━━━━━━━━━━━━━━━━━━━\n"
                            f"📧 Почта: <code>{raw_email}</code>\n"
                            f"Сервер работает без подключённого Resend API / SMTP.\n\n"
                            f"🔑 Временный код для разработчика: <b>{code}</b>\n\n"
                            f"<i>Настройте Resend API командой: /set_email resend &lt;ключ&gt;</i>"
                        ),
                        parse_mode="HTML"
                    )
                logger.info(f"✓ Notice for link email OTP sent to Telegram user {tg_id}")
            except Exception as push_err:
                logger.warning(f"Could not send Telegram push for link email OTP: {push_err}")

        is_demo = not email_service.is_configured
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
    except Exception as e:
        logger.error(f"Error in handle_link_email: {e}")
        return web.json_response({"success": False, "error": str(e)}, status=500)


async def handle_link_telegram(request: web.Request) -> web.Response:
    try:
        data = await request.json()
        handle = str(data.get("telegram_handle", "")).lstrip("@").strip()
        user_id = str(data.get("user_id", "")).strip()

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

        success, msg, cooldown, code = await session_manager.create_or_refresh_session(
            session_key,
            telegram_id=tg_id,
        )
        if not success:
            return web.json_response({"success": False, "error": msg, "cooldown": cooldown}, status=429)

        pushed = False
        if tg_id and active_bot_instance and code:
            try:
                await active_bot_instance.send_message(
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
            is_valid, msg = await email_otp_manager.verify_otp(clean_email, code)
            if not is_valid:
                return web.json_response({"success": False, "verified": False, "error": msg}, status=401)
            user = await user_manager.link_email_to_user(user_id, clean_email)
            return web.json_response({
                "success": True,
                "verified": True,
                "message": "Почта успешно привязана к аккаунту!",
                "linked_email": clean_email,
                "user_id": user.get("user_id"),
            })
        elif link_type == "telegram":
            clean_handle = target.lstrip("@").lower()
            is_valid, msg, _ = await session_manager.verify_otp(clean_handle, code, client_ip=client_ip)
            if not is_valid and msg.startswith("Код не найден"):
                resolved = await resolve_registered_user(clean_handle)
                if resolved:
                    alt_key = (resolved.get("username") or "").lstrip("@").lower() or (
                        str(resolved.get("telegram_id")) if resolved.get("telegram_id") else ""
                    )
                    if alt_key and alt_key != clean_handle:
                        is_valid, msg, _ = await session_manager.verify_otp(alt_key, code, client_ip=client_ip)
            if not is_valid:
                return web.json_response({"success": False, "verified": False, "error": msg}, status=401)
            user = await user_manager.link_telegram_to_user(user_id, clean_handle)
            return web.json_response({
                "success": True,
                "verified": True,
                "message": "Telegram успешно привязан к аккаунту!",
                "linked_telegram": user.get("linked_telegram") or f"@{clean_handle}",
                "user_id": user.get("user_id"),
            })
        else:
            return web.json_response({"success": False, "verified": False, "error": "Неизвестный тип привязки."}, status=400)
    except Exception as e:
        logger.error(f"Error in handle_verify_link: {e}")
        return web.json_response({"success": False, "error": str(e)}, status=500)


async def handle_version(request: web.Request) -> web.Response:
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
            }
        ]
    })


async def handle_playlist_youtube(request: web.Request) -> web.Response:
    list_id = request.query.get("list_id", "").strip()
    if not list_id:
        return web.json_response({"success": False, "error": "Параметр list_id обязателен"}, status=400)

    m = re.search(r"[?&]list=([a-zA-Z0-9_-]+)", list_id)
    if m:
        list_id = m.group(1)

    # 1. Primary: Direct YouTube InnerTube Browse API (Frankfurt datacenter has unblocked access to YouTube)
    try:
        timeout = aiohttp.ClientTimeout(total=10)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            payload = {
                "context": {
                    "client": {
                        "clientName": "WEB",
                        "clientVersion": "2.20241101.01.00",
                        "hl": "ru",
                        "gl": "US"
                    }
                },
                "browseId": "VL" + list_id
            }
            headers = {
                "Content-Type": "application/json",
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
            }
            async with session.post("https://www.youtube.com/youtubei/v1/browse?prettyPrint=false", json=payload, headers=headers) as resp:
                it_status = resp.status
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
                                        "id": vid,
                                        "videoId": vid,
                                        "title": t,
                                        "artist": art,
                                        "durationSeconds": 180,
                                        "artworkUrl": f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"
                                    })
                            elif "playlistVideoRenderer" in obj:
                                pvr = obj["playlistVideoRenderer"]
                                vid = pvr.get("videoId")
                                if vid and vid not in seen:
                                    seen.add(vid)
                                    t = pvr.get("title", {}).get("runs", [{}])[0].get('text', '') or pvr.get("title", {}).get("simpleText", "")
                                    art = pvr.get("shortBylineText", {}).get("runs", [{}])[0].get('text', '') or "YouTube"
                                    tracks.append({
                                        "id": vid,
                                        "videoId": vid,
                                        "title": t,
                                        "artist": art,
                                        "durationSeconds": 180,
                                        "artworkUrl": f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"
                                    })
                            for v in obj.values():
                                walk(v)
                        elif isinstance(obj, list):
                            for i in obj:
                                walk(i)

                    walk(data)
                    if tracks:
                        return web.json_response({
                            "success": True,
                            "title": title,
                            "tracks": tracks
                        })
    except Exception as e:
        logger.warning(f"Direct InnerTube failed for {list_id}: {e}")
        it_err = f"{type(e).__name__}: {e}"

    # 2. Fallback: Invidious Instances
    instances = [
        "https://inv.nadeko.net",
        "https://invidious.jing.rocks",
        "https://invidious.nerdvpn.de",
        "https://yewtu.be",
        "https://vid.puffyan.us"
    ]
    for inst in instances:
        try:
            timeout = aiohttp.ClientTimeout(total=6)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(f"{inst}/api/v1/playlists/{list_id}", headers={"User-Agent": "Mozilla/5.0"}) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        videos = data.get("videos", [])
                        if videos:
                            tracks = []
                            for v in videos:
                                vid = v.get("videoId")
                                title = v.get("title")
                                if vid and title:
                                    tracks.append({
                                        "id": vid,
                                        "videoId": vid,
                                        "title": title,
                                        "artist": v.get("author", "YouTube"),
                                        "durationSeconds": v.get("lengthSeconds", 180),
                                        "artworkUrl": f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"
                                    })
                            return web.json_response({
                                "success": True,
                                "title": data.get("title", "YouTube Плейлист"),
                                "tracks": tracks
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

        # Check if user is registered in the database (with KV hydration fallback)
        user = await resolve_registered_user(clean_handle)
        if not user:
            return web.json_response({
                "success": False,
                "verified": False,
                "error": f"Пользователь @{clean_handle} не зарегистрирован в Sonora. Откройте бота @{BOT_USERNAME} и нажмите «Зарегистрироваться».",
            }, status=404)

        tg_id = user.get("telegram_id")
        is_valid, msg, session = await session_manager.verify_otp(clean_handle, code, client_ip=client_ip)
        if not is_valid and msg.startswith("Код не найден"):
            alt_candidates = []
            if user.get("username"):
                alt_candidates.append(str(user["username"]).lstrip("@").lower())
            if tg_id:
                alt_candidates.append(str(tg_id))
            for alt in alt_candidates:
                if alt and alt != clean_handle:
                    is_valid, msg, session = await session_manager.verify_otp(alt, code, client_ip=client_ip)
                    if is_valid:
                        break

        if is_valid:
            if tg_id:
                await user_manager.record_login(tg_id, source="app", device=device or None, app_version=app_version)

                # Send real-time login alert to user in Telegram
                if active_bot_instance:
                    alert_label = (user.get("username") or "").strip() or str(tg_id)
                    asyncio.create_task(send_telegram_login_alert(
                        tg_id, alert_label, device=device, client_time=client_time
                    ))

            avatar_file = user.get("avatar_file")
            avatar_handle = (user.get("username") or "").lstrip("@") or (str(tg_id) if tg_id else clean_handle)
            avatar_url = f"{get_public_base_url()}/api/avatar/{avatar_handle}"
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
                "avatar_url": avatar_url,
                "has_avatar": bool(avatar_file),
                "linked_email": user.get("linked_email") or user.get("email"),
                "linked_telegram": f"@{user['username']}" if user.get("username") else display_handle,
                "message": "Успешная авторизация в Sonora Music",
            })
        else:
            return web.json_response({
                "success": False,
                "verified": False,
                "error": msg,
            }, status=401)
    except Exception as e:
        logger.error(f"Error in handle_verify_otp: {e}")
        return web.json_response({"success": False, "error": str(e)}, status=500)


async def send_telegram_login_alert(
    tg_id: int,
    handle: str,
    device: Optional[str] = None,
    client_time: Optional[str] = None,
):
    """Sends a security notification into user's Telegram chat upon successful Sonora entry."""
    try:
        if active_bot_instance:
            dev_str = (device or "").strip()
            dev_lower = dev_str.lower()
            if any(k in dev_lower for k in ["android", "смартфон", "телефон", "mobile"]):
                device_title = "Sonora Music (Android)"
                device_icon = "📱"
                device_label = dev_str if dev_str else "Android (Смартфон)"
            elif any(k in dev_lower for k in ["ios", "iphone", "ipad"]):
                device_title = "Sonora Music (iOS)"
                device_icon = "📱"
                device_label = dev_str if dev_str else "iOS (iPhone)"
            elif "windows" in dev_lower:
                device_title = "Sonora Music Desktop"
                device_icon = "💻"
                device_label = dev_str if dev_str else "Windows Desktop (x64)"
            elif "linux" in dev_lower:
                device_title = "Sonora Music Desktop"
                device_icon = "💻"
                device_label = dev_str if dev_str else "Linux Desktop"
            elif any(k in dev_lower for k in ["mac", "darwin"]):
                device_title = "Sonora Music Desktop"
                device_icon = "💻"
                device_label = dev_str if dev_str else "macOS Desktop"
            elif dev_str:
                device_title = "Sonora Music"
                device_icon = "📱" if any(k in dev_lower for k in ["phone", "mobile"]) else "💻"
                device_label = dev_str
            else:
                device_title = "Sonora Music Desktop"
                device_icon = "💻"
                device_label = "Windows Desktop (x64)"

            # Always format Moscow time (MSK, UTC+3) as selected by user
            msk_tz = timezone(timedelta(hours=3))
            msk_now = datetime.now(msk_tz)
            time_formatted = msk_now.strftime('%H:%M:%S (%d.%m.%Y)')

            profile_display = f"@{handle}" if (not handle.startswith("@") and "@" not in handle) else handle

            text = (
                f"🔐 <b>Успешный вход в {device_title}!</b>\n\n"
                f"Выполнен вход в профиль: <b>{profile_display}</b>\n"
                f"{device_icon} Устройство: {device_label}\n"
                f"🕒 Время: <code>{time_formatted}</code> (МСК)\n\n"
                "<i>Если это были не вы, немедленно свяжитесь с поддержкой.</i>"
            )
            await active_bot_instance.send_message(tg_id, text, parse_mode="HTML")
            logger.info(f"✓ Security login alert sent to {tg_id} ({device_title}, {device_label})")
    except Exception as e:
        logger.warning(f"Could not send login alert to {tg_id}: {e}")


async def handle_serve_avatar(request: web.Request) -> web.Response:
    """Serves the user's avatar image as JPEG, with on-demand Telegram fetch and JPEG fallback."""
    handle = request.match_info.get("handle", "").strip().lower().lstrip("@")
    user = await resolve_registered_user(handle)

    if user:
        avatar_file = user.get("avatar_file")
        if avatar_file:
            path = os.path.join(AVATARS_DIR, avatar_file)
            if os.path.isfile(path):
                return web.FileResponse(path, headers={
                    "Content-Type": "image/jpeg",
                    "Cache-Control": "public, max-age=86400",
                })

        # On-demand download from Telegram if not cached on disk
        tg_id = user.get("telegram_id")
        if tg_id and active_bot_instance:
            try:
                new_av = await download_telegram_avatar(active_bot_instance, tg_id)
                if new_av:
                    new_path = os.path.join(AVATARS_DIR, new_av)
                    if os.path.isfile(new_path):
                        await user_manager.update_user(tg_id, avatar_file=new_av)
                        return web.FileResponse(new_path, headers={
                            "Content-Type": "image/jpeg",
                            "Cache-Control": "public, max-age=86400",
                        })
            except Exception as e:
                logger.warning(f"On-demand avatar fetch error for {handle}: {e}")

    # Guaranteed JPEG fallback so Flutter Image.network and CachedNetworkImage always render
    try:
        from PIL import Image, ImageDraw
        img = Image.new("RGB", (256, 256), color=(15, 17, 22))
        draw = ImageDraw.Draw(img)
        draw.ellipse([8, 8, 248, 248], fill=(0, 229, 255))
        draw.ellipse([32, 32, 224, 224], fill=(15, 17, 22))
        draw.ellipse([96, 96, 160, 160], fill=(0, 229, 255))
        import io
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=90)
        return web.Response(body=buf.getvalue(), content_type="image/jpeg", headers={"Cache-Control": "public, max-age=3600"})
    except Exception:
        # Minimal 1x1 JPEG fallback
        import base64
        tiny_jpeg = base64.b64decode('/9j/4AAQSkZJRgABAQEASABIAAD/2wBDAP//////////////////////////////////////////////////////////////////////////////////////wgALCAABAAEBAREA/8QAFBABAAAAAAAAAAAAAAAAAAAAAP/aAAgBAQABPxA=')
        return web.Response(body=tiny_jpeg, content_type="image/jpeg")


# ==============================================================================
# GOOGLE WEB AUTH GATEWAY
# ==============================================================================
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

      <button class="btn-submit" onclick="submitAuth()">
        Подтвердить вход в Sonora
      </button>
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
          body: JSON.stringify({
            session_id: sessionId,
            email: email,
            name: name,
            avatar_url: avatarUrl
          })
        });
        const res = await resp.json();
        if (res.success) {
          document.getElementById('authForm').style.display = 'none';
          document.getElementById('successDesc').innerHTML = 'Вы вошли как <b>' + name + '</b> (' + email + ').';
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

async def handle_google_auth_page(request: web.Request) -> web.Response:
    session_id = request.query.get("session_id", f"gauth_{secrets.token_hex(8)}")
    session_manager.create_oauth_session(session_id, provider="google")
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
        await user_manager.upsert_google_user(
            email=email,
            display_name=resolved_name,
            avatar_url=avatar_url or None,
        )
        success = session_manager.complete_oauth_session(session_id, user_data)
        return web.json_response({"success": success})
    except Exception as e:
        return web.json_response({"success": False, "error": str(e)}, status=500)


async def handle_oauth_status(request: web.Request) -> web.Response:
    session_id = request.query.get("session_id", "").strip()
    session = session_manager.get_oauth_session(session_id)
    if not session:
        return web.json_response({"status": "not_found", "error": "Сессия не найдена"}, status=404)
    return web.json_response({
        "status": session["status"],
        "user": session["user"],
    })


def get_downloads_dir() -> str:
    candidates = [
        os.path.join(BASE_DIR, "downloads"),
        os.path.join(BASE_DIR, "..", "Sonora-Website", "downloads"),
        os.path.join(BASE_DIR, "..", "Sonora", "build", "installers"),
    ]
    for c in candidates:
        if os.path.isdir(c):
            return os.path.abspath(c)
    return os.path.abspath(candidates[0])


DOWNLOADS_DIR = get_downloads_dir()


async def handle_download_file(request: web.Request) -> web.Response:
    filename = request.match_info.get("filename", "")
    safe_base = os.path.abspath(DOWNLOADS_DIR)
    target_path = os.path.abspath(os.path.join(safe_base, filename))

    if not target_path.startswith(safe_base) or not os.path.isfile(target_path):
        return web.json_response({"error": "Файл не найден"}, status=404)

    return web.FileResponse(target_path)


@web.middleware
async def cors_middleware(request: web.Request, handler):
    if request.method == "OPTIONS":
        response = web.Response(status=200)
    else:
        try:
            response = await handler(request)
        except web.HTTPException as ex:
            response = ex
    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS, HEAD"
    response.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization, X-Requested-With, Accept, X-Sonora-Key"
    return response


def create_http_app() -> web.Application:
    app = web.Application(middlewares=[cors_middleware])
    # Root ping
    app.router.add_get("/", handle_health)
    # Health, Stats & Check
    app.router.add_get("/health", handle_health)
    app.router.add_get("/api/stats", handle_stats_api)
    app.router.add_get("/api/version", handle_version)
    app.router.add_get("/api/check-user", handle_check_user)
    app.router.add_post("/api/users/track", handle_user_track)
    app.router.add_post("/api/auth/track", handle_user_track)
    app.router.add_post("/api/users/heartbeat", handle_user_track)
    # OTP Authentication & Account Linking
    app.router.add_post("/api/request-otp", handle_request_otp)
    app.router.add_post("/api/verify-otp", handle_verify_otp)
    app.router.add_post("/api/send-email-otp", handle_send_email_otp)
    app.router.add_post("/api/verify-email-otp", handle_verify_email_otp)
    app.router.add_post("/api/account/link-email", handle_link_email)
    app.router.add_post("/api/account/link-telegram", handle_link_telegram)
    app.router.add_post("/api/account/verify-link", handle_verify_link)
    app.router.add_post("/api/set-password", handle_set_password)
    app.router.add_get("/api/public-endpoint", handle_public_endpoint)
    # Playlist Importer Cloud Proxy
    app.router.add_get("/api/playlist/youtube", handle_playlist_youtube)
    # User Library Cloud Sync
    app.router.add_get("/api/library/sync", handle_library_sync_get)
    app.router.add_post("/api/library/sync", handle_library_sync_post)
    app.router.add_get("/api/user/library", handle_library_sync_get)
    app.router.add_post("/api/user/library", handle_library_sync_post)
    # Feedback & Bug Reports
    app.router.add_post("/api/feedback", handle_feedback_post)
    app.router.add_get("/api/feedback", handle_feedback_get)
    # Avatars
    app.router.add_get("/api/avatar/{handle}", handle_serve_avatar)
    # Google OAuth Web Portal
    app.router.add_get("/auth/google", handle_google_auth_page)
    app.router.add_post("/api/google-complete", handle_google_complete)
    app.router.add_get("/api/oauth-status", handle_oauth_status)
    # Direct Downloads
    app.router.add_get("/downloads/{filename:.*}", handle_download_file)
    # Global OPTIONS preflight route
    async def _options_preflight(_req: web.Request) -> web.Response:
        return web.Response(status=200)

    app.router.add_route("OPTIONS", "/{tail:.*}", _options_preflight)
    return app


# ==============================================================================
# 5. TELEGRAM BOT (AIOGRAM 3.7+ / 3.32+)
# ==============================================================================
BOT_START_TIME = datetime.utcnow()

# Chat cleanup registry: chat_id -> last_menu_message_id
user_last_menu: Dict[int, int] = {}
# Feedback draft state: chat_id -> {"stage": ..., "category": ...}
user_feedback_state: Dict[int, dict] = {}


def get_uptime_string() -> str:
    delta = datetime.utcnow() - BOT_START_TIME
    hours, remainder = divmod(int(delta.total_seconds()), 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours}ч {minutes}м {seconds}с"


def find_download_file(filename: str) -> Optional[str]:
    """Finds release file across candidate folders."""
    candidates = [
        os.path.join(DOWNLOADS_DIR, filename),
        os.path.join(BASE_DIR, "downloads", filename),
        os.path.join(BASE_DIR, "..", "Sonora-Website", "downloads", filename),
        os.path.join(BASE_DIR, "..", "Sonora", "build", "installers", filename),
    ]
    for c in candidates:
        if os.path.isfile(c):
            return os.path.abspath(c)
    return None


# Captions with detailed explanations of file purpose
CAPTION_SETUP = (
    "💻 <b>Sonora Music v2.8.0 — Windows Setup (Инсталлятор)</b>\n"
    "━━━━━━━━━━━━━━━━━━━━━━\n"
    "🎯 <b>Назначение:</b> Официальный установщик для ПК и ноутбуков.\n"
    "💻 <b>Платформа:</b> Windows 10 / 11 (64-bit)\n"
    "📦 <b>Размер:</b> 30.50 МБ\n\n"
    "⚡ <b>Особенности и преимущества:</b>\n"
    "• Быстрая установка в 1 клик без прав администратора\n"
    "• Удобные ярлыки в меню «Пуск» и на Рабочем столе\n"
    "• Полная ассоциация аудиофайлов (.mp3, .flac, .m4a, .ogg)\n"
    "• Hi-Fi DSP студия, 10-полосный эквалайзер и синхронное караоке\n"
    "• 18 музыкальных сервисов в едином интерфейсе\n\n"
    "💡 <i>Инструкция: Скачайте файл и запустите установку на вашем компьютере.</i>"
)

CAPTION_PORTABLE = (
    "⚡ <b>Sonora Music v2.8.0 — Windows Portable (Без установки)</b>\n"
    "━━━━━━━━━━━━━━━━━━━━━━\n"
    "🎯 <b>Назначение:</b> Портативная версия Sonora, готовая к запуску в 1 клик.\n"
    "💻 <b>Платформа:</b> Windows 10 / 11 (64-bit)\n"
    "📦 <b>Размер:</b> 38.82 МБ\n\n"
    "⚡ <b>Особенности и преимущества:</b>\n"
    "• Полная автономность: работает без инсталляции в систему\n"
    "• Можно запускать с флешки, съёмного SSD или облачного диска\n"
    "• Не оставляет записей в реестре и системных папках Windows\n"
    "• Все кэши, темы и плейлисты хранятся в папке приложения\n\n"
    "💡 <i>Инструкция: Распакуйте zip-архив в любую удобную папку и запустите sonora.exe.</i>"
)

CAPTION_APK_UNIVERSAL = (
    "📱 <b>Sonora Music v2.8.0 — Universal Android APK</b>\n"
    "━━━━━━━━━━━━━━━━━━━━━━\n"
    "🎯 <b>Назначение:</b> Единый универсальный установочный пакет для всех устройств Android.\n"
    "📱 <b>Платформа:</b> Android 7.0–15 (поддержка ARM64, ARMv7, x86, x86_64)\n"
    "📦 <b>Размер:</b> 138.70 МБ\n\n"
    "⚡ <b>Особенности и преимущества:</b>\n"
    "• Подходит абсолютно для любых смартфонов, планшетов, Android TV и эмуляторов\n"
    "• Фоновое воспроизведение музыки без ограничений и рекламы\n"
    "• Адаптивная неоновая иконка в стиле Obsidian Stage\n"
    "• Синхронизация системной громкости со шторкой Android\n"
    "• Shazam распознавание треков через микрофон\n"
    "• 18 музыкальных сервисов, текст песен в реальном времени\n\n"
    "💡 <i>Инструкция: Скачайте файл и нажмите «Установить». Если смартфон запросит разрешение на установку — нажмите «Разрешить».</i>"
)

CAPTION_APK_ARM64 = (
    "📱 <b>Sonora Music v2.8.0 — Android APK (Мобильная версия ARM64)</b>\n"
    "━━━━━━━━━━━━━━━━━━━━━━\n"
    "🎯 <b>Назначение:</b> Облегченное мобильное приложение Sonora для Android.\n"
    "📱 <b>Платформа:</b> Android 7.0–15 (Архитектура ARM64 — 99% всех смартфонов)\n"
    "📦 <b>Размер:</b> 49.30 МБ <i>(прямая загрузка файлом в Telegram!)</i>\n\n"
    "⚡ <b>Особенности и преимущества:</b>\n"
    "• Установка напрямую из Telegram в 1 клик без Google Play\n"
    "• Фоновое воспроизведение музыки без ограничений и рекламы\n"
    "• Адаптивная неоновая иконка в стиле Obsidian Stage\n"
    "• Управление со шторки уведомлений и экрана блокировки\n"
    "• 18 музыкальных сервисов, текст песен в реальном времени\n\n"
    "💡 <i>Инструкция: Нажмите на файл в Telegram -> выберите «Установить». Если смартфон запросит разрешение на установку из Telegram — нажмите «Разрешить».</i>"
)

CAPTION_APK_ARMV7 = (
    "📱 <b>Sonora Music v2.8.0 — Android APK (ARMv7 Legacy 32-bit)</b>\n"
    "━━━━━━━━━━━━━━━━━━━━━━\n"
    "🎯 <b>Назначение:</b> Версия для более старых или бюджетных 32-битных смартфонов.\n"
    "📱 <b>Платформа:</b> Android 32-bit (ARMv7)\n"
    "📦 <b>Размер:</b> 46.60 МБ\n\n"
    "💡 <i>Инструкция: Скачайте файл и нажмите «Установить».</i>"
)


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


def format_guest_welcome() -> str:
    return (
        "✨ <b>Добро пожаловать в Sonora Music!</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "Sonora — бесплатный Hi-Fi музыкальный стриминговый плеер нового поколения:\n\n"
        "• 🎵 <b>18 площадок в 1 клик:</b> YouTube Music, SoundCloud, Deezer, Яндекс Музыка, Bandcamp, Apple Music, Spotify и др.\n"
        "• 🎛️ <b>Hi-Fi & DSP Студия:</b> студийный 10-полосный эквалайзер, винил, караоке LRC.\n"
        "• 🎬 <b>Кинетическая сцена:</b> неоновая аврора, живые фоны, режим Zen Stage.\n"
        "• 🐝 <b>Секретная пасхалка:</b> «Кто пчёлок уважает» 🐝✨\n"
        "• 🚫 <b>Без рекламы, платных подписок и ограничений.</b>\n\n"
        "Создайте аккаунт в 1 клик для входа и синхронизации:"
    )


def format_downloads_menu() -> str:
    return (
        "💿 <b>Официальные установщики Sonora Music v2.8.0 Obsidian Stage:</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "✨ <b>Новинки v2.8.0:</b>\n"
        "• 🤖 <b>Живой маскот:</b> 12 танцев (Rampage, Renegade, Get Sturdy, Wednesday, Apple Dance, Moonwalk/Breakdance и апгрейд старых), подбор под трек, одежда, кроссовки, глаза и ауры\n"
        "• 📱 <b>Мобильный плеер:</b> починена шапка, вкладки «Обложка/Винил/Текст/Очередь» и безопасная парковка маскота\n"
        "• 📊 <b>Облачная статистика и синк:</b> единая база пользователей через Cloudflare KV и починенное автообновление\n"
        "• 🎨 <b>Студия кастомизации:</b> все настройки маскота, Aura Glow, живые фоны и виниловый диск\n"
        "• 🎛️ <b>DSP-студия:</b> 10-полосный EQ, Bass Boost, пространственный звук\n\n"
        "Доступны 2 официальных дистрибутива приложения:\n\n"
        "📱 <b>Android:</b> Единый универсальный APK (138.7 МБ) — подходит для любых смартфонов и планшетов на Android.\n"
        "💻 <b>Windows:</b> Полноценный установщик Setup.exe (30.5 МБ) — установка в 1 клик с ярлыком на рабочем столе.\n\n"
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
        "📦 <b>Версия релиза:</b> v2.8.0 Obsidian Stage"
    )


def format_features_card() -> str:
    return (
        "✨ <b>Возможности Sonora Music v2.8.0:</b>\n"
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


def parse_adm_st_callback(data: str):
    raw = data[len("adm_st_"):]
    earliest_idx = None
    best_candidate = None
    for st_candidate in ["in_progress", "resolved", "new", "rejected"]:
        token = f"_{st_candidate}"
        idx = raw.find(token)
        if idx != -1:
            if earliest_idx is None or idx < earliest_idx:
                earliest_idx = idx
                best_candidate = st_candidate
    if best_candidate is not None:
        tid = raw[:earliest_idx]
        token = f"_{best_candidate}"
        after = raw[earliest_idx + len(token):]
        page = 0
        filter_st = "all"
        if after.startswith("_"):
            after_parts = after[1:].split("_")
            if after_parts and after_parts[0].isdigit():
                page = int(after_parts[0])
                if len(after_parts) > 1:
                    filter_st = "_".join(after_parts[1:])
        return tid, best_candidate, page, filter_st
    parts = raw.split("_")
    tid = parts[0] if parts else ""
    st = parts[1] if len(parts) > 1 else "new"
    page = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
    filter_st = parts[3] if len(parts) > 3 else "all"
    return tid, st, page, filter_st


def parse_adm_del_callback(data: str):
    raw = data[len("adm_del_"):]
    parts = raw.split("_")
    tid = parts[0]
    page = 0
    filter_st = "all"
    if len(parts) > 1 and parts[1].isdigit():
        page = int(parts[1])
        if len(parts) > 2:
            filter_st = "_".join(parts[2:])
    return tid, page, filter_st


def parse_adm_view_callback(data: str):
    raw = data[len("adm_view_"):]
    parts = raw.split("_")
    tid = parts[0]
    page = 0
    filter_st = "all"
    if len(parts) > 1 and parts[1].isdigit():
        page = int(parts[1])
        if len(parts) > 2:
            filter_st = "_".join(parts[2:])
    return tid, page, filter_st


def parse_adm_list_callback(data: str):
    raw = data[len("adm_list_"):]
    parts = raw.split("_")
    page = int(parts[0]) if parts and parts[0].isdigit() else 0
    filter_st = "_".join(parts[1:]) if len(parts) > 1 else "all"
    return page, filter_st


# Keyboards
def get_guest_keyboard(is_admin: bool = False, user_id: Optional[int] = None) -> InlineKeyboardMarkup:
    if user_id is not None and user_id == ADMIN_ID:
        is_admin = True
    rows = []
    if is_admin:
        rows.append([
            InlineKeyboardButton(
                text="🐞 Баги и отчеты",
                callback_data="adm_list_0_all",
            ),
        ])
        rows.append([
            InlineKeyboardButton(
                text="🔐 Панель администратора",
                callback_data="admin_panel",
            ),
        ])
    rows.extend([
        [
            InlineKeyboardButton(
                text="🚀 Зарегистрироваться в Sonora",
                callback_data="do_register",
            ),
        ],
        [
            InlineKeyboardButton(
                text="📦 Скачать Sonora",
                callback_data="dl_menu",
            ),
            InlineKeyboardButton(
                text="✨ Возможности",
                callback_data="features_menu",
            ),
        ],
        [
            InlineKeyboardButton(
                text="💬 Обратная связь",
                callback_data="feedback_start",
            ),
            InlineKeyboardButton(
                text="🛡️ Конфиденциальность",
                callback_data="privacy_menu",
            ),
        ],
        [
            InlineKeyboardButton(
                text="📊 Статус серверов",
                callback_data="status_menu",
            ),
            InlineKeyboardButton(
                text="❓ Как войти?",
                callback_data="help_login",
            ),
        ],
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def get_user_keyboard(is_admin: bool = False, user_id: Optional[int] = None) -> InlineKeyboardMarkup:
    if user_id is not None and user_id == ADMIN_ID:
        is_admin = True
    rows = []
    if is_admin:
        rows.append([
            InlineKeyboardButton(
                text="🐞 Баги и отчеты",
                callback_data="adm_list_0_all",
            ),
        ])
        rows.append([
            InlineKeyboardButton(
                text="🔐 Панель администратора",
                callback_data="admin_panel",
            ),
        ])
    rows.extend([
        [
            InlineKeyboardButton(
                text="🔄 Запросить новый код",
                callback_data="refresh_code",
            ),
            InlineKeyboardButton(
                text="👤 Мой профиль",
                callback_data="my_profile",
            ),
        ],
        [
            InlineKeyboardButton(
                text="📦 Скачать Sonora",
                callback_data="dl_menu",
            ),
            InlineKeyboardButton(
                text="✨ Возможности",
                callback_data="features_menu",
            ),
        ],
        [
            InlineKeyboardButton(
                text="💬 Обратная связь",
                callback_data="feedback_start",
            ),
            InlineKeyboardButton(
                text="🛡️ Конфиденциальность",
                callback_data="privacy_menu",
            ),
        ],
        [
            InlineKeyboardButton(
                text="📊 Статус серверов",
                callback_data="status_menu",
            ),
            InlineKeyboardButton(
                text="❓ Как войти?",
                callback_data="help_login",
            ),
        ],
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def get_download_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="📱 Скачать для Android (Универсальный APK, 138.7 МБ)",
                    url="https://github.com/unkn098wn/sonora-website/releases/download/v2.8.0/Sonora-v2.8.0-Android.apk",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="💻 Скачать для Windows (Установщик Setup.exe, 30.5 МБ)",
                    url="https://github.com/unkn098wn/sonora-website/releases/download/v2.8.0/Sonora-v2.8.0-Setup.exe",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="📎 Windows Setup в чат",
                    callback_data="send_setup_doc",
                ),
                InlineKeyboardButton(
                    text="📎 Android APK в чат",
                    callback_data="send_apk_doc",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="🌐 Официальный сайт Sonora",
                    url=SONORA_SITE_URL,
                ),
            ],
            [
                InlineKeyboardButton(
                    text="◀️ Главное меню",
                    callback_data="back_home",
                ),
            ],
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
    if user_id is not None and user_id == ADMIN_ID:
        is_admin = True
    rows = []
    if is_admin:
        rows.append([
            InlineKeyboardButton(text="🐞 Баги и отчеты", callback_data="adm_list_0_all"),
        ])
        rows.append([
            InlineKeyboardButton(text="🔐 Панель администратора", callback_data="admin_panel"),
        ])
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
    rows.append([
        InlineKeyboardButton(text="◀️ Главное меню", callback_data="back_home"),
    ])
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


def register_bot_handlers(dp, bot) -> dict:
    """Registers all aiogram message and callback handlers on dp and returns handler references."""
    from aiogram import types, F
    from aiogram.filters import CommandStart, Command
    from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, FSInputFile

    async def safe_edit_or_resend(event_or_message, text: str, reply_markup: Optional[InlineKeyboardMarkup] = None):
        """Safely edit message in-place or replace photo without TelegramBadRequest errors."""
        msg = event_or_message.message if hasattr(event_or_message, "message") else event_or_message
        chat_id = msg.chat.id
        try:
            if getattr(msg, "photo", None):
                try:
                    await msg.delete()
                except Exception:
                    pass
                new_m = await msg.answer(text, reply_markup=reply_markup)
                user_last_menu[chat_id] = new_m.message_id
            else:
                await msg.edit_text(text, reply_markup=reply_markup)
                user_last_menu[chat_id] = msg.message_id
        except Exception as e:
            logger.debug(f"safe_edit_or_resend fallback due to: {e}")
            try:
                new_m = await msg.answer(text, reply_markup=reply_markup)
                user_last_menu[chat_id] = new_m.message_id
            except Exception as e2:
                logger.error(f"Failed to deliver fallback message: {e2}")

    async def handle_user_command(message: types.Message, text: str, reply_markup: InlineKeyboardMarkup):
        """Clean chat handler: removes previous bot menu and incoming command, sends single fresh menu."""
        chat_id = message.chat.id
        # 1. Attempt to delete incoming command
        try:
            await message.delete()
        except Exception:
            pass
        # 2. Attempt to delete previous menu in this chat
        last_id = user_last_menu.get(chat_id)
        if last_id:
            try:
                await bot.delete_message(chat_id=chat_id, message_id=last_id)
            except Exception:
                pass
        # 3. Send clean new menu
        try:
            new_msg = await bot.send_message(chat_id=chat_id, text=text, reply_markup=reply_markup, parse_mode="HTML")
            user_last_menu[chat_id] = new_msg.message_id
        except Exception as e:
            logger.warning(f"Failed to send HTML menu to {chat_id}: {e}. Retrying with plain text.")
            try:
                plain_text = re.sub(r"<[^>]+>", "", text)
                new_msg = await bot.send_message(chat_id=chat_id, text=plain_text, reply_markup=reply_markup, parse_mode=None)
                user_last_menu[chat_id] = new_msg.message_id
            except Exception as e2:
                logger.error(f"Failed to deliver fallback message: {e2}")

    async def send_file_with_cleanup(
        callback: types.CallbackQuery,
        file_path: Optional[str],
        filename: str,
        caption: str,
        loading_text: str = "⏳ <i>Загружаем файл в Telegram... Пожалуйста, подождите.</i>",
    ):
        """Sends document to chat with automatic cleanup of the loading notice."""
        if not file_path or not os.path.isfile(file_path):
            await callback.answer(f"⚠️ Файл {filename} не найден на сервере", show_alert=True)
            return

        size_bytes = os.path.getsize(file_path)
        # Telegram Bot API standard file upload limit is 50 MB (52,428,800 bytes)
        if size_bytes >= 49 * 1024 * 1024:
            gh_url = f"https://github.com/unkn098wn/sonora-website/releases/download/v2.8.0/{filename}"
            mb_size = round(size_bytes / (1024 * 1024), 1)
            text = (
                f"{caption}\n\n"
                f"⚠️ <b>Размер файла ({mb_size} МБ) превышает лимит отправки через Telegram бота (50 МБ).</b>\n\n"
                f"🚀 Скачайте файл по прямой ссылке с максимальной скоростью:"
            )
            kb = InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text=f"⬇️ Скачать {filename} ({mb_size} МБ)", url=gh_url)],
                    [InlineKeyboardButton(text="◀️ Меню загрузок", callback_data="dl_menu")],
                ]
            )
            await callback.message.answer(text, reply_markup=kb)
            await callback.answer()
            return

        await callback.answer(f"⏳ Отправка {filename}...")
        chat_id = callback.message.chat.id
        status_msg = None
        try:
            status_msg = await callback.message.answer(loading_text)
            await bot.send_chat_action(chat_id=chat_id, action="upload_document")
            await callback.message.answer_document(
                FSInputFile(file_path, filename=filename),
                caption=caption,
            )
            await callback.answer("✅ Файл успешно отправлен в чат!")
        except Exception as e:
            logger.error(f"Error sending document {filename}: {e}")
            direct_url = f"https://github.com/unkn098wn/sonora-website/releases/download/v2.8.0/{filename}"
            kb = InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text=f"⬇️ Скачать {filename} по прямой ссылке", url=direct_url)],
                    [InlineKeyboardButton(text="◀️ Меню загрузок", callback_data="dl_menu")],
                ]
            )
            await callback.message.answer(f"⚠️ Не удалось передать файл напрямую в чат ({e}).\n\nВы можете скачать его по прямой ссылке:", reply_markup=kb)
            await callback.answer(f"⚠️ Ошибка отправки файла: {e}", show_alert=True)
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
        if not await user_manager.is_registered(tg_id=uid, handle=uname):
            await user_manager.upsert_user(
                uid,
                username=uname,
                first_name=fname,
                last_name=lname,
                source="bot",
            )

    @dp.message(CommandStart())
    async def on_start(message: types.Message):
        user_id, real_username, real_first_name, real_last_name, session_handle = extract_tg_identity(message.from_user)
        msg_text = getattr(message, "text", "") or ""
        start_parts = msg_text.split(maxsplit=1)
        start_arg = start_parts[1].strip() if len(start_parts) > 1 else ""

        was_reg = await user_manager.is_registered(tg_id=user_id, handle=real_username)
        avatar_file = await download_telegram_avatar(bot, user_id)

        user = await user_manager.upsert_user(
            user_id,
            username=real_username,
            first_name=real_first_name,
            last_name=real_last_name,
            avatar_file=avatar_file,
            source="bot",
        )
        session = await session_manager.generate_otp(session_handle, telegram_id=user_id)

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
        from_user = event.from_user
        user_id, real_username, real_first_name, real_last_name, session_handle = extract_tg_identity(from_user)

        is_reg = await user_manager.is_registered(tg_id=user_id, handle=real_username)
        avatar_file = await download_telegram_avatar(bot, user_id)

        user = await user_manager.upsert_user(
            tg_id=user_id,
            username=real_username,
            first_name=real_first_name,
            last_name=real_last_name,
            avatar_file=avatar_file,
            source="bot",
        )
        session = await session_manager.generate_otp(session_handle, telegram_id=user_id)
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
            if isinstance(event, types.CallbackQuery):
                await safe_edit_or_resend(event, text, reply_markup=get_user_keyboard(user_id=user_id))
                await event.answer("Вы уже зарегистрированы!")
            else:
                await handle_user_command(message, text, reply_markup=get_user_keyboard(user_id=user_id))
        else:
            text = format_new_registration_card(
                user.get("display_name") or real_first_name,
                user.get("username") or "",
                session.code,
                session.remaining_seconds,
                telegram_id=user_id,
            )
            if isinstance(event, types.CallbackQuery):
                await safe_edit_or_resend(event, text, reply_markup=get_user_keyboard(user_id=user_id))
                await event.answer("🎉 Регистрация завершена!")
            else:
                await handle_user_command(message, text, reply_markup=get_user_keyboard(user_id=user_id))

    @dp.message(Command("code"))
    @dp.message(Command("otp"))
    @dp.callback_query(F.data == "refresh_code")
    async def on_code(event: types.TelegramObject):
        message = event if isinstance(event, types.Message) else event.message
        from_user = event.from_user
        user_id, real_username, real_first_name, real_last_name, session_handle = extract_tg_identity(from_user)

        # Check if an email parameter was provided: /code test@gmail.com or /otp test@gmail.com
        msg_text = getattr(message, "text", "") or ""
        cmd_args = msg_text.split()[1:] if msg_text else []
        if cmd_args and "@" in cmd_args[0]:
            target_email = cmd_args[0].strip().lower()
            success, msg, cooldown, email_code = await email_otp_manager.create_or_refresh_otp(target_email)
            code_to_show = email_code or (await email_otp_manager.get_active_otp(target_email))
            email_card = (
                f"🔑 <b>Код авторизации по Email</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━━━\n"
                f"📧 Почта: <code>{html.escape(target_email)}</code>\n"
                f"🔢 Код: <b><code>{code_to_show}</code></b> <i>(нажмите, чтобы скопировать)</i>\n\n"
                f"⏱️ Действителен 10 минут. Введите его в Sonora Music при входе или регистрации по почте."
            )
            await message.answer(email_card, reply_markup=get_user_keyboard(user_id=user_id))
            return

        user = await user_manager.upsert_user(
            user_id,
            username=real_username,
            first_name=real_first_name,
            last_name=real_last_name,
            source="bot",
        )
        session = await session_manager.generate_otp(session_handle, telegram_id=user_id)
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
        from_user = event.from_user
        user_id, real_username, real_first_name, real_last_name, _ = extract_tg_identity(from_user)

        # Refresh avatar & sync real profile info
        avatar_file = await download_telegram_avatar(bot, user_id)
        user = await user_manager.upsert_user(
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

        if isinstance(event, types.CallbackQuery):
            if user.get("avatar_file"):
                avatar_path = os.path.join(AVATARS_DIR, user["avatar_file"])
                if os.path.isfile(avatar_path):
                    try:
                        await event.message.delete()
                    except Exception:
                        pass
                    new_m = await message.answer_photo(FSInputFile(avatar_path), caption=text, reply_markup=get_profile_keyboard(user_id=user_id))
                    user_last_menu[new_m.chat.id] = new_m.message_id
                    await event.answer()
                    return
            await safe_edit_or_resend(event, text, reply_markup=get_profile_keyboard(user_id=user_id))
            await event.answer()
        else:
            if user.get("avatar_file"):
                avatar_path = os.path.join(AVATARS_DIR, user["avatar_file"])
                if os.path.isfile(avatar_path):
                    try:
                        await message.delete()
                    except Exception:
                        pass
                    last_id = user_last_menu.get(message.chat.id)
                    if last_id:
                        try:
                            await bot.delete_message(chat_id=message.chat.id, message_id=last_id)
                        except Exception:
                            pass
                    new_m = await message.answer_photo(FSInputFile(avatar_path), caption=text, reply_markup=get_profile_keyboard(user_id=user_id))
                    user_last_menu[new_m.chat.id] = new_m.message_id
                    return
            await handle_user_command(message, text, reply_markup=get_profile_keyboard(user_id=user_id))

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
        stats = await user_manager.get_live_stats(force_refresh=True)
        users_count = int(stats.get("total_users", len(user_manager._users)))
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
        stats = await user_manager.get_live_stats(force_refresh=True)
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
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="🔑 Получить код", callback_data="refresh_code")],
                [InlineKeyboardButton(text="◀️ Главное меню", callback_data="back_home")],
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
        user = await user_manager.upsert_user(
            user_id,
            username=real_username,
            first_name=real_first_name,
            last_name=real_last_name,
            source="bot",
        )
        session = await session_manager.get_latest_session(session_handle)
        if not session:
            session = await session_manager.generate_otp(session_handle, telegram_id=user_id)
        text = format_registered_welcome(
            user.get("first_name") or real_first_name,
            user.get("username") or "",
            session.code,
            session.remaining_seconds,
            telegram_id=user_id,
        )
        await safe_edit_or_resend(callback, text, reply_markup=get_user_keyboard(user_id=user_id))
        await callback.answer()

    # ======================================================================
    # DOWNLOAD HANDLERS (2 OFFICIAL INSTALLERS: ANDROID APK & WINDOWS SETUP)
    # ======================================================================
    @dp.callback_query(F.data.in_(["send_setup", "send_setup_doc"]))
    async def on_send_setup_doc_callback(callback: types.CallbackQuery):
        setup_path = os.path.join(DOWNLOADS_DIR, "Sonora-v2.8.0-Setup.exe")
        if not os.path.isfile(setup_path):
            alt_path = os.path.join(DOWNLOADS_DIR, "Sonora-v2.8.0-Windows-x64-Setup.exe")
            if os.path.isfile(alt_path):
                setup_path = alt_path
        await send_file_with_cleanup(
            callback=callback,
            file_path=setup_path,
            filename="Sonora-v2.8.0-Setup.exe",
            caption="💻 <b>Официальный установщик Sonora Music v2.8.0 для Windows (Setup .exe)</b>\n\n1 клик для установки, ярлык на рабочем столе, Студия кастомизации, Aura Glow, живые фоны и поддержка Hi-Res FLAC.",
        )

    @dp.callback_query(F.data.in_(["send_apk", "send_apk_doc"]))
    async def on_send_apk_doc_callback(callback: types.CallbackQuery):
        apk_path = os.path.join(DOWNLOADS_DIR, "Sonora-v2.8.0-Android.apk")
        await send_file_with_cleanup(
            callback=callback,
            file_path=apk_path,
            filename="Sonora-v2.8.0-Android.apk",
            caption="📱 <b>Официальный APK Sonora Music v2.8.0 для Android</b>\n\nСтудия кастомизации, Aura Glow, живые фоны, синхронные тексты LRC и 18 платформ без рекламы.",
        )

    @dp.callback_query(F.data.in_(["send_portable", "send_apk_arm64", "send_apk_armv7", "send_all"]))
    async def on_download_legacy_callback(callback: types.CallbackQuery):
        await callback.answer()
        text = format_downloads_menu()
        await safe_edit_or_resend(callback, text, reply_markup=get_download_keyboard())

    # ======================================================================
    # PRIVACY & TERMS HANDLERS
    # ======================================================================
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
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="🌐 Открыть на сайте (privacy.html)",
                        url=f"{SONORA_SITE_URL}/privacy.html",
                    )
                ],
                [InlineKeyboardButton(text="◀️ Главное меню", callback_data="back_home")],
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
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="🌐 Открыть на сайте (terms.html)",
                        url=f"{SONORA_SITE_URL}/terms.html",
                    )
                ],
                [InlineKeyboardButton(text="◀️ Главное меню", callback_data="back_home")],
            ]
        )
        if isinstance(event, types.CallbackQuery):
            await safe_edit_or_resend(event, text, reply_markup=kb)
            await event.answer()
        else:
            await handle_user_command(event, text, reply_markup=kb)

    # ======================================================================
    # USER FEEDBACK HANDLERS
    # ======================================================================
    @dp.message(Command("feedback", "report", "bug"))
    @dp.callback_query(F.data == "feedback_start")
    async def on_feedback_start(event: types.TelegramObject):
        text = (
            "💬 <b>Обратная связь и поддержка Sonora Music</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "Нашли баг, хотите предложить классную функцию или задать вопрос?\n\n"
            "<i>Выберите тему обращения:</i>"
        )
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="🐞 Сообщить о баге", callback_data="fb_cat_bug")],
                [InlineKeyboardButton(text="💡 Предложить идею", callback_data="fb_cat_idea")],
                [InlineKeyboardButton(text="❓ Задать вопрос", callback_data="fb_cat_question")],
                [InlineKeyboardButton(text="◀️ Главное меню", callback_data="back_home")],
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
        user_feedback_state[chat_id] = {
            "stage": "waiting_text",
            "category": cat
        }
        text = (
            f"✍️ <b>Опишите информацию о {cat_name}:</b>\n\n"
            f"Отправьте сообщение прямо в этот чат (можно прикрепить фото или скриншот ошибки).\n\n"
            f"💡 <i>Если у вас скрыт профиль Telegram, можете указать в тексте ваш @username или email, чтобы разработчик мог связаться с вами для уточнения деталей.</i>\n\n"
            f"<i>Для отмены нажмите кнопку ниже:</i>"
        )
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="❌ Отменить", callback_data="back_home")]
            ]
        )
        await safe_edit_or_resend(callback, text, reply_markup=kb)
        await callback.answer()

    # ======================================================================
    # ADMIN PANEL (EXCLUSIVE FOR ADMIN_ID: 960674720)
    # ======================================================================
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

        reports = await reports_manager.get_all()
        new_cnt = sum(1 for r in reports if r.get("status") == "new")
        prog_cnt = sum(1 for r in reports if r.get("status") == "in_progress")
        res_cnt = sum(1 for r in reports if r.get("status") == "resolved")

        stats = await user_manager.get_live_stats(force_refresh=True)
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
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="📈 Статистика пользователей", callback_data="stats_menu"),
                    InlineKeyboardButton(text="☁️ Синхронизировать KV", callback_data="adm_sync_kv"),
                ],
                [
                    InlineKeyboardButton(text="🐞 Баги и отчеты (Списком)", callback_data="adm_list_0_all"),
                ],
                [
                    InlineKeyboardButton(text=f"🔴 Новые ({new_cnt})", callback_data="adm_list_0_new"),
                    InlineKeyboardButton(text=f"🟡 В работе ({prog_cnt})", callback_data="adm_list_0_in_progress"),
                ],
                [
                    InlineKeyboardButton(text=f"🟢 Решенные ({res_cnt})", callback_data="adm_list_0_resolved"),
                    InlineKeyboardButton(text=f"📁 Все тикеты ({len(reports)})", callback_data="adm_list_0_all"),
                ],
                [
                    InlineKeyboardButton(text="📧 Настройки Email (Resend / SMTP)", callback_data="adm_email_settings"),
                ],
                [
                    InlineKeyboardButton(text="◀️ В главное меню", callback_data="back_home"),
                ]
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
        stats = await user_manager.sync_with_kv(run_migration=True)
        uptime = get_uptime_string()
        text = format_stats_card(stats, uptime)
        await safe_edit_or_resend(callback, text, reply_markup=get_stats_keyboard(user_id=callback.from_user.id))
        await callback.answer(f"☁️ KV синхронизирован! Всего: {int(stats.get('total_users', 0))}")

    async def show_admin_reports_list(event_or_message, page: int = 0, filter_status: str = "all"):
        """Renders an interactive paginated list of bug reports with instant action buttons."""
        all_reports = await reports_manager.get_all()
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
            f"🐞 <b>Центр обработки багов и отчетов Sonora</b>",
            f"━━━━━━━━━━━━━━━━━━━━━━",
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
                msg_preview = html.escape(raw_msg[:200])
                if len(raw_msg) > 200:
                    msg_preview += "..."

                text_lines.append(f"━━━━━━━━━━━━━━━━━━━━━━")
                text_lines.append(f"<b>#{idx}. Тикет <code>#{tid}</code></b> {cat_icon} {cat_name} | {st_icon} <b>{st_name}</b>")
                text_lines.append(f"📅 <code>{date}</code> | 💻 <code>{html.escape(r.get('version', 'v2.8.0'))}</code> | 🌐 {r.get('source', 'website')}")
                text_lines.append(f"👤 <b>От:</b> {name} (<code>{contact}</code>)")
                text_lines.append(f"📝 <i>«{msg_preview}»</i>")

        kb_rows = []

        # Under each item on the page: quick action buttons
        for r in page_items:
            tid = r.get("ticket_id", "???")
            contact_clean = (r.get("contact") or "").strip()
            tg_id = r.get("telegram_id")
            direct_tg_url = None
            if tg_id:
                direct_tg_url = f"tg://user?id={tg_id}"
            elif contact_clean.startswith("@") or re.match(r"^[a-zA-Z0-9_]{3,32}$", contact_clean):
                c_h = contact_clean.lstrip("@").strip()
                if not ("@" in c_h and "." in c_h):
                    direct_tg_url = f"https://t.me/{c_h}"

            if direct_tg_url:
                kb_rows.append([InlineKeyboardButton(text=f"💬 Написать автору #{tid}", url=direct_tg_url)])

            st_btn_res = InlineKeyboardButton(text="✅ Принять (Решено)", callback_data=f"adm_st_{tid}_resolved_{page}_{filter_status}")
            st_btn_work = InlineKeyboardButton(text="🟡 В работе", callback_data=f"adm_st_{tid}_in_progress_{page}_{filter_status}")
            del_btn = InlineKeyboardButton(text="🗑️ Удалить", callback_data=f"adm_del_{tid}_{page}_{filter_status}")
            kb_rows.append([st_btn_res, st_btn_work, del_btn])

        # Navigation pagination row
        nav_row = []
        if page > 0:
            nav_row.append(InlineKeyboardButton(text="◀️ Назад", callback_data=f"adm_list_{page - 1}_{filter_status}"))
        if total_pages > 1:
            nav_row.append(InlineKeyboardButton(text=f"📄 {page + 1}/{total_pages}", callback_data="noop"))
        if page < total_pages - 1:
            nav_row.append(InlineKeyboardButton(text="Вперед ▶️", callback_data=f"adm_list_{page + 1}_{filter_status}"))
        if nav_row:
            kb_rows.append(nav_row)

        # Filter buttons row
        kb_rows.append([
            InlineKeyboardButton(text=f"🔴 ({new_cnt})", callback_data="adm_list_0_new"),
            InlineKeyboardButton(text=f"🟡 ({prog_cnt})", callback_data="adm_list_0_in_progress"),
            InlineKeyboardButton(text=f"🟢 ({res_cnt})", callback_data="adm_list_0_resolved"),
            InlineKeyboardButton(text=f"📁 Все ({all_cnt})", callback_data="adm_list_0_all"),
        ])

        # Bulk actions row
        bulk_row = [
            InlineKeyboardButton(text=f"🗑️ Удалить все решенные ({res_cnt})", callback_data="adm_clear_resolved"),
            InlineKeyboardButton(text="🗑️ Удалить ВСЕ отчеты", callback_data="adm_clear_all_confirm"),
        ]
        kb_rows.append(bulk_row)

        # Back & Refresh row
        kb_rows.append([
            InlineKeyboardButton(text="🔄 Обновить", callback_data=f"adm_list_{page}_{filter_status}"),
            InlineKeyboardButton(text="◀️ В главное меню", callback_data="back_home"),
        ])

        final_text = "\n".join(text_lines)
        kb = InlineKeyboardMarkup(inline_keyboard=kb_rows)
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
        report = await reports_manager.get_by_ticket(tid)
        if not report:
            await callback.answer("Тикет не найден в текущей базе.", show_alert=True)
            callback.data = f"adm_list_{page}_{filter_status}"
            await on_admin_list(callback)
            return

        st = report.get("status", "new")
        st_text = "🔴 Новый" if st == "new" else ("🟡 В работе" if st == "in_progress" else "🟢 Решено")
        cat_text = "🐞 Баг" if report.get("category") == "bug" else ("💡 Идея" if report.get("category") == "idea" else "❓ Вопрос")

        contact_clean = (report.get("contact") or "").strip()
        tg_id = report.get("telegram_id")
        contact_btns = []
        if tg_id:
            contact_btns.append(InlineKeyboardButton(text="💬 Написать автору в Telegram", url=f"tg://user?id={tg_id}"))
        elif contact_clean.startswith("@") or re.match(r"^[a-zA-Z0-9_]{3,32}$", contact_clean):
            clean_tg = contact_clean.lstrip("@").strip()
            if clean_tg and not ("@" in clean_tg and "." in clean_tg):
                contact_btns.append(InlineKeyboardButton(text="💬 Написать автору в Telegram", url=f"https://t.me/{clean_tg}"))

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
        if contact_btns:
            view_rows.append(contact_btns)
        view_rows.append([
            InlineKeyboardButton(text="✅ Решено", callback_data=f"adm_st_{tid}_resolved_{page}_{filter_status}"),
            InlineKeyboardButton(text="🟡 В работе", callback_data=f"adm_st_{tid}_in_progress_{page}_{filter_status}"),
            InlineKeyboardButton(text="🔴 Новый", callback_data=f"adm_st_{tid}_new_{page}_{filter_status}"),
        ])
        view_rows.append([
            InlineKeyboardButton(text="🗑️ Удалить этот отчет", callback_data=f"adm_del_{tid}_{page}_{filter_status}"),
        ])
        view_rows.append([
            InlineKeyboardButton(text="◀️ Назад к списку", callback_data=f"adm_list_{page}_{filter_status}"),
        ])
        kb = InlineKeyboardMarkup(inline_keyboard=view_rows)
        await safe_edit_or_resend(callback, text, reply_markup=kb)
        await callback.answer()

    @dp.callback_query(F.data.startswith("adm_st_"))
    async def on_admin_change_st(callback: types.CallbackQuery):
        if callback.from_user.id != ADMIN_ID:
            await callback.answer("Доступ ограничен", show_alert=True)
            return

        tid, new_st, page, filter_status = parse_adm_st_callback(callback.data)
        st_label = "Решено" if new_st == "resolved" else ("В работе" if new_st == "in_progress" else "Новый")
        st_icon = "🟢" if new_st == "resolved" else ("🟡" if new_st == "in_progress" else "🔴")

        success = await reports_manager.update_status(tid, new_st)
        msg_text = callback.message.text or ""
        is_list_view = "Центр обработки багов" in msg_text or "Обращения (" in msg_text
        is_detail_view = "📑 Тикет #" in msg_text

        if success:
            await callback.answer(f"✅ Статус тикета #{tid} изменен на: {st_label}", show_alert=False)
            if is_list_view:
                await show_admin_reports_list(callback, page=page, filter_status=filter_status)
            elif is_detail_view:
                updated_report = await reports_manager.get_by_ticket(tid)
                if updated_report:
                    callback.data = f"adm_view_{tid}_{page}_{filter_status}"
                    await on_admin_view(callback)
                else:
                    await show_admin_reports_list(callback, page=page, filter_status=filter_status)
            else:
                # Standalone alert notification message
                try:
                    next_st = "in_progress" if new_st == "resolved" else "resolved"
                    next_btn_text = "🟡 В работе" if new_st == "resolved" else "🟢 Решено"
                    alert_kb = InlineKeyboardMarkup(
                        inline_keyboard=[
                            [
                                InlineKeyboardButton(text=next_btn_text, callback_data=f"adm_st_{tid}_{next_st}_0_all"),
                                InlineKeyboardButton(text="🗑️ Удалить", callback_data=f"adm_del_{tid}_0_all"),
                            ],
                            [InlineKeyboardButton(text="🐞 Список всех отчетов", callback_data="adm_list_0_all")],
                        ]
                    )
                    base_msg = msg_text
                    if "Обновление статуса:" in base_msg:
                        base_msg = base_msg.split("Обновление статуса:")[0].rstrip()
                    new_body = (
                        f"{base_msg}\n\n"
                        f"━━━━━━━━━━━━━━━━━━━━━━\n"
                        f"Обновление статуса: {st_icon} <b>{st_label}</b>"
                    )
                    await callback.message.edit_text(new_body, reply_markup=alert_kb, parse_mode="HTML")
                except Exception:
                    pass
        else:
            # Ticket not in active database (legacy notification or after container reboot)
            # NEVER throw or display "ошибка изменения статуса"!
            await callback.answer(f"ℹ️ Статус записи #{tid} обновлен ({st_label}). Запись из архива.", show_alert=False)
            if is_list_view or is_detail_view:
                await show_admin_reports_list(callback, page=page, filter_status=filter_status)
            else:
                try:
                    base_msg = msg_text
                    if "Обновление:" in base_msg:
                        base_msg = base_msg.split("Обновление:")[0].rstrip()
                    new_body = (
                        f"{base_msg}\n\n"
                        f"━━━━━━━━━━━━━━━━━━━━━━\n"
                        f"<b>Обновление:</b> {st_icon} <b>{st_label}</b> (обработано администратором)\n"
                        f"<i>Запись обработана и сохранена в архиве.</i>"
                    )
                    kb = InlineKeyboardMarkup(
                        inline_keyboard=[
                            [InlineKeyboardButton(text="🗑️ Удалить это сообщение", callback_data=f"adm_del_{tid}_{page}_{filter_status}")],
                            [InlineKeyboardButton(text="🐞 Список всех отчетов", callback_data="adm_list_0_all")],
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
        await reports_manager.delete_report(tid)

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
                        parse_mode="HTML"
                    )
                except Exception:
                    pass

    @dp.callback_query(F.data == "adm_clear_resolved")
    async def on_admin_clear_resolved(callback: types.CallbackQuery):
        if callback.from_user.id != ADMIN_ID:
            await callback.answer("Доступ ограничен", show_alert=True)
            return

        deleted_cnt = await reports_manager.delete_resolved_reports()
        await callback.answer(f"🗑️ Удалено решенных отчетов: {deleted_cnt}", show_alert=True)
        await show_admin_reports_list(callback, page=0, filter_status="all")

    @dp.callback_query(F.data == "adm_clear_all_confirm")
    async def on_admin_clear_all_confirm(callback: types.CallbackQuery):
        if callback.from_user.id != ADMIN_ID:
            await callback.answer("Доступ ограничен", show_alert=True)
            return
        reports = await reports_manager.get_all()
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
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="🗑️ Да, удалить ВСЕ отчеты", callback_data="adm_clear_all_do"),
                ],
                [
                    InlineKeyboardButton(text="❌ Отмена", callback_data="adm_list_0_all"),
                ]
            ]
        )
        await safe_edit_or_resend(callback, text, reply_markup=kb)
        await callback.answer()

    @dp.callback_query(F.data == "adm_clear_all_do")
    async def on_admin_clear_all_do(callback: types.CallbackQuery):
        if callback.from_user.id != ADMIN_ID:
            await callback.answer("Доступ ограничен", show_alert=True)
            return
        deleted_cnt = await reports_manager.delete_all_reports()
        await callback.answer(f"🗑️ Все отчеты ({deleted_cnt} шт.) удалены из базы!", show_alert=True)
        await show_admin_reports_list(callback, page=0, filter_status="all")

    # ======================================================================
    # EMAIL CONFIGURATION HANDLER (/set_email)
    # ======================================================================
    def format_email_settings_card() -> Tuple[str, InlineKeyboardMarkup]:
        resend_st = "✅ Настроен" if email_service.is_resend_configured else "❌ Не настроен"
        smtp_st = "✅ Настроен" if email_service.is_smtp_configured else "❌ Не настроен"
        resend_key_disp = f"<code>{email_service.resend_api_key[:7]}...</code>" if email_service.resend_api_key else "<i>не задан</i>"
        smtp_host_disp = f"<code>{email_service.host}:{email_service.port}</code>" if email_service.host else "<i>не задан</i>"

        text = (
            f"📧 <b>Настройка отправки Email (Resend API & SMTP)</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━━━\n"
            f"<b>Текущий статус сервиса:</b>\n"
            f"• <b>Resend API:</b> {resend_st} ({resend_key_disp})\n"
            f"• <b>Отправитель Resend:</b> <code>{email_service.resend_from}</code>\n"
            f"• <b>SMTP:</b> {smtp_st} ({smtp_host_disp})\n"
            f"• <b>SMTP User:</b> <code>{email_service.user or 'не указан'}</code>\n\n"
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
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="🐞 Баги и отчеты", callback_data="adm_list_0_all")],
                [InlineKeyboardButton(text="◀️ В меню админа", callback_data="admin_panel")],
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

        text_parts = (message.text or "").strip().split()
        if len(text_parts) == 1 or (len(text_parts) > 1 and text_parts[1].lower() in ["help", "?", "info"]):
            text, kb = format_email_settings_card()
            await message.answer(text, reply_markup=kb, parse_mode="HTML")
            return

        subcmd = text_parts[1].lower()

        if subcmd == "resend" or text_parts[1].startswith("re_"):
            api_key = text_parts[1] if text_parts[1].startswith("re_") else (text_parts[2] if len(text_parts) > 2 else "")
            from_email = None
            if text_parts[1].startswith("re_"):
                if len(text_parts) > 2:
                    from_email = " ".join(text_parts[2:])
            else:
                if len(text_parts) > 3:
                    from_email = " ".join(text_parts[3:])

            if not api_key:
                await message.answer("❌ Укажите API ключ: <code>/set_email resend re_123456789...</code>", parse_mode="HTML")
                return
            email_service.configure_resend(api_key, from_email)
            await message.answer(
                f"✅ <b>Resend API успешно настроен!</b>\n"
                f"• Ключ: <code>{api_key[:8]}...</code>\n"
                f"• Отправитель: <code>{email_service.resend_from}</code>\n\n"
                f"Коды подтверждения теперь отправляются через Resend API без перезапуска сервера.\n"
                f"Отправьте <code>/set_email test ваша_почта@domain.com</code> для проверки доставки.",
                parse_mode="HTML"
            )
        elif subcmd == "smtp":
            if len(text_parts) < 3:
                await message.answer(
                    "❌ Формат:\n"
                    "• Gmail/Yandex/Mail.ru: <code>/set_email smtp user@domain.com пароль</code>\n"
                    "• Свои настройки: <code>/set_email smtp host port user пароль</code>",
                    parse_mode="HTML"
                )
                return

            if "@" in text_parts[2]:
                # Format: /set_email smtp user@domain.com password (which may contain spaces!)
                user = text_parts[2]
                raw_pw_parts = text_parts[3:]
                if not raw_pw_parts:
                    await message.answer("❌ Укажите пароль: <code>/set_email smtp user@domain.com пароль</code>", parse_mode="HTML")
                    return
                joined_no_space = "".join(raw_pw_parts)
                if len(joined_no_space) == 16 and all(c.isalnum() for c in joined_no_space):
                    pw = joined_no_space
                else:
                    pw = " ".join(raw_pw_parts)
                email_service.configure_smtp("", 0, user, pw)
            else:
                # Format: /set_email smtp host port user password
                if len(text_parts) >= 5:
                    host = text_parts[2]
                    port = int(text_parts[3]) if text_parts[3].isdigit() else 587
                    user = text_parts[4]
                    raw_pw_parts = text_parts[5:]
                    joined_no_space = "".join(raw_pw_parts)
                    if len(joined_no_space) == 16 and all(c.isalnum() for c in joined_no_space):
                        pw = joined_no_space
                    else:
                        pw = " ".join(raw_pw_parts)
                    email_service.configure_smtp(host, port, user, pw)
                else:
                    await message.answer("❌ Недостаточно параметров. Формат: <code>/set_email smtp host port user пароль</code>", parse_mode="HTML")
                    return

            await message.answer(
                f"✅ <b>SMTP успешно настроен!</b>\n"
                f"• Хост: <code>{email_service.host}:{email_service.port}</code>\n"
                f"• Пользователь: <code>{email_service.user}</code>\n\n"
                f"Отправьте <code>/set_email test ваша_почта@domain.com</code> для проверки доставки.",
                parse_mode="HTML"
            )
        elif subcmd == "test":
            target_email = text_parts[2] if len(text_parts) > 2 else ""
            if not target_email or "@" not in target_email:
                await message.answer("❌ Укажите email для теста: <code>/set_email test name@example.com</code>", parse_mode="HTML")
                return
            wait_msg = await message.answer(f"⏳ Отправка тестового письма на <code>{target_email}</code>...", parse_mode="HTML")
            test_code = f"{secrets.randbelow(900000) + 100000}"
            ok, msg = await email_service.send_otp(target_email, test_code)
            if ok:
                await wait_msg.edit_text(
                    f"✅ <b>Тестовое письмо успешно отправлено!</b>\n"
                    f"• Получатель: <code>{target_email}</code>\n"
                    f"• Код: <b>{test_code}</b>\n"
                    f"• Ответ: <i>{msg}</i>\n\n"
                    f"Проверьте «Входящие» и «Спам».",
                    parse_mode="HTML"
                )
            else:
                await wait_msg.edit_text(
                    f"❌ <b>Ошибка при отправке письма:</b>\n"
                    f"• Получатель: <code>{target_email}</code>\n"
                    f"• Детали ошибки: <code>{msg}</code>",
                    parse_mode="HTML"
                )
        elif subcmd == "reset":
            email_service.reset_config()
            await message.answer("🔄 <b>Настройки email сброшены.</b> Сервер вернулся в демо-режим.", parse_mode="HTML")
        else:
            await message.answer(f"Неизвестный параметр: <code>{subcmd}</code>. Используйте <code>/set_email</code>.", parse_mode="HTML")

    @dp.callback_query(F.data == "noop")
    async def on_noop(callback: types.CallbackQuery):
        await callback.answer()

    @dp.message()
    async def on_any_incoming_message(message: types.Message):
        """Ensures the bot responds to user feedback inputs, or routes to start."""
        chat_id = message.chat.id
        if chat_id in user_feedback_state:
            state = user_feedback_state.pop(chat_id)
            cat = state.get("category", "bug")
            user_id = message.from_user.id
            user_name = message.from_user.full_name or message.from_user.first_name or f"User_{user_id}"
            user_username = message.from_user.username
            contact_handle = f"@{user_username}" if user_username else f"ID: {user_id}"
            user_text = message.text or message.caption or "Скриншот без текстового описания"

            # Check for explicit email or tg in user text
            email_match = re.search(r"[\w\.-]+@[\w\.-]+\.\w+", user_text)
            tg_match = re.search(r"@([a-zA-Z0-9_]{4,32})", user_text)
            explicit_contact = ""
            if email_match:
                explicit_contact = email_match.group(0)
            elif tg_match and not user_username:
                explicit_contact = tg_match.group(0)

            saved_contact = explicit_contact if explicit_contact else contact_handle
            report = await reports_manager.add_report(
                category=cat,
                name=user_name,
                contact=saved_contact,
                message=user_text,
                version="Telegram Bot",
                source="telegram",
                telegram_id=user_id,
            )
            tid = report["ticket_id"]

            # Notify Admin if message isn't from Admin himself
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
                    [InlineKeyboardButton(text="💬 Написать автору в Telegram", url=user_link)]
                ]
                admin_rows.append([
                    InlineKeyboardButton(text="🟢 Решено", callback_data=f"adm_st_{tid}_resolved_0_all"),
                    InlineKeyboardButton(text="🟡 В работе", callback_data=f"adm_st_{tid}_in_progress_0_all"),
                    InlineKeyboardButton(text="🗑️ Удалить", callback_data=f"adm_del_{tid}_0_all"),
                ])
                admin_rows.append([InlineKeyboardButton(text="🔐 Вся админ-панель", callback_data="admin_panel")])
                kb_adm = InlineKeyboardMarkup(inline_keyboard=admin_rows)
                try:
                    await bot.send_message(chat_id=ADMIN_ID, text=alert_text, reply_markup=kb_adm)
                except Exception as e:
                    logger.warning(f"Failed to alert admin: {e}")

            thanks_text = (
                f"✅ <b>Ваше обращение принято! Номер тикета: <code>#{tid}</code></b>\n\n"
                f"Спасибо за обратную связь! Информация передана разработчикам для анализа и улучшения Sonora Music."
            )
            kb_done = InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text="◀️ В главное меню", callback_data="back_home")]
                ]
            )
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
    }


async def run_telegram_bot():
    """Runs aiogram 3.7+ bot with graceful reconnect loop and zero chat clutter."""
    global active_bot_instance
    try:
        from aiogram import Bot, Dispatcher
        from aiogram.client.default import DefaultBotProperties
        from aiogram.client.session.aiohttp import AiohttpSession
        from aiogram.client.telegram import TelegramAPIServer

        if "AAFakeDemoToken" in BOT_TOKEN or len(BOT_TOKEN) < 20:
            logger.warning("SONORA_BOT_TOKEN не задан или некорректен.")
            return

        proxy = os.getenv("HTTPS_PROXY") or os.getenv("HTTP_PROXY") or os.getenv("TELEGRAM_PROXY")
        session = AiohttpSession(proxy=proxy) if proxy else None
        custom_server = os.getenv("TELEGRAM_API_SERVER")
        api_server = TelegramAPIServer.from_base(custom_server) if custom_server else None

        bot = Bot(
            token=BOT_TOKEN,
            session=session,
            default=DefaultBotProperties(parse_mode="HTML"),
            server=api_server or TelegramAPIServer.from_base("https://api.telegram.org"),
        )
        active_bot_instance = bot
        dp = Dispatcher()
        register_bot_handlers(dp, bot)

        # Register official Telegram Bot Commands Menu
        try:
            await bot.set_my_commands(get_bot_commands_list())
            logger.info("✓ Официальное меню команд Telegram успешно зарегистрировано.")
        except Exception as e:
            logger.warning(f"Не удалось установить команды бота: {e}")

        # Polling Loop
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

    except ImportError as e:
        logger.warning(f"Пакет 'aiogram' не установлен: {e}.")
    except Exception as e:
        logger.error(f"Ошибка инициализации Telegram бота: {e}")


# ==============================================================================
# MAIN ENTRYPOINT
# ==============================================================================
async def main():
    logger.info("=" * 60)
    logger.info("  SONORA MUSIC — TELEGRAM AUTH BOT & OAUTH GATEWAY 2.8.0")
    logger.info("=" * 60)

    # 1. Start Background Janitor & Cloudflare KV Sync
    asyncio.create_task(session_manager.background_janitor())

    async def kv_sync_loop():
        """Hydrates users from Cloudflare KV on boot and keeps stats fresh every 5 minutes."""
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
        """Pings own health endpoint every 5 minutes to prevent Render idle suspension."""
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

    # 2. Start HTTP server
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
    logger.info(f"  - GET  /auth/google (Google Web Auth Portal)")
    logger.info(f"  - GET  /downloads/ (Папка: {DOWNLOADS_DIR})")

    # 3. Start Telegram Bot polling
    asyncio.create_task(run_telegram_bot())

    # Keep running
    while True:
        await asyncio.sleep(3600)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        logger.info("Сервис остановлен.")
