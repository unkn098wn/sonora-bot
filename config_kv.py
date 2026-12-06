"""Configuration, paths, release assets/cache helpers, time/identity helpers, and Cloudflare KV client for SonoraAuthBot."""

import asyncio
import logging
import os
import re
import urllib.parse
import weakref
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

import aiohttp

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def _load_dotenv_if_present() -> None:
    env_path = os.path.join(BASE_DIR, ".env")
    if not os.path.isfile(env_path):
        return
    try:
        with open(env_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    except Exception:
        pass


_load_dotenv_if_present()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("SonoraAuthBot")

DATA_DIR = os.path.join(BASE_DIR, "data")
AVATARS_DIR = os.path.join(BASE_DIR, "avatars")
USERS_DB_PATH = os.path.join(DATA_DIR, "users.json")
REPORTS_DB_PATH = os.path.join(DATA_DIR, "reports.json")
EMAIL_CONFIG_PATH = os.path.join(DATA_DIR, "email_config.json")
LIBRARIES_DIR = os.path.join(DATA_DIR, "libraries")
REPORTS_ATTACHMENTS_DIR = os.path.join(DATA_DIR, "reports_attachments")

for _d in (DATA_DIR, AVATARS_DIR, LIBRARIES_DIR, REPORTS_ATTACHMENTS_DIR):
    os.makedirs(_d, exist_ok=True)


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

DEFAULT_SONORA_SITE_URL = "https://sonora-website.sonoramusic.workers.dev"


def resolve_site_url(raw_url: Optional[str] = None) -> str:
    raw = (
        raw_url
        if raw_url is not None
        else os.getenv("SONORA_SITE_URL", DEFAULT_SONORA_SITE_URL)
    ).strip().rstrip("/")
    if not raw:
        return DEFAULT_SONORA_SITE_URL
    if "://" in raw:
        normalized = raw
    elif re.match(r"^[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}(?::\d+)?(?:/.*)?$", raw):
        normalized = f"https://{raw}"
    else:
        return DEFAULT_SONORA_SITE_URL
    try:
        parsed = urllib.parse.urlparse(normalized)
        _ = parsed.port
    except ValueError:
        return DEFAULT_SONORA_SITE_URL
    host = (parsed.netloc or "").lower().split(":")[0]
    if parsed.scheme not in ("http", "https") or not host or host in ("sonoramusic.ru", "www.sonoramusic.ru"):
        return DEFAULT_SONORA_SITE_URL
    return normalized


SONORA_SITE_URL = resolve_site_url()


def get_site_url() -> str:
    if "SONORA_SITE_URL" in os.environ:
        return resolve_site_url(os.environ.get("SONORA_SITE_URL"))
    return resolve_site_url(SONORA_SITE_URL)


SONORA_CF_WORKER_URL = resolve_site_url(
    os.getenv("SONORA_CF_WORKER_URL", DEFAULT_SONORA_SITE_URL)
)
SONORA_SYNC_SECRET = os.getenv("SONORA_SYNC_SECRET", "").strip()

RELEASE_TAG = "v2.8.0"
GITHUB_RELEASE_BASE_URL = f"https://github.com/unkn098wn/sonora-website/releases/download/{RELEASE_TAG}"

# Standard Telegram Bot API limit is 50 MB; custom Local Bot API (TELEGRAM_API_SERVER) supports 2 GB.
STANDARD_TELEGRAM_MAX_FILE_BYTES = 50 * 1000 * 1000
CUSTOM_TELEGRAM_MAX_FILE_BYTES = 2 * 1024 * 1024 * 1024

RELEASE_ASSETS: Dict[str, dict] = {
    "Sonora-v2.8.0-Setup.exe": {
        "url": f"{GITHUB_RELEASE_BASE_URL}/Sonora-v2.8.0-Setup.exe",
        "aliases": ("Sonora-v2.8.0-Windows-x64-Setup.exe",),
        "size": 31982167,
    },
    "Sonora-v2.8.0-Windows-x64-Setup.exe": {
        "url": f"{GITHUB_RELEASE_BASE_URL}/Sonora-v2.8.0-Windows-x64-Setup.exe",
        "aliases": ("Sonora-v2.8.0-Setup.exe",),
        "size": 31982167,
    },
    "Sonora-v2.8.0-Windows-x64-Portable.zip": {
        "url": f"{GITHUB_RELEASE_BASE_URL}/Sonora-v2.8.0-Windows-x64-Portable.zip",
        "aliases": (),
        "size": 40705953,
    },
    "Sonora-v2.8.0-Android-armeabi-v7a.apk": {
        "url": f"{GITHUB_RELEASE_BASE_URL}/Sonora-v2.8.0-Android-armeabi-v7a.apk",
        "aliases": ("Sonora-v2.8.0-Android-ARMv7.apk",),
        "size": 48864317,
    },
    "Sonora-v2.8.0-Android-ARMv7.apk": {
        "url": f"{GITHUB_RELEASE_BASE_URL}/Sonora-v2.8.0-Android-ARMv7.apk",
        "aliases": ("Sonora-v2.8.0-Android-armeabi-v7a.apk",),
        "size": 48864317,
    },
    "Sonora-v2.8.0-Android-arm64-v8a.apk": {
        "url": f"{GITHUB_RELEASE_BASE_URL}/Sonora-v2.8.0-Android-arm64-v8a.apk",
        "aliases": ("Sonora-v2.8.0-Android-ARM64.apk",),
        "size": 51699293,
    },
    "Sonora-v2.8.0-Android-ARM64.apk": {
        "url": f"{GITHUB_RELEASE_BASE_URL}/Sonora-v2.8.0-Android-ARM64.apk",
        "aliases": ("Sonora-v2.8.0-Android-arm64-v8a.apk",),
        "size": 51699293,
    },
    "Sonora-v2.8.0-Android.apk": {
        "url": f"{GITHUB_RELEASE_BASE_URL}/Sonora-v2.8.0-Android.apk",
        "aliases": ("Sonora-v2.8.0-Android-Universal.apk", "Sonora-v2.8.0-Android-Universal-Release.apk"),
        "size": 145439085,
    },
    "Sonora-v2.8.0-Android-Universal.apk": {
        "url": f"{GITHUB_RELEASE_BASE_URL}/Sonora-v2.8.0-Android-Universal.apk",
        "aliases": ("Sonora-v2.8.0-Android.apk", "Sonora-v2.8.0-Android-Universal-Release.apk"),
        "size": 145439085,
    },
    "Sonora-v2.8.0-Android-Universal-Release.apk": {
        "url": f"{GITHUB_RELEASE_BASE_URL}/Sonora-v2.8.0-Android-Universal-Release.apk",
        "aliases": ("Sonora-v2.8.0-Android.apk", "Sonora-v2.8.0-Android-Universal.apk"),
        "size": 145439085,
    },
    "Sonora-v2.8.0-Android-x86_64.apk": {
        "url": f"{GITHUB_RELEASE_BASE_URL}/Sonora-v2.8.0-Android-x86_64.apk",
        "aliases": (),
        "size": 57341383,
    },
    "checksums.sha256": {
        "url": f"{GITHUB_RELEASE_BASE_URL}/checksums.sha256",
        "aliases": (),
        "size": 1113,
    },
}

_RELEASE_ASSETS_BY_LOWER: Dict[str, Tuple[str, dict]] = {
    name.lower(): (name, meta) for name, meta in RELEASE_ASSETS.items()
}
_DOWNLOAD_LOCKS_BY_LOOP: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, Dict[str, asyncio.Lock]]" = (
    weakref.WeakKeyDictionary()
)


