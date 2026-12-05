import hashlib
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from scripts import init_database, migrate_schema


class MigrateSchemaTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "quiz.db"

    def create_legacy_database(self, version=0):
        schema = migrate_schema.V1_SCHEMA.read_text(encoding="utf-8")
        with closing(sqlite3.connect(self.path)) as connection, connection:
            init_database.enable_foreign_keys(connection)
            connection.executescript(schema)
            connection.execute(f"PRAGMA user_version = {version}")
            connection.execute("INSERT INTO bible_books VALUES (1, '창세기', '창', '구약', '모세오경', 50)")
            connection.execute("INSERT INTO bible_chapters VALUES (1, 1, 31)")
            connection.execute("""
                INSERT INTO questions
                    (id, question, difficulty, hint, explanation, review_status, created_at, updated_at)
                VALUES (8, '기존 문제', '고급', '힌트', '해설', 'published',
                        '2025-01-01 00:00:00', '2025-02-01 00:00:00')
            """)
            connection.executemany(
                "INSERT INTO choices VALUES (?, 8, ?, ?, ?)",
                [(order + 20, f"선택지 {order}", int(order == 3), order) for order in range(1, 5)],
            )
            connection.execute("INSERT INTO question_references VALUES (7, 8, 1, 1, 2, 3, 1)")

    def assert_migrates_with_data_intact(self, version):
        self.create_legacy_database(version)
        with closing(sqlite3.connect(self.path)) as connection:
            original = migrate_schema.read_existing_data(connection)
        self.assertTrue(migrate_schema.migrate_schema(self.path))
        with closing(sqlite3.connect(self.path)) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone(), (2,))
            self.assertEqual(connection.execute(
                "SELECT reference_exception_reason FROM questions"
            ).fetchall(), [(None,)])
            self.assertEqual(connection.execute("SELECT * FROM questions").fetchall(),
                             [original["questions"][0] + (None,)])
            for table in ("bible_books", "bible_chapters", "choices", "question_references"):
                self.assertEqual(
                    connection.execute(f"SELECT * FROM {table} ORDER BY 1, 2").fetchall(),
                    original[table],
                )
            init_database.verify_integrity(connection)

    def test_upgrades_version_zero(self):
        self.assert_migrates_with_data_intact(0)

    def test_upgrades_version_one(self):
        self.assert_migrates_with_data_intact(1)

    def test_already_current_database_is_unchanged(self):
        self.create_legacy_database()
        self.assertTrue(migrate_schema.migrate_schema(self.path))
        before = self.path.read_bytes()
        self.assertFalse(migrate_schema.migrate_schema(self.path))
        self.assertEqual(self.path.read_bytes(), before)

    def test_version_one_preserves_committed_legacy_schema(self):
        snapshot = migrate_schema.V1_SCHEMA.read_text(encoding="utf-8")
        version_statement = "\nPRAGMA user_version = 1;\n"
        self.assertTrue(snapshot.endswith(version_statement))
        original = snapshot.removesuffix(version_statement)
        # git show 779ed5a:database/schema.sql의 SHA-256을 고정해 Git 없이도 검증합니다.
        self.assertEqual(
            hashlib.sha256(original.encode("utf-8")).hexdigest(),
            "29740f5b3386b6aeb870039f009ac3d0a54b74c6089f16848743c6a93d045172",
        )
        with closing(sqlite3.connect(":memory:")) as connection:
            connection.executescript(snapshot)
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone(), (1,))

    def test_initialization_schema_matches_latest_version_snapshot(self):
        latest_version = init_database.SCHEMA_VERSION
        snapshot = migrate_schema.VERSION_SCHEMAS / f"schema_v{latest_version}.sql"
        self.assertTrue(init_database.initialize_database(self.path))
        with closing(sqlite3.connect(self.path)) as fresh, closing(sqlite3.connect(":memory:")) as expected:
            expected.executescript(snapshot.read_text(encoding="utf-8"))
            self.assertEqual(expected.execute("PRAGMA user_version").fetchone(), (latest_version,))
            self.assertEqual(fresh.execute("PRAGMA user_version").fetchone(), (latest_version,))
            self.assertEqual(migrate_schema.schema_signature(fresh),
                             migrate_schema.schema_signature(expected))

    def test_version_two_snapshot_has_same_definitions_and_constraints_as_migrated(self):
        self.create_legacy_database()
        migrate_schema.migrate_schema(self.path)
        fresh = self.path.with_name("fresh.db")
        with closing(sqlite3.connect(self.path)) as migrated, closing(sqlite3.connect(fresh)) as new:
            new.executescript(migrate_schema.V2_SCHEMA.read_text(encoding="utf-8"))
            self.assertEqual(migrate_schema.schema_signature(migrated),
                             migrate_schema.schema_signature(new))
            self.assertEqual(new.execute("PRAGMA user_version").fetchone(), (2,))

        for path in (self.path, fresh):
            with self.subTest(path=path), closing(sqlite3.connect(path)) as connection, connection:
                connection.execute("INSERT INTO questions (id, question) VALUES (99, '신규 문제')")
                for invalid in ("", " \t\n", "\u00a0\u3000"):
                    with self.assertRaises(sqlite3.IntegrityError):
                        connection.execute(
                            "UPDATE questions SET reference_exception_reason = ? WHERE id = 99",
                            (invalid,),
                        )
                for valid in (" 예외 사유 ", None):
                    connection.execute(
                        "UPDATE questions SET reference_exception_reason = ? WHERE id = 99",
                        (valid,),
                    )
                    self.assertEqual(connection.execute(
                        "SELECT reference_exception_reason FROM questions WHERE id = 99"
                    ).fetchone(), (valid,))

    def test_rejects_unexpected_schema_objects_and_definitions(self):
        for statement, object_name in (
            ("ALTER TABLE questions ADD COLUMN unexpected TEXT", "questions"),
            ("DROP TRIGGER question_references_check_verse_end_update",
             "question_references_check_verse_end_update"),
            ("DROP INDEX choices_one_correct_per_question", "choices_one_correct_per_question"),
            ("CREATE INDEX extra_index ON questions (question)", "extra_index"),
        ):
            with self.subTest(object_name=object_name):
                self.create_legacy_database()
                with closing(sqlite3.connect(self.path)) as connection, connection:
                    connection.execute(statement)
                before = self.path.read_bytes()
                with self.assertRaisesRegex(RuntimeError, object_name):
                    migrate_schema.migrate_schema(self.path)
                self.assertEqual(self.path.read_bytes(), before)
                self.path.unlink()

    def test_version_two_label_without_version_two_structure_is_rejected(self):
        self.create_legacy_database(version=2)
        original = self.path.read_bytes()
        with self.assertRaisesRegex(RuntimeError, "questions"):
            migrate_schema.migrate_schema(self.path)
        self.assertEqual(self.path.read_bytes(), original)

    def test_unsupported_version_is_rejected(self):
        self.create_legacy_database(version=3)
        original = self.path.read_bytes()
        with self.assertRaisesRegex(RuntimeError, "지원하지 않는 스키마 버전"):
            migrate_schema.migrate_schema(self.path)
        self.assertEqual(self.path.read_bytes(), original)

    def test_missing_database_is_not_created(self):
        with self.assertRaises(FileNotFoundError):
            migrate_schema.migrate_schema(self.path)
        self.assertFalse(self.path.exists())

    def test_failure_after_ddl_and_version_update_rolls_back_both(self):
        self.create_legacy_database()
        before = self.path.read_bytes()
        original_verify = migrate_schema.verify_integrity

        def check(connection):
            if connection.execute("PRAGMA user_version").fetchone() == (2,):
                self.assertEqual(connection.execute(
                    "SELECT reference_exception_reason FROM questions"
                ).fetchone(), (None,))
                raise RuntimeError("test failure after DDL")
            original_verify(connection)

        with patch.object(migrate_schema, "verify_integrity", side_effect=check):
            with self.assertRaisesRegex(RuntimeError, "test failure after DDL"):
                migrate_schema.migrate_schema(self.path)
        self.assertEqual(self.path.read_bytes(), before)
        with closing(sqlite3.connect(self.path)) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone(), (0,))
            columns = [row[1] for row in connection.execute("PRAGMA table_info(questions)")]
            self.assertNotIn("reference_exception_reason", columns)
