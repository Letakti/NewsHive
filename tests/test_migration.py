import importlib.util
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _load_migration_module():
    script_path = PROJECT_ROOT / "scripts" / "migrate_file_storage_to_db.py"
    spec = importlib.util.spec_from_file_location("migrate_file_storage_to_db", script_path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class MigrationTestCase(unittest.TestCase):
    def test_migration_is_idempotent(self) -> None:
        module = _load_migration_module()
        self.addCleanup(sys.modules.pop, "migrate_file_storage_to_db", None)

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            user_sources_path = tmp / "user_sources.json"
            user_preferences_path = tmp / "user_preferences.json"
            groups_path = tmp / "groups.txt"
            db_path = tmp / "migrated.db"

            user_sources_path.write_text(
                json.dumps({"100": {"Feed": "https://example.com/rss"}}),
                encoding="utf-8",
            )
            user_preferences_path.write_text(
                json.dumps(
                    {
                        "100": {
                            "delivery_mode": "digest",
                            "max_items_per_push": 5,
                            "only_top_news": False,
                            "quiet_hours": {"start": 22, "end": 8},
                        }
                    }
                ),
                encoding="utf-8",
            )
            groups_path.write_text("-1001\nnot-a-chat\n", encoding="utf-8")

            conn = sqlite3.connect(db_path)
            try:
                module.ensure_tables(conn)

                first_sources = module.migrate_user_sources(conn, user_sources_path)
                first_prefs = module.migrate_user_preferences(conn, user_preferences_path)
                first_groups = module.migrate_groups(conn, groups_path)

                self.assertEqual((first_sources.inserted, first_sources.updated), (1, 0))
                self.assertEqual((first_prefs.inserted, first_prefs.updated), (1, 0))
                self.assertEqual(first_groups.inserted, 1)
                self.assertEqual(len(first_groups.skipped), 1)

                second_sources = module.migrate_user_sources(conn, user_sources_path)
                second_prefs = module.migrate_user_preferences(conn, user_preferences_path)
                second_groups = module.migrate_groups(conn, groups_path)

                self.assertEqual((second_sources.inserted, second_sources.updated), (0, 0))
                self.assertEqual((second_prefs.inserted, second_prefs.updated), (0, 0))
                self.assertEqual(second_groups.inserted, 0)

                source_rows = conn.execute(
                    "SELECT user_id, source_name, source_url FROM user_sources"
                ).fetchall()
                prefs_rows = conn.execute(
                    "SELECT user_id, delivery_mode, max_items_per_push, only_top_news, quiet_start, quiet_end "
                    "FROM user_preferences"
                ).fetchall()
                group_rows = conn.execute("SELECT chat_id FROM bot_groups").fetchall()
            finally:
                conn.close()

            self.assertEqual(source_rows, [("100", "Feed", "https://example.com/rss")])
            self.assertEqual(prefs_rows, [("100", "digest", 5, 0, 22, 8)])
            self.assertEqual(group_rows, [("-1001",)])


if __name__ == "__main__":
    unittest.main()