def has_custom_telegram_api_server() -> bool:
    server = os.getenv("TELEGRAM_API_SERVER", "").strip().rstrip("/").lower()
    return bool(server and server != "https://api.telegram.org")


def get_telegram_upload_limit_bytes() -> int:
    return CUSTOM_TELEGRAM_MAX_FILE_BYTES if has_custom_telegram_api_server() else STANDARD_TELEGRAM_MAX_FILE_BYTES


def _is_safe_download_filename(filename: str) -> bool:
    if not filename:
        return False
    if "/" in filename or "\\" in filename or ".." in filename or "\x00" in filename:
        return False
    return os.path.basename(filename) == filename


def resolve_release_asset(filename: str) -> Optional[Tuple[str, dict]]:
    if not _is_safe_download_filename(filename):
        return None
    if filename in RELEASE_ASSETS:
        return filename, RELEASE_ASSETS[filename]
    return _RELEASE_ASSETS_BY_LOWER.get(filename.lower())


def get_release_asset_url(filename: str) -> Optional[str]:
    resolved = resolve_release_asset(filename)
    return resolved[1]["url"] if resolved else None


def get_release_asset_size(filename: str) -> Optional[int]:
    resolved = resolve_release_asset(filename)
    return resolved[1].get("size") if resolved else None


