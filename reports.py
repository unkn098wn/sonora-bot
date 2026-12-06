"""Feedback/bug reports database and admin callback data parsers."""

import asyncio
import json
import os
import random
import re
from datetime import datetime, timezone
from typing import List, Optional

from config_kv import REPORTS_DB_PATH, logger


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
        attachment_path: Optional[str] = None,
    ) -> dict:
        async with self._lock:
            ticket_id = f"SON-{random.randint(1000, 9999)}"
            report = {
                "ticket_id": ticket_id,
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "category": category,
                "name": name,
                "contact": contact,
                "telegram_id": telegram_id,
                "message": message,
                "version": version,
                "status": "new",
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
        async with self._lock:
            before = len(self._reports)
            self._reports = [r for r in self._reports if r.get("status") != "resolved"]
            deleted = before - len(self._reports)
            if deleted > 0:
                self._save_sync()
            return deleted

    async def delete_all_reports(self) -> int:
        async with self._lock:
            count = len(self._reports)
            self._reports = []
            self._save_sync()
            return count


reports_manager = ReportsManager(REPORTS_DB_PATH)


def build_author_tg_url(contact: Optional[str] = None, telegram_id: Optional[int] = None) -> Optional[str]:
    if telegram_id:
        return f"tg://user?id={telegram_id}"
    contact_clean = (contact or "").strip()
    if contact_clean.startswith("@") or re.match(r"^[a-zA-Z0-9_]{3,32}$", contact_clean):
        tg_handle = contact_clean.lstrip("@").strip()
        if tg_handle and not ("@" in tg_handle and "." in tg_handle):
            return f"https://t.me/{tg_handle}"
    return None


def parse_adm_st_callback(data: str):
    raw = data[len("adm_st_"):]
    earliest_idx = None
    best_candidate = None
    for st_candidate in ["in_progress", "resolved", "new", "rejected"]:
        token = f"_{st_candidate}"
        idx = raw.find(token)
        if idx != -1 and (earliest_idx is None or idx < earliest_idx):
            earliest_idx = idx
            best_candidate = st_candidate
    if best_candidate is not None:
        tid = raw[:earliest_idx]
        after = raw[earliest_idx + len(f"_{best_candidate}"):]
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


def _parse_tid_page_filter(raw: str):
    parts = raw.split("_")
    tid = parts[0]
    page = 0
    filter_st = "all"
    if len(parts) > 1 and parts[1].isdigit():
        page = int(parts[1])
        if len(parts) > 2:
            filter_st = "_".join(parts[2:])
    return tid, page, filter_st


def parse_adm_del_callback(data: str):
    return _parse_tid_page_filter(data[len("adm_del_"):])


def parse_adm_view_callback(data: str):
    return _parse_tid_page_filter(data[len("adm_view_"):])


def parse_adm_list_callback(data: str):
    raw = data[len("adm_list_"):]
    parts = raw.split("_")
    page = int(parts[0]) if parts and parts[0].isdigit() else 0
    filter_st = "_".join(parts[1:]) if len(parts) > 1 else "all"
    return page, filter_st
