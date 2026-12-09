import asyncio
import sys
import tempfile
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, patch

from services.configuration import get_settings
from services.telegram_bot import (
    TelegramRole,
    handle_other_message,
    help_command,
    role_for_user,
    start_command,
    status_command,
    create_application,
    telegram_error_handler,
)


def make_update(user_id):
    # Mock Telegram's reply API so handler tests never contact Telegram.
    message = SimpleNamespace(
        reply_text=AsyncMock(return_value=SimpleNamespace(message_id=500))
    )
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=user_id) if user_id is not None else None,
        effective_message=message,
    )
    return update, message


def make_context():
    settings = get_settings(
        environ={
            "TELEGRAM_ADMIN_IDS": "101, 102",
            "TELEGRAM_FAMILY_MEMBER_IDS": "201, 202",
        }
    )
    return SimpleNamespace(application=SimpleNamespace(bot_data={"telegram_settings": settings}))


def make_startup_settings(**overrides):
    environ = {
        "TELEGRAM_BOT_TOKEN": "configured-placeholder",
        "TELEGRAM_ADMIN_IDS": "101",
        "TELEGRAM_FAMILY_MEMBER_IDS": "201",
    }
    environ.update(overrides)
    return get_settings(
        env_file=Path("/tmp/nonexistent-telegram-test.env"),
        environ=environ,
    )


