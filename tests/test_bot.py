import asyncio
import json
import os
import tempfile
import unittest
from unittest.mock import patch, MagicMock, AsyncMock
import urllib.error

# Add parent directory to path
import sys
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from bot import (
    EmailService,
    ReportsManager,
    UserManager,
    ADMIN_ID,
    parse_adm_st_callback,
    parse_adm_del_callback,
    parse_adm_view_callback,
    parse_adm_list_callback,
    get_guest_keyboard,
    get_user_keyboard,
    get_profile_keyboard,
)


class TestEmailService(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.config_path = os.path.join(self.tmp_dir.name, "email_config.json")
        self.email_svc = EmailService(config_file=self.config_path)

    def tearDown(self):
        self.tmp_dir.cleanup()

    def test_demo_mode_when_unconfigured(self):
        self.email_svc.reset_config()
        self.assertFalse(self.email_svc.is_configured)
        ok, msg = self.email_svc._send_sync("test@example.com", "123456")
        self.assertTrue(ok)
        self.assertIn("123456", msg)
        self.assertIn("демо-режим", msg)

    def test_resend_api_success(self):
        self.email_svc.configure_resend("re_test_key_12345", "noreply@sonora.app")
        self.assertTrue(self.email_svc.is_resend_configured)
        self.assertTrue(self.email_svc.is_configured)

        mock_resp = MagicMock()
        mock_resp.__enter__.return_value = mock_resp
        mock_resp.read.return_value = json.dumps({"id": "msg_abc123"}).encode("utf-8")

        with patch("urllib.request.urlopen", return_value=mock_resp) as mock_urlopen:
            ok, msg = self.email_svc._send_sync("recipient@domain.com", "654321")
            self.assertTrue(ok)
            self.assertIn("Resend API", msg)
            mock_urlopen.assert_called_once()
            req = mock_urlopen.call_args[0][0]
            self.assertEqual(req.get_header("Authorization"), "Bearer re_test_key_12345")
            data = json.loads(req.data.decode("utf-8"))
            self.assertEqual(data["to"], ["recipient@domain.com"])
            self.assertIn("654321", data["subject"])

    def test_resend_api_error_handling(self):
        self.email_svc.configure_resend("re_invalid_key", "onboarding@resend.dev")
        # Ensure SMTP is unconfigured so it doesn't attempt network fallback
        self.email_svc.host = ""
        self.email_svc.user = ""
        self.email_svc.password = ""

        http_err = urllib.error.HTTPError(
            url="https://api.resend.com/emails",
            code=401,
            msg="Unauthorized",
            hdrs={},
            fp=MagicMock(read=lambda: json.dumps({"message": "Invalid API key"}).encode("utf-8"))
        )

        with patch("urllib.request.urlopen", side_effect=http_err):
            ok, msg = self.email_svc._send_sync("user@domain.com", "999888")
            self.assertFalse(ok)
            self.assertIn("401", msg)
            self.assertIn("Invalid API key", msg)

    def test_resend_fallback_to_smtp_on_failure(self):
        self.email_svc.configure_resend("re_invalid_key", "onboarding@resend.dev")
        self.email_svc.configure_smtp("smtp.gmail.com", 587, "user@gmail.com", "secret")

        http_err = urllib.error.HTTPError(
            url="https://api.resend.com/emails",
            code=401,
            msg="Unauthorized",
            hdrs={},
            fp=MagicMock(read=lambda: json.dumps({"message": "Invalid API key"}).encode("utf-8"))
        )

        with patch("urllib.request.urlopen", side_effect=http_err), \
             patch.object(self.email_svc, "_send_smtp_sync", return_value=(True, "Sent via SMTP fallback")) as mock_smtp:
            ok, msg = self.email_svc._send_sync("user@domain.com", "999888")
            self.assertTrue(ok)
            self.assertIn("Sent via SMTP fallback", msg)
            mock_smtp.assert_called_once_with("user@domain.com", "999888")

    def test_smtp_auto_detect(self):
        svc = EmailService(config_file=os.path.join(self.tmp_dir.name, "smtp_test.json"))
        svc.user = "tester@gmail.com"
        svc.password = "secret"
        svc.host = ""
        svc.port = 0
        svc._auto_detect()
        self.assertEqual(svc.host, "smtp.gmail.com")
        self.assertEqual(svc.port, 587)

        svc.user = "admin@yandex.ru"
        svc.host = ""
        svc.port = 0
        svc._auto_detect()
        self.assertEqual(svc.host, "smtp.yandex.ru")
        self.assertEqual(svc.port, 465)

    def test_config_persistence(self):
        self.email_svc.configure_resend("re_saved_key_xyz", "support@sonora.app")
        # Load second instance pointing to same file
        loaded = EmailService(config_file=self.config_path)
        self.assertEqual(loaded.resend_api_key, "re_saved_key_xyz")
        self.assertEqual(loaded.resend_from, "support@sonora.app")
        self.assertTrue(loaded.is_resend_configured)

    def test_save_config_updates_environ(self):
        self.email_svc.configure_resend("re_env_key_123", "bot@sonora.app")
        self.assertEqual(os.environ.get("RESEND_API_KEY"), "re_env_key_123")
        self.assertEqual(os.environ.get("RESEND_FROM"), "bot@sonora.app")

        self.email_svc.configure_smtp("smtp.gmail.com", 587, "user@gmail.com", "mypassword")
        self.assertEqual(os.environ.get("SMTP_HOST"), "smtp.gmail.com")
        self.assertEqual(os.environ.get("SMTP_PORT"), "587")
        self.assertEqual(os.environ.get("SMTP_USER"), "user@gmail.com")
        self.assertEqual(os.environ.get("SMTP_PASSWORD"), "mypassword")

    def test_google_app_password_with_spaces_logic(self):
        raw_pw_parts = ["abcd", "efgh", "ijkl", "mnop"]
        joined_no_space = "".join(raw_pw_parts)
        self.assertEqual(len(joined_no_space), 16)
        self.assertEqual(joined_no_space, "abcdefghijklmnop")
        self.email_svc.configure_smtp("", 0, "user@gmail.com", joined_no_space)
        self.assertEqual(self.email_svc.host, "smtp.gmail.com")
        self.assertEqual(self.email_svc.port, 587)
        self.assertEqual(self.email_svc.password, "abcdefghijklmnop")


class TestReportsManager(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp_dir.name, "reports.json")
        self.rm = ReportsManager(self.db_path)

    async def asyncTearDown(self):
        self.tmp_dir.cleanup()

    async def test_add_and_get_reports(self):
        r1 = await self.rm.add_report(
            category="bug",
            name="John Doe",
            contact="@johndoe",
            message="Player crashes on track switch",
            version="v2.7.0"
        )
        self.assertTrue(r1["ticket_id"].startswith("SON-"))
        self.assertEqual(r1["status"], "new")

        all_reports = await self.rm.get_all()
        self.assertEqual(len(all_reports), 1)

        # Persistence check
        with open(self.db_path, "r", encoding="utf-8") as f:
            disk_data = json.load(f)
        self.assertEqual(len(disk_data), 1)
        self.assertEqual(disk_data[0]["ticket_id"], r1["ticket_id"])

    async def test_update_status_and_case_insensitivity(self):
        r = await self.rm.add_report("bug", "Alice", "@alice", "Volume slider issue")
        tid = r["ticket_id"]

        # Update with lowercase and '#' prefix
        updated = await self.rm.update_status(f"#{tid.lower()}", "in_progress")
        self.assertTrue(updated)

        fetched = await self.rm.get_by_ticket(tid)
        self.assertEqual(fetched["status"], "in_progress")

        # Mark resolved
        await self.rm.update_status(tid, "resolved")
        resolved_list = await self.rm.get_all(status="resolved")
        self.assertEqual(len(resolved_list), 1)

    async def test_delete_report_and_persistence(self):
        r = await self.rm.add_report("bug", "Bob", "@bob", "UI glitch")
        tid = r["ticket_id"]

        deleted = await self.rm.delete_report(tid)
        self.assertTrue(deleted)

        self.assertIsNone(await self.rm.get_by_ticket(tid))
        with open(self.db_path, "r", encoding="utf-8") as f:
            disk_data = json.load(f)
        self.assertEqual(len(disk_data), 0)

    async def test_bulk_delete_resolved_and_all(self):
        r1 = await self.rm.add_report("bug", "User1", "@u1", "Issue 1")
        r2 = await self.rm.add_report("idea", "User2", "@u2", "Idea 1")
        r3 = await self.rm.add_report("question", "User3", "@u3", "Q 1")

        await self.rm.update_status(r1["ticket_id"], "resolved")
        await self.rm.update_status(r2["ticket_id"], "resolved")

        # Delete resolved (should delete r1 and r2)
        cnt = await self.rm.delete_resolved_reports()
        self.assertEqual(cnt, 2)
        remaining = await self.rm.get_all()
        self.assertEqual(len(remaining), 1)
        self.assertEqual(remaining[0]["ticket_id"], r3["ticket_id"])

        # Delete all
        all_cnt = await self.rm.delete_all_reports()
        self.assertEqual(all_cnt, 1)
        self.assertEqual(len(await self.rm.get_all()), 0)


class TestCallbackParsers(unittest.TestCase):
    def test_parse_adm_st_callback_variations(self):
        # Long format with in_progress (containing underscore)
        tid, st, page, flt = parse_adm_st_callback("adm_st_SON-1234_in_progress_0_all")
        self.assertEqual(tid, "SON-1234")
        self.assertEqual(st, "in_progress")
        self.assertEqual(page, 0)
        self.assertEqual(flt, "all")

        # Long format with resolved and specific page/filter
        tid, st, page, flt = parse_adm_st_callback("adm_st_SON-5678_resolved_2_in_progress")
        self.assertEqual(tid, "SON-5678")
        self.assertEqual(st, "resolved")
        self.assertEqual(page, 2)
        self.assertEqual(flt, "in_progress")

        # Short format (legacy notification alerts)
        tid, st, page, flt = parse_adm_st_callback("adm_st_SON-9999_resolved")
        self.assertEqual(tid, "SON-9999")
        self.assertEqual(st, "resolved")
        self.assertEqual(page, 0)
        self.assertEqual(flt, "all")

        tid, st, page, flt = parse_adm_st_callback("adm_st_SON-8888_in_progress")
        self.assertEqual(tid, "SON-8888")
        self.assertEqual(st, "in_progress")
        self.assertEqual(page, 0)
        self.assertEqual(flt, "all")

    def test_parse_adm_del_callback_variations(self):
        tid, page, flt = parse_adm_del_callback("adm_del_SON-1234_0_all")
        self.assertEqual(tid, "SON-1234")
        self.assertEqual(page, 0)
        self.assertEqual(flt, "all")

        tid, page, flt = parse_adm_del_callback("adm_del_SON-4321")
        self.assertEqual(tid, "SON-4321")
        self.assertEqual(page, 0)
        self.assertEqual(flt, "all")

    def test_parse_adm_list_callback(self):
        page, flt = parse_adm_list_callback("adm_list_0_all")
        self.assertEqual(page, 0)
        self.assertEqual(flt, "all")

        page, flt = parse_adm_list_callback("adm_list_3_in_progress")
        self.assertEqual(page, 3)
        self.assertEqual(flt, "in_progress")


class TestReportsManagerEdgeCases(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp_dir.name, "reports_edge.json")
        self.rm = ReportsManager(self.db_path)

    async def asyncTearDown(self):
        self.tmp_dir.cleanup()

    async def test_missing_ticket_graceful_handling(self):
        # Ticket that doesn't exist (simulates Render reboot or deleted message)
        res_get = await self.rm.get_by_ticket("NON_EXISTENT_999")
        self.assertIsNone(res_get)

        res_update = await self.rm.update_status("NON_EXISTENT_999", "resolved")
        self.assertFalse(res_update)

        res_del = await self.rm.delete_report("NON_EXISTENT_999")
        self.assertFalse(res_del)

    async def test_pagination_and_bulk_operations(self):
        for i in range(10):
            await self.rm.add_report("bug", f"User {i}", f"@u{i}", f"Message {i}")

        all_r = await self.rm.get_all()
        self.assertEqual(len(all_r), 10)

        # Mark 4 as resolved
        for r in all_r[:4]:
            await self.rm.update_status(r["ticket_id"], "resolved")

        resolved_cnt = len(await self.rm.get_all(status="resolved"))
        self.assertEqual(resolved_cnt, 4)

        del_res = await self.rm.delete_resolved_reports()
        self.assertEqual(del_res, 4)

        remaining = await self.rm.get_all()
        self.assertEqual(len(remaining), 6)

        del_all = await self.rm.delete_all_reports()
        self.assertEqual(del_all, 6)
        self.assertEqual(len(await self.rm.get_all()), 0)


class TestKeyboardsAndAdminMenu(unittest.TestCase):
    def test_guest_keyboard_visibility(self):
        admin_kb = get_guest_keyboard(user_id=ADMIN_ID)
        admin_texts = [btn.text for row in admin_kb.inline_keyboard for btn in row]
        self.assertIn("🐞 Баги и отчеты", admin_texts)
        self.assertIn("🔐 Панель администратора", admin_texts)

        guest_kb = get_guest_keyboard(user_id=12345678)
        guest_texts = [btn.text for row in guest_kb.inline_keyboard for btn in row]
        self.assertNotIn("🐞 Баги и отчеты", guest_texts)
        self.assertNotIn("🔐 Панель администратора", guest_texts)

    def test_user_keyboard_prominence(self):
        admin_kb = get_user_keyboard(user_id=ADMIN_ID)
        first_row = admin_kb.inline_keyboard[0]
        self.assertEqual(len(first_row), 1)
        self.assertEqual(first_row[0].text, "🐞 Баги и отчеты")
        self.assertEqual(first_row[0].callback_data, "adm_list_0_all")

        user_kb = get_user_keyboard(user_id=12345678)
        user_texts = [btn.text for row in user_kb.inline_keyboard for btn in row]
        self.assertNotIn("🐞 Баги и отчеты", user_texts)
        self.assertNotIn("🔐 Панель администратора", user_texts)

    def test_profile_keyboard_admin_visibility(self):
        admin_kb = get_profile_keyboard(user_id=ADMIN_ID)
        admin_texts = [btn.text for row in admin_kb.inline_keyboard for btn in row]
        self.assertIn("🐞 Баги и отчеты", admin_texts)
        self.assertIn("🔐 Панель администратора", admin_texts)

        user_kb = get_profile_keyboard(user_id=12345678)
        user_texts = [btn.text for row in user_kb.inline_keyboard for btn in row]
        self.assertNotIn("🐞 Баги и отчеты", user_texts)
        self.assertNotIn("🔐 Панель администратора", user_texts)


class TestUserManagerLinking(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.users_path = os.path.join(self.tmp_dir.name, "users.json")
        self.um = UserManager(self.users_path)

    async def asyncTearDown(self):
        self.tmp_dir.cleanup()

    async def test_link_email_to_existing_telegram_user(self):
        user = await self.um.upsert_user(960674720, username="wezreg", first_name="Admin")
        self.assertEqual(len(self.um._users), 1)

        # Link email using "tg_wezreg"
        linked1 = await self.um.link_email_to_user("tg_wezreg", "admin@sonora.app")
        self.assertEqual(linked1.get("email"), "admin@sonora.app")
        self.assertEqual(len(self.um._users), 1, "Should not create duplicate user")

        # Link email using "960674720"
        linked2 = await self.um.link_email_to_user("960674720", "admin_new@sonora.app")
        self.assertEqual(linked2.get("email"), "admin_new@sonora.app")
        self.assertEqual(len(self.um._users), 1, "Should update same record")


class TestLoginAlertAndEmailNotification(unittest.IsolatedAsyncioTestCase):
    async def test_login_alert_device_and_msk_time_formatting(self):
        import bot
        mock_bot = MagicMock()
        mock_bot.send_message = AsyncMock()

        original_bot = bot.active_bot_instance
        try:
            bot.active_bot_instance = mock_bot

            # Test Android device
            await bot.send_telegram_login_alert(
                960674720, "wezreg", device="Android (Смартфон)"
            )
            mock_bot.send_message.assert_called_once()
            call_args = mock_bot.send_message.call_args[0]
            text = call_args[1]
            self.assertIn("Sonora Music (Android)", text)
            self.assertIn("📱 Устройство: Android (Смартфон)", text)
            self.assertIn("(МСК)", text)

            # Test Windows device
            mock_bot.reset_mock()
            await bot.send_telegram_login_alert(
                960674720, "wezreg", device="Windows Desktop (x64)"
            )
            mock_bot.send_message.assert_called_once()
            win_text = mock_bot.send_message.call_args[0][1]
            self.assertIn("Sonora Music Desktop", win_text)
            self.assertIn("💻 Устройство: Windows Desktop (x64)", win_text)
            self.assertIn("(МСК)", win_text)
        finally:
            bot.active_bot_instance = original_bot


class TestDownloadsAndFeaturesCard(unittest.TestCase):
    def test_downloads_menu_content(self):
        import bot
        text = bot.format_downloads_menu()
        self.assertIn("v2.8.0", text)
        self.assertIn("Студия кастомизации", text)
        self.assertIn("Aura Glow", text)
        self.assertIn("Android", text)
        self.assertIn("Windows", text)
        self.assertIn("Setup.exe", text)
        self.assertIn("APK", text)

    def test_features_card_content(self):
        import bot
        text = bot.format_features_card()
        self.assertIn("v2.8.0", text)
        self.assertIn("Студия кастомизации", text)
        self.assertIn("новые темы", text.lower())
        self.assertIn("живые фоны", text.lower())
        self.assertIn("Aura Glow", text)
        self.assertIn("18 музыкальных платформ", text)

    def test_download_keyboard_links(self):
        import bot
        kb = bot.get_download_keyboard()
        buttons = [btn for row in kb.inline_keyboard for btn in row]
        urls = [b.url for b in buttons if b.url]
        callbacks = [b.callback_data for b in buttons if b.callback_data]

        # Verify Android APK link
        android_urls = [u for u in urls if "Sonora-v2.8.0-Android.apk" in u]
        self.assertTrue(len(android_urls) >= 1)

        # Verify Windows Setup.exe link
        windows_urls = [u for u in urls if "Sonora-v2.8.0-Setup.exe" in u]
        self.assertTrue(len(windows_urls) >= 1)

        # Verify direct document sending button
        self.assertIn("send_setup_doc", callbacks)
        self.assertIn("send_apk_doc", callbacks)


class TestNamelessUsersAndKVStats(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.users_path = os.path.join(self.tmp_dir.name, "users.json")

    async def asyncTearDown(self):
        self.tmp_dir.cleanup()

    async def test_nameless_users_same_first_name_do_not_overwrite(self):
        um = UserManager(self.users_path)
        u1 = await um.upsert_user(111111, username="", first_name="Максим", source="bot")
        u2 = await um.upsert_user(222222, username="", first_name="Максим", source="bot")

        self.assertEqual(len(um._users), 2)
        self.assertEqual(u1["username"], "")
        self.assertEqual(u2["username"], "")
        self.assertEqual((await um.get_by_handle("111111"))["telegram_id"], 111111)
        self.assertEqual((await um.get_by_handle("id222222"))["telegram_id"], 222222)

        # Reload from disk to ensure persistence
        um2 = UserManager(self.users_path)
        self.assertEqual(len(um2._users), 2)

    async def test_username_reassignment_preserves_old_user(self):
        um = UserManager(self.users_path)
        await um.upsert_user(111, username="coolname", first_name="First")
        await um.upsert_user(222, username="coolname", first_name="Second")

        self.assertEqual(len(um._users), 2)
        self.assertEqual((await um.get_by_handle("coolname"))["telegram_id"], 222)
        old_user = await um.get_by_telegram_id(111)
        self.assertIsNotNone(old_user)
        self.assertEqual(old_user["username"], "")

    async def test_stats_dedup_google_email_and_ignore_guests(self):
        um = UserManager(self.users_path)
        await um.upsert_user(960674720, username="wezreg", first_name="Admin", source="bot")
        await um.record_login(960674720, source="app", device="Android")
        await um.upsert_email_user("dual@sonora.app", display_name="Dual")
        await um.upsert_google_user("dual@sonora.app", display_name="Dual Google")
        res_guest = await um.upsert_app_event({"account_id": "guest_default", "provider": "guest"})
        self.assertIsNone(res_guest)

        stats = um.compute_local_stats()
        self.assertEqual(stats["total_users"], 2)
        self.assertEqual(stats["telegram_bot_users"], 1)
        self.assertEqual(stats["app_users"], 2)
        self.assertEqual(stats["both_bot_and_app_users"], 1)
        self.assertEqual(stats["breakdown"]["email"], 1)
        self.assertEqual(stats["breakdown"]["google"], 1)
        self.assertEqual(stats["breakdown"]["telegram"], 1)
        self.assertEqual(stats["activity"]["online_now"], 2)

    async def test_kv_sync_hydrates_and_pushes_missing_with_fallback(self):
        mock_kv = MagicMock()
        mock_kv.migrate_legacy = AsyncMock(return_value={"success": True})
        mock_kv.export_all_users = AsyncMock(return_value=[
            {
                "user_id": "email_aabbccdd",
                "email": "cloud@sonora.app",
                "display_name": "Cloud User",
                "provider": "email",
                "providers": ["email"],
                "sources": ["app", "cloud_sync"],
                "app_used": True,
                "cloud_sync_used": True,
                "registered_at": "2026-11-25T10:00:00Z",
                "last_seen_at": "2026-11-27T10:00:00Z",
            }
        ])
        mock_kv.upsert_user = AsyncMock(return_value={"success": True})
        mock_kv.fetch_stats = AsyncMock(return_value={
            "success": True,
            "total_users": 2,
            "telegram_bot_users": 1,
            "app_users": 2,
            "both_bot_and_app_users": 1,
            "breakdown": {"email": 1, "google": 0, "telegram": 1, "apple": 0, "cloud_sync": 1},
            "activity": {"online_now": 1, "active_24h": 2, "active_7d": 2, "active_30d": 2},
            "storage": {"kv_connected": True, "kv_users_count": 2},
            "updated_at": "2026-11-27T12:00:00Z",
        })

        um = UserManager(self.users_path, kv_client=mock_kv)
        # Local-only user created before KV sync
        await um.upsert_user(960674720, username="wezreg", first_name="Admin", source="bot")
        await asyncio.sleep(0)

        mock_kv.upsert_user.reset_mock()
        stats = await um.sync_with_kv(run_migration=True)
        self.assertEqual(len(um._users), 2)
        self.assertEqual(stats["total_users"], 2)
        self.assertTrue(stats["storage"]["kv_connected"])
        # Local-only user must have been pushed to KV during merge
        mock_kv.upsert_user.assert_called()

        # When KV goes offline, get_live_stats falls back to local_cache_fallback
        mock_kv.fetch_stats = AsyncMock(return_value=None)
        fallback = await um.get_live_stats(force_refresh=True)
        self.assertEqual(fallback["total_users"], 2)
        self.assertFalse(fallback["storage"]["kv_connected"])
        self.assertEqual(fallback["storage"]["source"], "local_cache_fallback")


class TestHTTPGatewayEndpoints(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import bot
        from aiohttp.test_utils import TestClient, TestServer

        self.bot_mod = bot
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.orig_um = bot.user_manager
        self.orig_sm = bot.session_manager
        self.orig_avatars = bot.AVATARS_DIR
        self.orig_bot = bot.active_bot_instance

        bot.user_manager = UserManager(os.path.join(self.tmp_dir.name, "users.json"))
        bot.session_manager = bot.SessionManager()
        bot.AVATARS_DIR = os.path.join(self.tmp_dir.name, "avatars")
        os.makedirs(bot.AVATARS_DIR, exist_ok=True)
        bot.active_bot_instance = None

        app = bot.create_http_app()
        self.client = TestClient(TestServer(app))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        self.bot_mod.user_manager = self.orig_um
        self.bot_mod.session_manager = self.orig_sm
        self.bot_mod.AVATARS_DIR = self.orig_avatars
        self.bot_mod.active_bot_instance = self.orig_bot
        self.tmp_dir.cleanup()

    async def test_link_telegram_and_verify_link_without_nameerror(self):
        # Create email user and register target TG user
        email_user = await self.bot_mod.user_manager.upsert_email_user("appuser@sonora.app", display_name="AppUser")
        await self.bot_mod.user_manager.upsert_user(777888, username="tgfriend", first_name="Friend")

        resp1 = await self.client.post("/api/account/link-telegram", json={
            "user_id": email_user["user_id"],
            "telegram_handle": "@tgfriend",
        })
        self.assertEqual(resp1.status, 200)
        data1 = await resp1.json()
        self.assertTrue(data1["success"])

        sess = await self.bot_mod.session_manager.get_latest_session("tgfriend")
        self.assertIsNotNone(sess)

        # Wrong code -> 401
        bad = await self.client.post("/api/account/verify-link", json={
            "user_id": email_user["user_id"],
            "type": "telegram",
            "target": "@tgfriend",
            "code": "000000",
        })
        self.assertEqual(bad.status, 401)

        # Valid code -> 200 & merges cleanly
        ok = await self.client.post("/api/account/verify-link", json={
            "user_id": email_user["user_id"],
            "type": "telegram",
            "target": "@tgfriend",
            "code": sess.code,
        })
        self.assertEqual(ok.status, 200)
        ok_data = await ok.json()
        self.assertTrue(ok_data["verified"])
        self.assertEqual(ok_data["linked_telegram"], "@tgfriend")

    async def test_nameless_tg_user_verify_otp_by_numeric_id(self):
        await self.bot_mod.user_manager.upsert_user(555444333, username="", first_name="Максим", source="bot")
        sess = await self.bot_mod.session_manager.generate_otp("555444333", telegram_id=555444333)

        resp = await self.client.post("/api/verify-otp", json={
            "handle": "@555444333",
            "code": sess.code,
            "device": "Android (Смартфон)",
        })
        self.assertEqual(resp.status, 200)
        data = await resp.json()
        self.assertTrue(data["verified"])
        self.assertEqual(data["user_id"], "tg_555444333")
        self.assertEqual(data["telegram_id"], 555444333)

    async def test_google_complete_and_users_track_and_stats_and_avatar_persist(self):
        # 1. Google OAuth completion persists user
        self.bot_mod.session_manager.create_oauth_session("gauth_123")
        g_resp = await self.client.post("/api/google-complete", json={
            "session_id": "gauth_123",
            "email": "guser@gmail.com",
            "name": "G User",
        })
        self.assertEqual(g_resp.status, 200)

        # 2. /api/users/track registers email user & ignores guest
        t_resp = await self.client.post("/api/users/track", json={
            "account_id": "email_11223344",
            "email": "euser@gmail.com",
            "provider": "email",
            "source": "app",
            "event": "register",
        })
        self.assertEqual(t_resp.status, 200)

        guest_resp = await self.client.post("/api/users/track", json={
            "account_id": "guest_default",
        })
        self.assertEqual((await guest_resp.json()).get("ignored"), "guest")

        # 3. /api/stats & /health report total_users == 2
        s_resp = await self.client.get("/api/stats")
        s_json = await s_resp.json()
        self.assertEqual(s_json["total_users"], 2)
        self.assertEqual(s_json["breakdown"]["google"], 1)
        self.assertEqual(s_json["breakdown"]["email"], 1)

        h_resp = await self.client.get("/health")
        h_json = await h_resp.json()
        self.assertEqual(h_json["users_count"], 2)

        # 4. On-demand avatar download persists avatar_file to disk
        await self.bot_mod.user_manager.upsert_user(999111, username="avtest", first_name="Av")
        avatar_path = os.path.join(self.bot_mod.AVATARS_DIR, "999111.jpg")
        with open(avatar_path, "wb") as f:
            f.write(b"\xff\xd8\xff\xe0MOCKJPEG")

        mock_bot = MagicMock()
        self.bot_mod.active_bot_instance = mock_bot
        with patch.object(self.bot_mod, "download_telegram_avatar", AsyncMock(return_value="999111.jpg")):
            av_resp = await self.client.get("/api/avatar/avtest")
            self.assertEqual(av_resp.status, 200)

        reloaded = UserManager(self.bot_mod.user_manager.db_path)
        u_reloaded = await reloaded.get_by_telegram_id(999111)
        self.assertEqual(u_reloaded.get("avatar_file"), "999111.jpg")


class TestStatsCardsAndHtmlEscaping(unittest.TestCase):
    def test_format_stats_and_status_cards(self):
        import bot
        stats = {
            "total_users": 4,
            "telegram_bot_users": 2,
            "app_users": 3,
            "both_bot_and_app_users": 1,
            "breakdown": {"email": 1, "google": 1, "telegram": 2, "apple": 0, "cloud_sync": 2},
            "activity": {"online_now": 1, "active_24h": 3, "active_7d": 4, "active_30d": 4},
            "storage": {"kv_connected": True, "kv_users_count": 4, "local_cache_count": 2, "migrated_legacy_count": 1},
            "updated_at": "2026-11-27T15:00:00Z",
        }
        card = bot.format_stats_card(stats, "1ч 5м 0с")
        self.assertIn("Всего уникальных пользователей:</b> <b>4</b>", card)
        self.assertIn("Пользователи TG-бота:</b> <b>2</b>", card)
        self.assertIn("Аккаунты приложения:</b> <b>3</b>", card)
        self.assertIn("Cloudflare KV подключён", card)
        self.assertIn("(МСК)", card)

        status_card = bot.format_status_card(4, "1ч 5м 0с", stats=stats)
        self.assertIn("Всего уникальных пользователей:</b> <b>4</b>", status_card)
        self.assertIn("TG-бот: <b>2</b>", status_card)
        self.assertIn("Cloudflare KV:</b> 🟢 Подключён", status_card)

    def test_nameless_welcome_and_html_escaping(self):
        import bot
        text = bot.format_registered_welcome("<Max & Co>", "", "123456", 600, telegram_id=987654321)
        self.assertIn("&lt;Max &amp; Co&gt;", text)
        self.assertIn("ID: <code>987654321</code>", text)
        self.assertNotIn("@None", text)
        self.assertNotIn("@user", text)

        new_text = bot.format_new_registration_card("<A>", "", "654321", 600, telegram_id=112233)
        self.assertIn("&lt;A&gt;", new_text)
        self.assertIn("112233", new_text)

    def test_stats_keyboard_admin_vs_user(self):
        import bot
        adm_kb = bot.get_stats_keyboard(user_id=ADMIN_ID)
        adm_cbs = [b.callback_data for r in adm_kb.inline_keyboard for b in r]
        self.assertIn("adm_sync_kv", adm_cbs)
        self.assertIn("admin_panel", adm_cbs)

        usr_kb = bot.get_stats_keyboard(user_id=12345)
        usr_cbs = [b.callback_data for r in usr_kb.inline_keyboard for b in r]
        self.assertNotIn("adm_sync_kv", usr_cbs)


class TestTelegramBotHandlers(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import bot
        from aiogram import Dispatcher

        self.bot_mod = bot
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.orig_um = bot.user_manager
        self.orig_sm = bot.session_manager
        self.orig_rm = bot.reports_manager
        self.orig_last_menu = dict(bot.user_last_menu)

        bot.user_manager = UserManager(os.path.join(self.tmp_dir.name, "users.json"))
        bot.session_manager = bot.SessionManager()
        bot.reports_manager = ReportsManager(os.path.join(self.tmp_dir.name, "reports.json"))
        bot.user_last_menu.clear()

        self.mock_bot = MagicMock()
        self.mock_bot.send_message = AsyncMock(side_effect=lambda **kw: MagicMock(message_id=101, chat=MagicMock(id=kw["chat_id"])))
        self.mock_bot.delete_message = AsyncMock()
        self.mock_bot.get_user_profile_photos = AsyncMock(return_value=MagicMock(total_count=0, photos=[]))

        self.dp = Dispatcher()
        self.handlers = bot.register_bot_handlers(self.dp, self.mock_bot)

    async def asyncTearDown(self):
        self.bot_mod.user_manager = self.orig_um
        self.bot_mod.session_manager = self.orig_sm
        self.bot_mod.reports_manager = self.orig_rm
        self.bot_mod.user_last_menu.clear()
        self.bot_mod.user_last_menu.update(self.orig_last_menu)
        self.tmp_dir.cleanup()

    def _make_message(self, user_id: int, text: str, username: str = "", first_name: str = "User"):
        msg = MagicMock()
        msg.text = text
        msg.caption = None
        msg.chat = MagicMock(id=user_id)
        msg.from_user = MagicMock(
            id=user_id,
            username=username or None,
            first_name=first_name,
            last_name="",
            full_name=first_name,
        )
        msg.delete = AsyncMock()
        msg.answer = AsyncMock()
        return msg

    def test_commands_list_includes_stats(self):
        cmds = self.bot_mod.get_bot_commands_list()
        names = [c.command for c in cmds]
        self.assertIn("stats", names)
        self.assertIn("status", names)
        self.assertIn("admin", names) if "admin" in names else None

    async def test_on_start_registers_nameless_users_and_handles_auth_deeplink(self):
        m1 = self._make_message(111222, "/start", username="", first_name="Максим")
        m2 = self._make_message(333444, "/start auth_sess_99", username="", first_name="Максим")

        await self.handlers["on_start"](m1)
        await self.handlers["on_start"](m2)

        self.assertEqual(len(self.bot_mod.user_manager._users), 2)
        u1 = await self.bot_mod.user_manager.get_by_telegram_id(111222)
        u2 = await self.bot_mod.user_manager.get_by_telegram_id(333444)
        self.assertEqual(u1["username"], "")
        self.assertEqual(u2["username"], "")
        self.assertTrue(u1["bot_used"])
        self.assertTrue(u2["bot_used"])

        # Both received OTP codes in send_message
        sent_texts = [call.kwargs["text"] for call in self.mock_bot.send_message.call_args_list]
        self.assertEqual(len(sent_texts), 2)
        self.assertIn("111222", sent_texts[0])
        self.assertIn("автоматически создан", sent_texts[1].lower())

    async def test_on_stats_status_and_admin_panel_show_live_user_counts(self):
        await self.bot_mod.user_manager.upsert_user(960674720, username="wezreg", first_name="Admin", source="bot")
        await self.bot_mod.user_manager.upsert_email_user("listener@sonora.app", display_name="Listener")

        stats_msg = self._make_message(960674720, "/stats", username="wezreg", first_name="Admin")
        await self.handlers["on_stats"](stats_msg)
        stats_text = self.mock_bot.send_message.call_args.kwargs["text"]
        self.assertIn("Всего уникальных пользователей:</b> <b>2</b>", stats_text)
        self.assertIn("Пользователи TG-бота:</b> <b>1</b>", stats_text)
        self.assertIn("Аккаунты приложения:</b> <b>1</b>", stats_text)

        status_msg = self._make_message(960674720, "/status", username="wezreg", first_name="Admin")
        await self.handlers["on_status"](status_msg)
        status_text = self.mock_bot.send_message.call_args.kwargs["text"]
        self.assertIn("Всего уникальных пользователей:</b> <b>2</b>", status_text)

        admin_msg = self._make_message(960674720, "/admin", username="wezreg", first_name="Admin")
        await self.handlers["on_admin_panel"](admin_msg)
        admin_text = self.mock_bot.send_message.call_args.kwargs["text"]
        self.assertIn("Всего уникальных: <b>2</b>", admin_text)
        self.assertIn("Обращения и баги", admin_text)

        # Non-admin denied
        non_admin_msg = self._make_message(555666, "/admin", username="guestuser", first_name="Guest")
        await self.handlers["on_admin_panel"](non_admin_msg)
        non_admin_msg.answer.assert_called_once()
        self.assertIn("Доступ ограничен", non_admin_msg.answer.call_args.args[0])


class TestTokenFailFastAndAdditionalRoutes(unittest.IsolatedAsyncioTestCase):
    async def test_import_without_token_succeeds_and_runtime_fails_fast(self):
        import bot
        import config_kv

        with patch.dict(os.environ, {"SONORA_BOT_TOKEN": ""}, clear=False):
            with patch.object(config_kv, "BOT_TOKEN", ""), patch.object(bot, "BOT_TOKEN", ""):
                with self.assertRaises(RuntimeError):
                    config_kv.require_bot_token()
                with self.assertRaises(RuntimeError):
                    await bot.run_telegram_bot()
                with self.assertRaises(RuntimeError):
                    await bot.main()

                # Placeholder token also fails fast
                with self.assertRaises(RuntimeError):
                    config_kv.require_bot_token("your_bot_token_from_botfather")

                # Valid-shaped token passes validation
                tok = config_kv.require_bot_token("1234567890:ABCDEFGHIJKLMNOPQRSTUVWXYZ12345")
                self.assertTrue(tok.startswith("1234567890:"))

    async def test_email_otp_feedback_version_and_download_traversal(self):
        import bot
        from aiohttp.test_utils import TestClient, TestServer

        tmp_dir = tempfile.TemporaryDirectory()
        orig_um = bot.user_manager
        orig_rm = bot.reports_manager
        orig_dl = bot.DOWNLOADS_DIR
        orig_eom = bot.email_otp_manager
        orig_es = bot.email_service

        try:
            bot.user_manager = UserManager(os.path.join(tmp_dir.name, "users.json"))
            bot.reports_manager = ReportsManager(os.path.join(tmp_dir.name, "reports.json"))
            bot.email_otp_manager = bot.EmailOtpManager()
            bot.email_service = EmailService(config_file=os.path.join(tmp_dir.name, "email_cfg.json"))
            bot.email_service.reset_config()
            bot.DOWNLOADS_DIR = os.path.join(tmp_dir.name, "downloads")
            os.makedirs(bot.DOWNLOADS_DIR, exist_ok=True)
            with open(os.path.join(tmp_dir.name, "secret.txt"), "w", encoding="utf-8") as f:
                f.write("top-secret")

            client = TestClient(TestServer(bot.create_http_app()))
            await client.start_server()
            try:
                # 1. /api/version returns 2.8.0 manifest
                v_resp = await client.get("/api/version")
                self.assertEqual(v_resp.status, 200)
                v_json = await v_resp.json()
                self.assertEqual(v_json["version"], "2.8.0")

                # 2. Invalid email -> 400; valid email -> 200 demo code -> verify -> 200
                bad_email = await client.post("/api/send-email-otp", json={"email": "not-an-email"})
                self.assertEqual(bad_email.status, 400)

                send_resp = await client.post("/api/send-email-otp", json={"email": "edge@sonora.app"})
                self.assertEqual(send_resp.status, 200)
                send_json = await send_resp.json()
                self.assertTrue(send_json["is_demo"])
                otp_code = send_json["code"]
                self.assertEqual(len(otp_code), 6)

                verify_resp = await client.post("/api/verify-email-otp", json={
                    "email": "edge@sonora.app",
                    "code": otp_code,
                    "display_name": "Edge User",
                })
                self.assertEqual(verify_resp.status, 200)
                verify_json = await verify_resp.json()
                self.assertTrue(verify_json["verified"])
                self.assertTrue(verify_json["is_new_user"])

                # 3. /api/feedback empty -> 400; valid -> 200 + GET lists it
                bad_fb = await client.post("/api/feedback", json={"message": "   "})
                self.assertEqual(bad_fb.status, 400)

                ok_fb = await client.post("/api/feedback", json={
                    "category": "bug",
                    "name": "Tester",
                    "contact": "@tester",
                    "message": "Edge test report",
                })
                self.assertEqual(ok_fb.status, 200)
                fb_list = await (await client.get("/api/feedback")).json()
                self.assertEqual(fb_list["total"], 1)

                # 4. Path traversal on /downloads/ blocked (both URL-normalized and encoded)
                trav_encoded = await client.get("/downloads/%2e%2e%2fsecret.txt")
                self.assertEqual(trav_encoded.status, 404)
                trav_norm = await client.get("/downloads/../secret.txt")
                self.assertIn(trav_norm.status, (404, 405))
            finally:
                await client.close()
        finally:
            bot.user_manager = orig_um
            bot.reports_manager = orig_rm
            bot.DOWNLOADS_DIR = orig_dl
            bot.email_otp_manager = orig_eom
            bot.email_service = orig_es
            tmp_dir.cleanup()


class _FakeStreamContent:
    def __init__(self, chunks):
        self._chunks = chunks

    async def iter_chunked(self, _size):
        for ch in self._chunks:
            yield ch


class _FakeHttpResponse:
    def __init__(self, status=200, chunks=None, headers=None):
        self.status = status
        self.content = _FakeStreamContent(chunks or [])
        self.headers = headers or {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _FakeClientSession:
    def __init__(self, handler, *args, **kwargs):
        self._handler = handler

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def get(self, url, **kwargs):
        return self._handler(url, **kwargs)


class TestSiteUrlsAndDownloadDelivery(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import bot
        import config_kv
        from aiogram import Dispatcher

        self.bot_mod = bot
        self.config_kv = config_kv
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.dl_dir = os.path.join(self.tmp_dir.name, "downloads")
        os.makedirs(self.dl_dir, exist_ok=True)

        self.orig_um = bot.user_manager
        self.orig_sm = bot.session_manager
        self.orig_rm = bot.reports_manager
        self.orig_dl = bot.DOWNLOADS_DIR
        self.orig_last_menu = dict(bot.user_last_menu)

        bot.user_manager = UserManager(os.path.join(self.tmp_dir.name, "users.json"))
        bot.session_manager = bot.SessionManager()
        bot.reports_manager = ReportsManager(os.path.join(self.tmp_dir.name, "reports.json"))
        bot.DOWNLOADS_DIR = self.dl_dir
        bot.user_last_menu.clear()

        self.mock_bot = MagicMock()
        self.mock_bot.send_message = AsyncMock(
            side_effect=lambda **kw: MagicMock(message_id=101, chat=MagicMock(id=kw["chat_id"]))
        )
        self.mock_bot.delete_message = AsyncMock()
        self.mock_bot.send_chat_action = AsyncMock()
        self.mock_bot.get_user_profile_photos = AsyncMock(return_value=MagicMock(total_count=0, photos=[]))

        self.dp = Dispatcher()
        self.handlers = bot.register_bot_handlers(self.dp, self.mock_bot)

    async def asyncTearDown(self):
        self.bot_mod.user_manager = self.orig_um
        self.bot_mod.session_manager = self.orig_sm
        self.bot_mod.reports_manager = self.orig_rm
        self.bot_mod.DOWNLOADS_DIR = self.orig_dl
        self.bot_mod.user_last_menu.clear()
        self.bot_mod.user_last_menu.update(self.orig_last_menu)
        self.tmp_dir.cleanup()

    def _make_callback(self, user_id: int = 960674720, data: str = "send_apk_doc"):
        from aiogram import types

        cb = MagicMock(spec=types.CallbackQuery)
        cb.id = f"cb_{data}"
        cb.data = data
        cb.from_user = MagicMock(
            id=user_id,
            username="tester",
            first_name="Tester",
            last_name="",
            full_name="Tester",
        )
        cb.answer = AsyncMock()

        status_msg = MagicMock()
        status_msg.delete = AsyncMock()

        msg = MagicMock(spec=types.Message)
        msg.chat = MagicMock(id=user_id)
        msg.message_id = 55
        msg.photo = None
        msg.answer = AsyncMock(return_value=status_msg)
        msg.answer_document = AsyncMock()
        msg.edit_text = AsyncMock()
        msg.delete = AsyncMock()

        cb.message = msg
        cb._status_msg = status_msg
        return cb

    async def test_site_url_defaults_and_privacy_terms_buttons(self):
        expected_site = "https://sonora-website.sonoramusic.workers.dev"
        self.assertEqual(self.config_kv.SONORA_SITE_URL, expected_site)
        self.assertEqual(self.bot_mod.SONORA_SITE_URL, expected_site)
        self.assertEqual(self.config_kv.resolve_site_url("https://sonoramusic.ru/"), expected_site)
        self.assertEqual(self.config_kv.resolve_site_url("http://www.sonoramusic.ru"), expected_site)
        self.assertEqual(self.config_kv.resolve_site_url(""), expected_site)
        self.assertEqual(
            self.config_kv.resolve_site_url("sonora-website.sonoramusic.workers.dev/"),
            expected_site,
        )
        self.assertEqual(self.config_kv.resolve_site_url("javascript:alert(1)"), expected_site)
        self.assertEqual(self.config_kv.resolve_site_url("https://custom.sonora.dev/"), "https://custom.sonora.dev")

        render_yaml_path = os.path.join(self.config_kv.BASE_DIR, "render.yaml")
        with open(render_yaml_path, "r", encoding="utf-8") as f:
            render_yaml = f.read()
        self.assertIn("SONORA_SITE_URL", render_yaml)
        self.assertIn(expected_site, render_yaml)

        dl_kb = self.bot_mod.get_download_keyboard()
        dl_urls = [b.url for row in dl_kb.inline_keyboard for b in row if b.url]
        self.assertIn(expected_site, dl_urls)
        self.assertTrue(any("Sonora-v2.8.0-Android-armeabi-v7a.apk" in u for u in dl_urls))
        self.assertTrue(any("Sonora-v2.8.0-Android-arm64-v8a.apk" in u for u in dl_urls))

        privacy_cb = self._make_callback(data="privacy_menu")
        await self.handlers["on_privacy_menu_call"](privacy_cb)
        privacy_markup = privacy_cb.message.edit_text.call_args.kwargs["reply_markup"]
        privacy_urls = [b.url for row in privacy_markup.inline_keyboard for b in row if b.url]
        self.assertEqual(privacy_urls, [f"{expected_site}/privacy"])
        privacy_cb.answer.assert_awaited_once()

        terms_cb = self._make_callback(data="terms_menu")
        await self.handlers["on_terms_menu_call"](terms_cb)
        terms_markup = terms_cb.message.edit_text.call_args.kwargs["reply_markup"]
        terms_urls = [b.url for row in terms_markup.inline_keyboard for b in row if b.url]
        self.assertEqual(terms_urls, [f"{expected_site}/terms"])
        terms_cb.answer.assert_awaited_once()

        # Also test /privacy and /terms command message branch
        from aiogram import types
        msg_privacy = MagicMock(spec=types.Message)
        msg_privacy.text = "/privacy"
        msg_privacy.chat = MagicMock(id=960674720)
        msg_privacy.delete = AsyncMock()
        await self.handlers["on_privacy_menu_call"](msg_privacy)
        cmd_markup = self.mock_bot.send_message.call_args.kwargs["reply_markup"]
        cmd_urls = [b.url for row in cmd_markup.inline_keyboard for b in row if b.url]
        self.assertEqual(cmd_urls, [f"{expected_site}/privacy"])

    async def test_send_file_with_cleanup_calls_callback_answer_once_on_success_and_error(self):
        sample_file = os.path.join(self.dl_dir, "Sonora-v2.8.0-Setup.exe")
        with open(sample_file, "wb") as f:
            f.write(b"MZ_SAMPLE_SETUP")

        cb_ok = self._make_callback(data="send_setup_doc")
        await self.handlers["send_file_with_cleanup"](
            callback=cb_ok,
            file_path=sample_file,
            filename="Sonora-v2.8.0-Setup.exe",
            caption="Setup caption",
        )
        self.assertEqual(cb_ok.answer.await_count, 1)
        cb_ok.message.answer_document.assert_awaited_once()
        cb_ok._status_msg.delete.assert_awaited_once()

        # Upload failure must NOT trigger a second callback.answer()
        cb_err = self._make_callback(data="send_setup_doc")
        cb_err.message.answer_document = AsyncMock(side_effect=RuntimeError("Telegram upload <timeout>"))
        await self.handlers["send_file_with_cleanup"](
            callback=cb_err,
            file_path=sample_file,
            filename="Sonora-v2.8.0-Setup.exe",
            caption="Setup caption",
        )
        self.assertEqual(cb_err.answer.await_count, 1)
        cb_err._status_msg.delete.assert_awaited_once()
        fallback_call = cb_err.message.answer.call_args_list[-1]
        self.assertIn("скачать его по прямой ссылке", fallback_call.args[0])
        self.assertIn("&lt;timeout&gt;", fallback_call.args[0])

        # Unknown missing file alerts cleanly once
        cb_missing = self._make_callback(data="unknown")
        await self.handlers["send_file_with_cleanup"](
            callback=cb_missing,
            file_path=None,
            filename="unknown-missing.bin",
            caption="Missing",
        )
        cb_missing.answer.assert_awaited_once()
        self.assertTrue(cb_missing.answer.call_args.kwargs.get("show_alert"))

    async def test_ensure_download_file_downloads_and_caches_from_github_when_empty(self):
        requested_urls = []
        payload_bytes = b"APK_TEST_BYTES_" * 64

        def fake_get(url, **kwargs):
            requested_urls.append(url)
            if url.endswith("Sonora-v2.8.0-Android-armeabi-v7a.apk"):
                return _FakeHttpResponse(
                    status=200,
                    chunks=[payload_bytes[:200], payload_bytes[200:]],
                    headers={"content-length": str(len(payload_bytes))},
                )
            if url.endswith("Sonora-v2.8.0-Setup.exe"):
                # Simulate truncated response
                return _FakeHttpResponse(
                    status=200,
                    chunks=[b"PARTIAL"],
                    headers={"Content-Length": "9999"},
                )
            return _FakeHttpResponse(status=404)

        with patch("config_kv.aiohttp.ClientSession", side_effect=lambda *a, **kw: _FakeClientSession(fake_get)):
            path1 = await self.config_kv.ensure_download_file(
                "Sonora-v2.8.0-Android-armeabi-v7a.apk",
                downloads_dir=self.dl_dir,
            )
            self.assertIsNotNone(path1)
            self.assertTrue(os.path.isfile(path1))
            with open(path1, "rb") as f:
                self.assertEqual(f.read(), payload_bytes)
            self.assertEqual(len(requested_urls), 1)
            self.assertEqual(
                requested_urls[0],
                "https://github.com/unkn098wn/sonora-website/releases/download/v2.8.0/Sonora-v2.8.0-Android-armeabi-v7a.apk",
            )

            # Second call hits local cache without HTTP
            path2 = await self.config_kv.ensure_download_file(
                "Sonora-v2.8.0-Android-armeabi-v7a.apk",
                downloads_dir=self.dl_dir,
            )
            self.assertEqual(path2, path1)
            self.assertEqual(len(requested_urls), 1)

            # Truncated download fails safely and cleans up .part file
            bad_setup = await self.config_kv.ensure_download_file(
                "Sonora-v2.8.0-Setup.exe",
                downloads_dir=self.dl_dir,
            )
            self.assertIsNone(bad_setup)
            self.assertFalse(any(name.endswith(".part") for name in os.listdir(self.dl_dir)))

            # Path traversal rejected
            self.assertIsNone(
                await self.config_kv.ensure_download_file("../evil.exe", downloads_dir=self.dl_dir)
            )

    async def test_apk_chat_delivery_armv7_below_50mb_vs_custom_telegram_api_server(self):
        downloaded_requests = []

        def fake_get(url, **kwargs):
            downloaded_requests.append(url)
            body = b"FAKE_BINARY_PAYLOAD_" * 32
            return _FakeHttpResponse(
                status=200,
                chunks=[body],
                headers={"Content-Length": str(len(body))},
            )

        with patch("config_kv.aiohttp.ClientSession", side_effect=lambda *a, **kw: _FakeClientSession(fake_get)):
            # 1. Default Telegram Bot API (50 MB limit): send_apk_doc sends armeabi-v7a + ARM64 & Universal URL buttons
            with patch.dict(os.environ, {"TELEGRAM_API_SERVER": ""}, clear=False):
                self.assertFalse(self.config_kv.has_custom_telegram_api_server())
                self.assertEqual(
                    self.config_kv.get_telegram_upload_limit_bytes(),
                    self.config_kv.STANDARD_TELEGRAM_MAX_FILE_BYTES,
                )

                cb_apk = self._make_callback(data="send_apk_doc")
                await self.handlers["on_send_apk_doc_callback"](cb_apk)
                self.assertEqual(cb_apk.answer.await_count, 1)
                cb_apk.message.answer_document.assert_awaited_once()
                doc_arg = cb_apk.message.answer_document.call_args.args[0]
                self.assertEqual(doc_arg.filename, "Sonora-v2.8.0-Android-armeabi-v7a.apk")
                doc_kw = cb_apk.message.answer_document.call_args.kwargs
                self.assertIn("armeabi-v7a", doc_kw["caption"])
                btn_urls = [b.url for row in doc_kw["reply_markup"].inline_keyboard for b in row if b.url]
                self.assertIn(
                    "https://github.com/unkn098wn/sonora-website/releases/download/v2.8.0/Sonora-v2.8.0-Android-arm64-v8a.apk",
                    btn_urls,
                )
                self.assertIn(
                    "https://github.com/unkn098wn/sonora-website/releases/download/v2.8.0/Sonora-v2.8.0-Android.apk",
                    btn_urls,
                )

                # Legacy send_apk_arm64 under 50 MB limit offers direct GitHub links + ARMv7 chat button
                cb_arm64 = self._make_callback(data="send_apk_arm64")
                await self.handlers["on_send_apk_arm64_callback"](cb_arm64)
                self.assertEqual(cb_arm64.answer.await_count, 1)
                cb_arm64.message.answer_document.assert_not_awaited()
                msg_text = cb_arm64.message.answer.call_args.args[0]
                self.assertIn("превышает лимит", msg_text)
                self.assertNotIn("не найден на сервере", msg_text)
                arm64_kb = cb_arm64.message.answer.call_args.kwargs["reply_markup"]
                arm64_cbs = [b.callback_data for row in arm64_kb.inline_keyboard for b in row if b.callback_data]
                self.assertIn("send_apk_armv7", arm64_cbs)

                # send_setup_doc & send_portable download and send directly when downloads/ was empty
                cb_setup = self._make_callback(data="send_setup_doc")
                await self.handlers["on_send_setup_doc_callback"](cb_setup)
                self.assertEqual(cb_setup.answer.await_count, 1)
                self.assertEqual(
                    cb_setup.message.answer_document.call_args.args[0].filename,
                    "Sonora-v2.8.0-Setup.exe",
                )

                cb_port = self._make_callback(data="send_portable")
                await self.handlers["on_send_portable_callback"](cb_port)
                self.assertEqual(cb_port.answer.await_count, 1)
                self.assertEqual(
                    cb_port.message.answer_document.call_args.args[0].filename,
                    "Sonora-v2.8.0-Windows-x64-Portable.zip",
                )

                # send_all answers callback once and sends both Windows & Android files
                cb_all = self._make_callback(data="send_all")
                await self.handlers["on_send_all_callback"](cb_all)
                self.assertEqual(cb_all.answer.await_count, 1)
                sent_names = [c.args[0].filename for c in cb_all.message.answer_document.call_args_list]
                self.assertEqual(
                    sent_names,
                    ["Sonora-v2.8.0-Setup.exe", "Sonora-v2.8.0-Android-armeabi-v7a.apk"],
                )

            # 2. Custom Local Bot API (TELEGRAM_API_SERVER configured -> 2 GB limit allows Universal & ARM64 directly)
            with patch.dict(os.environ, {"TELEGRAM_API_SERVER": "http://localhost:8081"}, clear=False):
                self.assertTrue(self.config_kv.has_custom_telegram_api_server())
                self.assertEqual(
                    self.config_kv.get_telegram_upload_limit_bytes(),
                    self.config_kv.CUSTOM_TELEGRAM_MAX_FILE_BYTES,
                )

                cb_uni = self._make_callback(data="send_apk_doc")
                await self.handlers["on_send_apk_doc_callback"](cb_uni)
                self.assertEqual(cb_uni.answer.await_count, 1)
                self.assertEqual(
                    cb_uni.message.answer_document.call_args.args[0].filename,
                    "Sonora-v2.8.0-Android.apk",
                )

                cb_arm64_custom = self._make_callback(data="send_apk_arm64")
                await self.handlers["on_send_apk_arm64_callback"](cb_arm64_custom)
                self.assertEqual(cb_arm64_custom.answer.await_count, 1)
                self.assertEqual(
                    cb_arm64_custom.message.answer_document.call_args.args[0].filename,
                    "Sonora-v2.8.0-Android-arm64-v8a.apk",
                )

    async def test_apk_github_failure_gracefully_returns_direct_links_never_missing_error(self):
        with patch("config_kv.aiohttp.ClientSession", side_effect=lambda *a, **kw: _FakeClientSession(
            lambda url, **kw: _FakeHttpResponse(status=503)
        )):
            with patch.dict(os.environ, {"TELEGRAM_API_SERVER": ""}, clear=False):
                cb_fail = self._make_callback(data="send_apk")
                await self.handlers["on_send_apk_doc_callback"](cb_fail)
                self.assertEqual(cb_fail.answer.await_count, 1)
                cb_fail.message.answer_document.assert_not_awaited()
                cb_fail._status_msg.delete.assert_awaited_once()
                fb_call = cb_fail.message.answer.call_args_list[-1]
                self.assertNotIn("не найден на сервере", fb_call.args[0])
                fb_urls = [b.url for row in fb_call.kwargs["reply_markup"].inline_keyboard for b in row if b.url]
                self.assertTrue(any("Sonora-v2.8.0-Android-armeabi-v7a.apk" in u for u in fb_urls))
                self.assertTrue(any("Sonora-v2.8.0-Android-arm64-v8a.apk" in u for u in fb_urls))
                self.assertTrue(any("Sonora-v2.8.0-Android.apk" in u for u in fb_urls))

    async def test_http_downloads_fallback_redirects_to_github_or_serves_local(self):
        from aiohttp.test_utils import TestClient, TestServer

        client = TestClient(TestServer(self.bot_mod.create_http_app()))
        await client.start_server()
        try:
            # 1. Missing locally, known GitHub release asset -> 302 redirect
            r_setup = await client.get("/downloads/Sonora-v2.8.0-Setup.exe", allow_redirects=False)
            self.assertEqual(r_setup.status, 302)
            self.assertEqual(
                r_setup.headers.get("Location"),
                "https://github.com/unkn098wn/sonora-website/releases/download/v2.8.0/Sonora-v2.8.0-Setup.exe",
            )

            r_armv7 = await client.get("/downloads/Sonora-v2.8.0-Android-armeabi-v7a.apk", allow_redirects=False)
            self.assertEqual(r_armv7.status, 302)
            self.assertEqual(
                r_armv7.headers.get("Location"),
                "https://github.com/unkn098wn/sonora-website/releases/download/v2.8.0/Sonora-v2.8.0-Android-armeabi-v7a.apk",
            )

            # 2. Present locally -> 200 FileResponse
            local_setup = os.path.join(self.dl_dir, "Sonora-v2.8.0-Setup.exe")
            with open(local_setup, "wb") as f:
                f.write(b"LOCAL_EXE_BYTES")
            r_local = await client.get("/downloads/Sonora-v2.8.0-Setup.exe", allow_redirects=False)
            self.assertEqual(r_local.status, 200)
            self.assertEqual(await r_local.read(), b"LOCAL_EXE_BYTES")

            # 3. Unknown non-release filename -> 404
            r_unknown = await client.get("/downloads/nonexistent-asset.zip", allow_redirects=False)
            self.assertEqual(r_unknown.status, 404)

            # 4. Path traversal -> 404
            r_trav = await client.get("/downloads/%2e%2e%2fsecret.txt", allow_redirects=False)
            self.assertEqual(r_trav.status, 404)
        finally:
            await client.close()

    async def test_build_telegram_bot_wires_custom_api_server_and_timeout(self):
        valid_tok = "1234567890:ABCDEFGHIJKLMNOPQRSTUVWXYZ12345"

        with patch.dict(os.environ, {"TELEGRAM_API_SERVER": ""}, clear=False):
            bot_default = self.bot_mod.build_telegram_bot(token=valid_tok)
            try:
                self.assertEqual(
                    bot_default.session.api.base,
                    "https://api.telegram.org/bot{token}/{method}",
                )
                self.assertGreaterEqual(bot_default.session.timeout, 180.0)
            finally:
                await bot_default.session.close()

        with patch.dict(os.environ, {"TELEGRAM_API_SERVER": "http://localhost:8081/"}, clear=False):
            bot_custom = self.bot_mod.build_telegram_bot(token=valid_tok)
            try:
                self.assertEqual(
                    bot_custom.session.api.base,
                    "http://localhost:8081/bot{token}/{method}",
                )
                self.assertGreaterEqual(bot_custom.session.timeout, 180.0)
            finally:
                await bot_custom.session.close()

    async def test_dispatcher_feed_update_end_to_end_download_and_legal_callbacks(self):
        import datetime
        from aiogram import Bot, Dispatcher, types
        from aiogram.client.default import DefaultBotProperties

        real_bot = Bot(
            token="1234567890:ABCDEFGHIJKLMNOPQRSTUVWXYZ12345",
            default=DefaultBotProperties(parse_mode="HTML"),
        )
        calls = []

        async def fake_make_request(bot_inst, method, timeout=None):
            method_name = type(method).__name__
            calls.append((method_name, method))
            if method_name in ("SendMessage", "EditMessageText"):
                return types.Message(
                    message_id=900 + len(calls),
                    date=datetime.datetime.now(datetime.timezone.utc),
                    chat=types.Chat(id=method.chat_id, type="private"),
                    text=getattr(method, "text", ""),
                ).as_(real_bot)
            if method_name == "SendDocument":
                return types.Message(
                    message_id=900 + len(calls),
                    date=datetime.datetime.now(datetime.timezone.utc),
                    chat=types.Chat(id=method.chat_id, type="private"),
                ).as_(real_bot)
            return True

        real_bot.session.make_request = fake_make_request

        dp = Dispatcher()
        self.bot_mod.register_bot_handlers(dp, real_bot)

        def fake_get(url, **kwargs):
            payload = b"REAL_PAYLOAD_" * 16
            return _FakeHttpResponse(
                status=200,
                chunks=[payload],
                headers={"Content-Length": str(len(payload))},
            )

        try:
            with patch("config_kv.aiohttp.ClientSession", side_effect=lambda *a, **kw: _FakeClientSession(fake_get)), \
                 patch.dict(os.environ, {"TELEGRAM_API_SERVER": ""}, clear=False):
                expected_docs = {
                    "dl_menu": [],
                    "send_apk": ["Sonora-v2.8.0-Android-armeabi-v7a.apk"],
                    "send_apk_doc": ["Sonora-v2.8.0-Android-armeabi-v7a.apk"],
                    "send_setup": ["Sonora-v2.8.0-Setup.exe"],
                    "send_setup_doc": ["Sonora-v2.8.0-Setup.exe"],
                    "send_portable": ["Sonora-v2.8.0-Windows-x64-Portable.zip"],
                    "send_apk_armv7": ["Sonora-v2.8.0-Android-armeabi-v7a.apk"],
                    "send_apk_arm64": [],
                    "send_all": [
                        "Sonora-v2.8.0-Setup.exe",
                        "Sonora-v2.8.0-Android-armeabi-v7a.apk",
                    ],
                    "privacy_menu": [],
                    "terms_menu": [],
                }
                for idx, (cb_data, exp_files) in enumerate(expected_docs.items(), start=1):
                    calls.clear()
                    upd = types.Update(
                        update_id=idx,
                        callback_query=types.CallbackQuery(
                            id=f"q_{idx}",
                            from_user=types.User(id=960674720, is_bot=False, first_name="Test"),
                            chat_instance="ci_e2e",
                            data=cb_data,
                            message=types.Message(
                                message_id=77,
                                date=datetime.datetime.now(datetime.timezone.utc),
                                chat=types.Chat(id=960674720, type="private"),
                                text="menu",
                            ),
                        ),
                    )
                    await dp.feed_update(real_bot, upd)
                    ans_calls = [m for name, m in calls if name == "AnswerCallbackQuery"]
                    self.assertEqual(len(ans_calls), 1, f"{cb_data} must answer callback exactly once")
                    sent_docs = [m.document.filename for name, m in calls if name == "SendDocument"]
                    self.assertEqual(sent_docs, exp_files, f"Unexpected docs for {cb_data}")
                    if exp_files:
                        del_calls = [m for name, m in calls if name == "DeleteMessage"]
                        self.assertEqual(len(del_calls), len(exp_files))

                # InaccessibleMessage (>48h old / deleted message) must still deliver APK cleanly & never crash
                calls.clear()
                inaccessible_upd = types.Update(
                    update_id=999,
                    callback_query=types.CallbackQuery(
                        id="q_inacc",
                        from_user=types.User(id=960674720, is_bot=False, first_name="Test"),
                        chat_instance="ci_e2e",
                        data="send_apk_doc",
                        message=types.InaccessibleMessage(
                            chat=types.Chat(id=960674720, type="private"),
                            message_id=78,
                        ),
                    ),
                )
                await dp.feed_update(real_bot, inaccessible_upd)
                ans_inacc = [m for name, m in calls if name == "AnswerCallbackQuery"]
                self.assertEqual(len(ans_inacc), 1)
                self.assertEqual(
                    [m.document.filename for name, m in calls if name == "SendDocument"],
                    ["Sonora-v2.8.0-Android-armeabi-v7a.apk"],
                )

                # Callback with message=None alerts cleanly once
                calls.clear()
                no_msg_upd = types.Update(
                    update_id=1000,
                    callback_query=types.CallbackQuery(
                        id="q_none",
                        from_user=types.User(id=960674720, is_bot=False, first_name="Test"),
                        chat_instance="ci_e2e",
                        data="send_apk_doc",
                        message=None,
                    ),
                )
                await dp.feed_update(real_bot, no_msg_upd)
                ans_none = [m for name, m in calls if name == "AnswerCallbackQuery"]
                self.assertEqual(len(ans_none), 1)
                self.assertTrue(ans_none[0].show_alert)

                # InaccessibleMessage on privacy_menu falls back cleanly to SendMessage instead of edit_text crash
                calls.clear()
                inaccessible_privacy = types.Update(
                    update_id=1001,
                    callback_query=types.CallbackQuery(
                        id="q_inacc_priv",
                        from_user=types.User(id=960674720, is_bot=False, first_name="Test"),
                        chat_instance="ci_e2e",
                        data="privacy_menu",
                        message=types.InaccessibleMessage(
                            chat=types.Chat(id=960674720, type="private"),
                            message_id=79,
                        ),
                    ),
                )
                await dp.feed_update(real_bot, inaccessible_privacy)
                self.assertEqual(sum(1 for name, _ in calls if name == "AnswerCallbackQuery"), 1)
                self.assertEqual(sum(1 for name, _ in calls if name == "SendMessage"), 1)
        finally:
            await real_bot.session.close()


if __name__ == "__main__":
    unittest.main()
