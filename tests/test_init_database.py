import os
import shutil
import sqlite3
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest.mock import patch

from scripts import init_database


class InitializeDatabaseTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.database = self.root / "data" / "quiz.db"
        self.schema = self.root / "schema.sql"

    def write_schema(self, extra_sql):
        schema = init_database.DEFAULT_SCHEMA.read_text(encoding="utf-8")
        self.schema.write_text(schema + "\n" + extra_sql, encoding="utf-8")

    def test_creates_parent_directory_and_database(self):
        self.assertFalse(self.database.parent.exists())
        self.assertTrue(init_database.initialize_database(self.database))
        self.assertEqual(list(self.database.parent.iterdir()), [self.database])
        with closing(sqlite3.connect(self.database)) as connection:
            objects = set(connection.execute(
                "SELECT type, name FROM sqlite_schema WHERE type IN ('table', 'trigger')"
            ))
            self.assertEqual(objects, {
                ("table", "bible_books"),
                ("table", "bible_chapters"),
                ("table", "questions"),
                ("table", "choices"),
                ("table", "question_references"),
                ("trigger", "question_references_check_verse_end_insert"),
                ("trigger", "question_references_check_verse_end_update"),
                ("trigger", "bible_chapters_preserve_reference_ranges"),
            })
            self.assertEqual(connection.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertEqual(connection.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone(), (2,))
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM bible_books").fetchone(), (0,))

    def test_preserves_existing_database(self):
        self.database.parent.mkdir()
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("CREATE TABLE saved_data (value TEXT)")
            connection.execute("INSERT INTO saved_data VALUES ('기존 데이터')")
        original = self.database.read_bytes()
        self.assertFalse(init_database.initialize_database(self.database))
        self.assertEqual(self.database.read_bytes(), original)

    def test_concurrent_initialization_keeps_winner(self):
        self.write_schema("PRAGMA application_id = 1;")
        other_schema = self.root / "other.sql"
        other_schema.write_text(
            self.schema.read_text(encoding="utf-8") + "\nPRAGMA application_id = 2;",
            encoding="utf-8",
        )
        barrier = Barrier(2)
        link = os.link

        def link_together(source, destination):
            barrier.wait(timeout=10)
            link(source, destination)

        with patch.object(init_database.os, "link", side_effect=link_together):
            with ThreadPoolExecutor(max_workers=2) as executor:
                first = executor.submit(init_database.initialize_database, self.database, self.schema)
                second = executor.submit(init_database.initialize_database, self.database, other_schema)
                results = [first.result(), second.result()]

        self.assertEqual(results.count(True), 1)
        with closing(sqlite3.connect(self.database)) as connection:
            self.assertEqual(
                connection.execute("PRAGMA application_id").fetchone(),
                (results.index(True) + 1,),
            )
        self.assertEqual(list(self.database.parent.iterdir()), [self.database])

    def test_missing_schema_fails_before_creating_directory(self):
        with self.assertRaisesRegex(FileNotFoundError, "스키마 파일"):
            init_database.initialize_database(self.database, self.schema)
        self.assertFalse(self.database.parent.exists())

    def test_invalid_sql_leaves_no_database_or_temporary_files(self):
        self.write_schema("THIS IS NOT SQL;")
        self.database.parent.mkdir()
        unrelated = self.database.parent / ".quiz-db-init-other"
        unrelated.mkdir()
        with self.assertRaises(sqlite3.OperationalError):
            init_database.initialize_database(self.database, self.schema)
        self.assertEqual(list(self.database.parent.iterdir()), [unrelated])

    def test_foreign_keys_are_enabled_during_schema_execution(self):
        self.write_schema("INSERT INTO bible_chapters VALUES (1, 1, 30);")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "FOREIGN KEY"):
            init_database.initialize_database(self.database, self.schema)
        self.assertEqual(list(self.database.parent.iterdir()), [])

    def test_foreign_key_check_rejects_deferred_violation(self):
        self.write_schema(
            "PRAGMA defer_foreign_keys = ON;\n"
            "INSERT INTO bible_chapters VALUES (1, 1, 30);"
        )
        with self.assertRaisesRegex(RuntimeError, "외래키 무결성 검사"):
            init_database.initialize_database(self.database, self.schema)
        self.assertEqual(list(self.database.parent.iterdir()), [])

    def test_integrity_check_rejects_invalid_data(self):
        self.write_schema(
            "PRAGMA ignore_check_constraints = ON;\n"
            "INSERT INTO questions (question) VALUES ('');\n"
            "PRAGMA ignore_check_constraints = OFF;"
        )
        with self.assertRaisesRegex(RuntimeError, "데이터베이스 무결성 검사"):
            init_database.initialize_database(self.database, self.schema)
        self.assertEqual(list(self.database.parent.iterdir()), [])

    def test_rejects_unsupported_sqlite_version(self):
        with patch.object(sqlite3, "sqlite_version_info", (3, 36, 0)):
            with self.assertRaisesRegex(RuntimeError, "SQLite 3.37.0 이상"):
                init_database.initialize_database(self.database)
        self.assertFalse(self.database.parent.exists())

    def test_cli_uses_project_paths_from_another_directory_and_preserves_database(self):
        script = self.root / "scripts" / "init_database.py"
        script.parent.mkdir()
        shutil.copyfile(init_database.__file__, script)
        schema = self.root / "database" / "schema.sql"
        schema.parent.mkdir()
        shutil.copyfile(init_database.DEFAULT_SCHEMA, schema)
        other_directory = self.root / "elsewhere"
        other_directory.mkdir()

        def run(*args):
            return subprocess.run(
                [sys.executable, str(script), *args], cwd=other_directory,
                capture_output=True, encoding="utf-8", timeout=10,
            )

        first = run()
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertIn("초기화 완료", first.stdout)
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("INSERT INTO questions (question) VALUES ('기존 문제')")
        original = self.database.read_bytes()

        repeated = run()
        self.assertEqual(repeated.returncode, 0, repeated.stderr)
        self.assertIn("보존했습니다", repeated.stdout)
        self.assertEqual(self.database.read_bytes(), original)

        custom = run("--database", "custom/quiz.db")
        self.assertEqual(custom.returncode, 0, custom.stderr)
        self.assertTrue((self.root / "custom" / "quiz.db").is_file())
        self.assertEqual(list(other_directory.iterdir()), [])

        schema.unlink()
        failed = run("--database", "missing/quiz.db")
        self.assertEqual(failed.returncode, 1)
        self.assertIn("스키마 파일을 찾을 수 없습니다", failed.stderr)
        self.assertFalse((self.root / "missing").exists())
