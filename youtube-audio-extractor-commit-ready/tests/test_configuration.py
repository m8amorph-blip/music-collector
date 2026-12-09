import tempfile
import unittest
from pathlib import Path

from services.configuration import get_settings, load_environment


class ConfigurationTests(unittest.TestCase):
    def test_optional_credentials_and_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = get_settings(env_file=root / "missing.env", environ={}, project_root=root)
            self.assertIsNone(settings.telegram_bot_token)
            self.assertIsNone(settings.navidrome_password)
            self.assertIsNone(settings.youtube_api_key)
            self.assertEqual(settings.master_csv_path, root / "youtube_music_collection_fixed.csv")
            self.assertEqual(settings.music_storage_path, root / "downloads")
            self.assertEqual(settings.navidrome_url, "http://127.0.0.1:4533")

    def test_env_file_and_process_environment_precedence(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".env"
            env_file.write_text(
                'YOUTUBE_API_KEY="file-value"\nTELEGRAM_ADMIN_IDS=10, 20\n'
                'NAVIDROME_URL=http://music.local/\n', encoding="utf-8"
            )
            loaded = load_environment(env_file, {"YOUTUBE_API_KEY": "process-value"})
            self.assertEqual(loaded["YOUTUBE_API_KEY"], "process-value")
            settings = get_settings(env_file, {}, Path(tmp))
            self.assertEqual(settings.youtube_api_key, "file-value")
            self.assertEqual(settings.telegram_admin_ids, (10, 20))
            self.assertEqual(settings.navidrome_url, "http://music.local")

    def test_navidrome_user_uses_preferred_name_with_legacy_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            preferred = get_settings(
                env_file=root / "missing.env",
                environ={"NAVIDROME_USER": "new-user", "NAVIDROME_USERNAME": "old-user"},
                project_root=root,
            )
            self.assertEqual(preferred.navidrome_user, "new-user")
            legacy = get_settings(
                env_file=root / "missing.env", environ={"NAVIDROME_USERNAME": "old-user"}, project_root=root
            )
            self.assertEqual(legacy.navidrome_user, "old-user")

    def test_invalid_telegram_id_fails_without_exposing_secrets(self):
        with self.assertRaisesRegex(ValueError, "comma-separated integers"):
            get_settings(environ={"TELEGRAM_ADMIN_IDS": "one"})


if __name__ == "__main__":
    unittest.main()