class TelegramBotTests(unittest.TestCase):
    def test_role_assignment_and_admin_precedence(self):
        settings = make_context().application.bot_data["telegram_settings"]
        self.assertEqual(role_for_user(101, settings), TelegramRole.ADMINISTRATOR)
        self.assertEqual(role_for_user(201, settings), TelegramRole.FAMILY_MEMBER)
        self.assertIsNone(role_for_user(999, settings))
        self.assertIsNone(role_for_user(None, settings))

    def test_start_gives_admin_permission_label(self):
        update, message = make_update(101)
        asyncio.run(start_command(update, make_context()))
        message.reply_text.assert_awaited_once_with(
            "Welcome. Your access level is administrator. Use /help to see available commands."
        )

    def test_help_available_to_family_member(self):
        update, message = make_update(201)
        asyncio.run(help_command(update, make_context()))
        message.reply_text.assert_awaited_once_with(
            "Available commands: /start, /help, /status, /library [page], "
            "/search <title or artist> [page=N], /recent [page], /count, "
            "/info <track number>, /charts [country code], /ytsearch <query>, "
            "/downloads, /downloadstatus, /ndsearch <query>, /artists, "
            "/albums [page], /album <id>, /setplaylist <name>, /playlists, "
            "/removeplaylist <name>, /addtoplaylist <song name> <playlist name>, "
            "/playlistuploads, /resolveupload <upload_id> sent|retry. "
            "Playlist commands are administrator only. "
            "Use /ytsearch <query> [--playlist <name>] or /charts [country] [--playlist <name>]. "
            "Select a result, review it, then explicitly approve its addition."
        )

    def test_status_identifies_regular_member_role(self):
        update, message = make_update(202)
        asyncio.run(status_command(update, make_context()))
        message.reply_text.assert_awaited_once_with(
            "Bot is running. Your access level is family member."
        )

    def test_unauthorized_command_is_rejected(self):
        update, message = make_update(999)
        with self.assertLogs("services.telegram_bot", level="WARNING") as captured:
            asyncio.run(status_command(update, make_context()))
        message.reply_text.assert_awaited_once_with("Access denied.")
        self.assertNotIn("999", " ".join(captured.output))

    def test_unauthorized_other_message_is_rejected(self):
        update, message = make_update(999)
        asyncio.run(handle_other_message(update, make_context()))
        message.reply_text.assert_awaited_once_with("Access denied.")

    def test_missing_user_is_rejected(self):
        update, message = make_update(None)
        asyncio.run(handle_other_message(update, make_context()))
        message.reply_text.assert_awaited_once_with("Access denied.")

    def test_startup_requires_token(self):
        settings = make_startup_settings(TELEGRAM_BOT_TOKEN="")
        with self.assertRaisesRegex(ValueError, "TELEGRAM_BOT_TOKEN"):
            create_application(settings)

    def test_startup_requires_administrator_even_if_family_is_configured(self):
        settings = make_startup_settings(TELEGRAM_ADMIN_IDS="")
        with self.assertRaisesRegex(ValueError, "administrator ID"):
            create_application(settings)

    def test_startup_rejects_nonpositive_admin_id(self):
        settings = make_startup_settings(TELEGRAM_ADMIN_IDS="0")
        with self.assertRaisesRegex(ValueError, "positive numeric"):
            create_application(settings)

    def test_configuration_loader_rejects_invalid_id_list(self):
        with self.assertRaisesRegex(ValueError, "comma-separated integers"):
            get_settings(
                env_file=Path("/tmp/nonexistent-telegram-test.env"),
                environ={
                    "TELEGRAM_BOT_TOKEN": "configured-placeholder",
                    "TELEGRAM_ADMIN_IDS": "not-numeric",
                },
            )

    def test_api_error_logging_omits_error_message(self):
        context = SimpleNamespace(error=RuntimeError("sensitive-placeholder 999"))
        with self.assertLogs("services.telegram_bot", level="ERROR") as captured:
            asyncio.run(telegram_error_handler(None, context))
        output = " ".join(captured.output)
        self.assertIn("RuntimeError", output)
        self.assertNotIn("sensitive-placeholder", output)
        self.assertNotIn("999", output)

    def test_application_registers_playlist_commands_and_callbacks(self):
        handlers = []
        errors = []

        class FakeApplication:
            def __init__(self):
                self.bot_data = {}
            def add_handler(self, handler):
                handlers.append(handler)
            def add_error_handler(self, handler):
                errors.append(handler)

        class Builder:
            def token(self, _token):
                return self
            def post_init(self, callback):
                self.post_init_callback = callback
                return self
            def post_shutdown(self, callback):
                self.post_shutdown_callback = callback
                return self
            def build(self):
                return FakeApplication()

        class FakeHandler:
            def __init__(self, *args, **kwargs):
                self.args = args
                self.kwargs = kwargs

        fake_ext = ModuleType("telegram.ext")
        fake_ext.Application = SimpleNamespace(builder=Builder)
        fake_ext.CommandHandler = FakeHandler
        fake_ext.CallbackQueryHandler = FakeHandler
        fake_ext.MessageHandler = FakeHandler
        fake_ext.filters = SimpleNamespace(ALL=object())
        fake_telegram = ModuleType("telegram")
        fake_telegram.__path__ = []
        fake_telegram.ext = fake_ext

        with tempfile.TemporaryDirectory() as tmp:
            settings = get_settings(
                env_file=Path(tmp) / "missing.env",
                environ={
                    "TELEGRAM_BOT_TOKEN": "configured-placeholder",
                    "TELEGRAM_ADMIN_IDS": "101",
                    "DATABASE_PATH": str(Path(tmp) / "state.sqlite3"),
                    "MASTER_CSV_PATH": str(Path(tmp) / "master.csv"),
                },
                project_root=Path(tmp),
            )
            with patch.dict(sys.modules, {"telegram": fake_telegram, "telegram.ext": fake_ext}):
                application = create_application(settings)

        commands = [handler.args[0] for handler in handlers if handler.args and isinstance(handler.args[0], str)]
        self.assertTrue({"ndsearch", "artists", "albums", "album", "setplaylist", "playlists",
                         "addtoplaylist", "playlistuploads", "resolveupload"}.issubset(commands))
        callback_handlers = [handler for handler in handlers if handler.args and handler.args[0] is not str]
        patterns = [handler.kwargs.get("pattern") for handler in callback_handlers]
        self.assertIn("^nd:", patterns)
        self.assertIn("^atp:", patterns)
        self.assertEqual(application.bot_data["download_worker"].playlist_router.admin_ids, (101,))
        self.assertEqual(application.bot_data["navidrome_client"].base_url, "http://127.0.0.1:4533")
        self.assertTrue(errors)


if __name__ == "__main__":
    unittest.main()
