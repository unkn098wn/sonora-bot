"""Persistent user directory, account linking, KV sync, and live stats."""

import asyncio
import hashlib
import json
import os
import time
from typing import Dict, List, Optional, Tuple

from config_kv import (
    ONLINE_WINDOW_SECONDS,
    USERS_DB_PATH,
    CloudflareKVClient,
    _parse_iso_ts,
    _pick_earliest_iso,
    _pick_latest_iso,
    _utcnow_iso,
    cf_kv_client,
    is_guest_identifier,
    logger,
)

PROVIDER_PREFIXES = ("tg_", "email_", "google_", "apple_")


def _strip_provider_prefix(raw_id: str) -> str:
    clean = raw_id.strip()
    for prefix in PROVIDER_PREFIXES:
        if clean.startswith(prefix):
            return clean[len(prefix):]
    return clean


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
            elif key.startswith(PROVIDER_PREFIXES):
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

            # Only match by username if existing record has NO conflicting different telegram_id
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

            # Clear stale username on any other Telegram ID that previously held it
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

    async def _upsert_email_like_user(
        self,
        email: str,
        provider: str,
        display_name: str = "",
        password_hash: Optional[str] = None,
        salt: Optional[str] = None,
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
                if password_hash:
                    u["password_hash"] = password_hash
                if salt:
                    u["salt"] = salt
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
                u["providers"] = self._unique_list(list(u.get("providers") or []) + [provider])
                if not u.get("user_id"):
                    u["user_id"] = existing_key if existing_key.startswith(("tg_", "email_", "google_")) else f"tg_{existing_key}"
                u = self._normalize_record(u, existing_key)
                self._users[existing_key] = u
                self._save_sync()
                self._schedule_kv_push(u)
                return u

            short_id = hashlib.sha256(clean.encode()).hexdigest()[:8]
            key = f"{provider}_{short_id}"
            fallback_name = clean.split("@")[0] if provider == "google" else f"user_{short_id}"
            resolved_name = display_name.strip() or fallback_name or f"user_{short_id}"
            raw_record = {
                "user_id": key,
                "email": clean,
                "linked_email": clean,
                "username": f"@user_{short_id}",
                "display_name": resolved_name,
                "provider": provider,
                "providers": [provider],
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
            }
            if password_hash is not None:
                raw_record["password_hash"] = password_hash
            if salt is not None:
                raw_record["salt"] = salt
            if avatar_url is not None:
                raw_record["avatar_url"] = avatar_url

            user_record = self._normalize_record(raw_record, key)
            self._users[key] = user_record
            self._save_sync()
            self._schedule_kv_push(user_record)
            label = "Google" if provider == "google" else "email"
            logger.info(f"Registered new {label} user: {resolved_name} ({clean})")
            return user_record

    async def upsert_email_user(
        self,
        email: str,
        display_name: str = "",
        password_hash: Optional[str] = None,
        salt: Optional[str] = None,
        device: Optional[str] = None,
        app_version: Optional[str] = None,
    ) -> dict:
        return await self._upsert_email_like_user(
            email=email,
            provider="email",
            display_name=display_name,
            password_hash=password_hash,
            salt=salt,
            device=device,
            app_version=app_version,
        )

    async def upsert_google_user(
        self,
        email: str,
        display_name: str = "",
        avatar_url: Optional[str] = None,
        device: Optional[str] = None,
        app_version: Optional[str] = None,
    ) -> dict:
        return await self._upsert_email_like_user(
            email=email,
            provider="google",
            display_name=display_name,
            avatar_url=avatar_url,
            device=device,
            app_version=app_version,
        )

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
            clean_id = _strip_provider_prefix(user_id)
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
            clean_id = _strip_provider_prefix(user_id)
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
                for lu in self._users.values():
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
        total = bot_users = app_users = both_users = 0
        email_cnt = google_cnt = tg_cnt = apple_cnt = cs_cnt = 0
        online_now = active_24h = active_7d = active_30d = 0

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

        return self.compute_local_stats()

    def get_cached_total_users(self) -> int:
        if self._cached_kv_stats and self._cached_kv_stats.get("success"):
            return max(int(self._cached_kv_stats.get("total_users", 0)), len(self._users))
        return len(self._users)


user_manager = UserManager(USERS_DB_PATH, kv_client=cf_kv_client)