def find_download_file(
    filename: str,
    downloads_dir: Optional[str] = None,
    aliases: Optional[Tuple[str, ...]] = None,
) -> Optional[str]:
    """Finds a non-empty installer/release file safely in DOWNLOADS_DIR (and sibling dirs for default repo dir)."""
    if not _is_safe_download_filename(filename):
        return None

    names_to_try: List[str] = [filename]
    resolved = resolve_release_asset(filename)
    if resolved:
        canon_name, asset_meta = resolved
        if canon_name not in names_to_try:
            names_to_try.append(canon_name)
        for alias in asset_meta.get("aliases", ()):
            if alias and alias not in names_to_try:
                names_to_try.append(alias)
    for alias in (aliases or ()):
        if alias and alias not in names_to_try:
            names_to_try.append(alias)

    default_repo_dl = os.path.abspath(os.path.join(BASE_DIR, "downloads"))
    if downloads_dir is not None:
        base_dl = os.path.abspath(downloads_dir)
        candidate_dirs = [base_dl]
        if base_dl == os.path.abspath(DOWNLOADS_DIR) and base_dl == default_repo_dl:
            candidate_dirs.extend([
                os.path.abspath(os.path.join(BASE_DIR, "..", "Sonora-Website", "downloads")),
                os.path.abspath(os.path.join(BASE_DIR, "..", "Sonora", "build", "installers")),
            ])
    else:
        candidate_dirs = [
            os.path.abspath(DOWNLOADS_DIR),
            default_repo_dl,
            os.path.abspath(os.path.join(BASE_DIR, "..", "Sonora-Website", "downloads")),
            os.path.abspath(os.path.join(BASE_DIR, "..", "Sonora", "build", "installers")),
        ]

    seen_dirs = set()
    for d in candidate_dirs:
        if d in seen_dirs or not os.path.isdir(d):
            continue
        seen_dirs.add(d)
        for name in names_to_try:
            if not _is_safe_download_filename(name):
                continue
            p = os.path.abspath(os.path.join(d, name))
            if os.path.commonpath([d, p]) == d and os.path.isfile(p) and os.path.getsize(p) > 0:
                return p
    return None


def _get_download_lock(dest_path: str) -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    loop_locks = _DOWNLOAD_LOCKS_BY_LOOP.get(loop)
    if loop_locks is None:
        loop_locks = {}
        _DOWNLOAD_LOCKS_BY_LOOP[loop] = loop_locks
    norm_key = os.path.normcase(os.path.abspath(dest_path))
    lock = loop_locks.get(norm_key)
    if lock is None:
        lock = asyncio.Lock()
        loop_locks[norm_key] = lock
    return lock


async def ensure_download_file(
    filename: str,
    downloads_dir: Optional[str] = None,
    timeout_sec: float = 180.0,
) -> Optional[str]:
    """Returns local path to a release asset, downloading and caching it from GitHub Releases v2.8.0 if missing."""
    existing = find_download_file(filename, downloads_dir=downloads_dir)
    if existing:
        return existing

    resolved = resolve_release_asset(filename)
    if not resolved:
        return None
    canonical_name, asset_meta = resolved

    target_dir = os.path.abspath(downloads_dir or DOWNLOADS_DIR)
    dest_path = os.path.abspath(os.path.join(target_dir, canonical_name))
    if os.path.commonpath([target_dir, dest_path]) != target_dir:
        return None

    lock = _get_download_lock(dest_path)
    async with lock:
        existing = find_download_file(filename, downloads_dir=downloads_dir)
        if existing:
            return existing

        os.makedirs(target_dir, exist_ok=True)
        tmp_path = f"{dest_path}.{os.getpid()}.part"
        url = asset_meta["url"]
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout_sec)) as session:
                async with session.get(
                    url,
                    headers={"User-Agent": "SonoraAuthBot/2.8.0"},
                    allow_redirects=True,
                ) as resp:
                    if resp.status != 200:
                        logger.warning(f"GitHub release download failed for {canonical_name}: HTTP {resp.status}")
                        return None

                    headers = getattr(resp, "headers", None) or {}
                    expected_len_raw = headers.get("Content-Length") or headers.get("content-length")
                    expected_len = int(expected_len_raw) if (expected_len_raw and str(expected_len_raw).isdigit()) else 0

                    written = 0
                    with open(tmp_path, "wb") as f:
                        content_obj = getattr(resp, "content", None)
                        if content_obj is not None and hasattr(content_obj, "iter_chunked"):
                            async for chunk in content_obj.iter_chunked(262144):
                                if chunk:
                                    f.write(chunk)
                                    written += len(chunk)
                        else:
                            data = await resp.read()
                            if data:
                                f.write(data)
                                written += len(data)

                    if written <= 0:
                        logger.warning(f"Downloaded empty asset {canonical_name} from {url}")
                        return None
                    if expected_len > 0 and written != expected_len:
                        logger.warning(
                            f"Truncated download for {canonical_name}: got {written} bytes, expected {expected_len}"
                        )
                        return None

            os.replace(tmp_path, dest_path)
            logger.info(f"Cached release asset {canonical_name} ({written} bytes) -> {dest_path}")
            return dest_path
        except Exception as e:
            logger.warning(f"Failed on-demand download for {canonical_name} from {url}: {e}")
            return None
        finally:
            if os.path.isfile(tmp_path):
                try:
                    os.remove(tmp_path)
                except Exception:
                    pass

BOT_TOKEN = os.getenv("SONORA_BOT_TOKEN", "").strip()
BOT_USERNAME = os.getenv("SONORA_BOT_USERNAME", "sonoramus1c_bot").strip().lstrip("@")
ADMIN_ID = int(os.getenv("ADMIN_ID", "960674720"))
HTTP_PORT = int(os.getenv("PORT", os.getenv("SONORA_AUTH_PORT", "8088")))

OTP_TTL_SECONDS = 600
MAX_ATTEMPTS_PER_SESSION = 5
LOCKOUT_SECONDS = 300
MAX_STORED_SESSIONS = 10000
ONLINE_WINDOW_SECONDS = 15 * 60


def require_bot_token(token: Optional[str] = None) -> str:
    """Validates SONORA_BOT_TOKEN when starting bot runtime/polling (never on import)."""
    resolved = (token if token is not None else (os.getenv("SONORA_BOT_TOKEN", "").strip() or BOT_TOKEN)).strip()
    if (
        not resolved
        or "AAFakeDemoToken" in resolved
        or "your_bot_token" in resolved
        or len(resolved) < 20
        or ":" not in resolved
    ):
        raise RuntimeError(
            "SONORA_BOT_TOKEN environment variable is required to start the Telegram bot."
        )
    return resolved


def get_public_base_url() -> str:
    env_pub = os.getenv("RENDER_EXTERNAL_URL") or os.getenv("PUBLIC_URL") or "https://sonora-bot.onrender.com"
    if not env_pub.startswith("http"):
        env_pub = f"https://{env_pub}"
    return env_pub.rstrip("/")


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


def _format_msk_time(iso_str: Optional[str] = None) -> str:
    msk_tz = timezone(timedelta(hours=3))
    ts = _parse_iso_ts(iso_str)
    dt = datetime.fromtimestamp(ts, tz=msk_tz) if ts > 0 else datetime.now(msk_tz)
    return dt.strftime("%H:%M:%S (%d.%m.%Y)")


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
    urls: List[str] = []
    for candidate in (SONORA_CF_WORKER_URL, SONORA_SITE_URL):
        c = resolve_site_url(candidate)
        if c and c not in urls:
            urls.append(c)
    if not urls:
        urls.append(DEFAULT_SONORA_SITE_URL)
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
