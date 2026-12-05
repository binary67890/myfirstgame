import json
import shutil
import sqlite3
import subprocess
import sys
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import quiz_repository
from quiz_repository import QuizRepository
from scripts.init_database import initialize_database
from scripts.migrate_state import DEFAULT_SOURCE, MigrationError, MigrationResult, migrate_state


def question(question_id=2, **overrides):
    item = {
        "id": question_id,
        "question": " 테스트 문제 ",
        "choices": [" 첫째 ", "둘째", "셋째", "넷째"],
        "answer_number": 1,
        "answer": " 첫째 ",
        "hint": " 힌트 ",
    }
    item.update(overrides)
    return item


class MigrateStateTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source = self.root / "state.json"
        self.database = self.root / "data" / "quiz.db"
        self.assertTrue(initialize_database(self.database))
        self.repository = QuizRepository(self.database)

    def write_source(self, data):
        self.source.write_text(json.dumps(data), encoding="utf-8")

    def migrate(self):
        return migrate_state(self.source, self.database)

    def assert_counts(self, questions, choices):
        with closing(self.repository._connect(read_only=True)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM questions").fetchone()[0], questions)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM choices").fetchone()[0], choices)

    def assert_rejected_before_connection(self, message):
        before = self.database.read_bytes()
        with patch.object(QuizRepository, "_connect") as connect:
            with self.assertRaisesRegex(MigrationError, message):
                self.migrate()
        connect.assert_not_called()
        self.assertEqual(self.database.read_bytes(), before)

    def test_migrates_all_project_questions_from_a_temporary_json_copy(self):
        shutil.copyfile(DEFAULT_SOURCE, self.source)
        original = self.source.read_bytes()
        expected = sorted(json.loads(original)["quizzes"], key=lambda item: item["id"])
        self.assertEqual(self.migrate(), MigrationResult(11, 0, 0))
        self.assert_counts(11, 44)
        self.assertEqual(self.source.read_bytes(), original)

        saved = self.repository.list_questions()
        self.assertEqual(saved, [
            dict(item, difficulty=None, explanation=None, review_status="draft")
            for item in expected
        ])
        with closing(self.repository._connect(read_only=True)) as connection:
            for created, updated in connection.execute("SELECT created_at, updated_at FROM questions"):
                self.assertTrue(created)
                self.assertEqual(created, updated)

    def test_list_source_and_repeated_run_preserve_original_strings(self):
        item = question()
        self.write_source([item])
        self.assertEqual(self.migrate(), MigrationResult(1, 0, 0))
        before = self.database.read_bytes()
        self.assertEqual(self.migrate(), MigrationResult(0, 1, 0))
        self.assertEqual(self.database.read_bytes(), before)
        self.assertEqual(self.repository.get_question(2), dict(
            item, difficulty=None, explanation=None, review_status="draft",
        ))

    def test_identical_existing_question_keeps_metadata_and_timestamps(self):
        self.write_source([question(), question(7)])
        self.repository.add_question(
            " 테스트 문제 ", question()["choices"], 1, question_id=2,
            hint=" 힌트 ", difficulty="고급", explanation="관리자가 추가한 해설",
        )
        with closing(self.repository._connect()) as connection, connection:
            connection.execute(
                "UPDATE questions SET review_status = ?, created_at = ?, updated_at = ? WHERE id = ?",
                ("reviewed", "2025-01-01 00:00:00", "2025-02-01 00:00:00", 2),
            )

        def existing_row():
            with closing(self.repository._connect(read_only=True)) as connection:
                return tuple(connection.execute("SELECT * FROM questions WHERE id = 2").fetchone())

        before = existing_row()
        self.assertEqual(self.migrate(), MigrationResult(1, 1, 0))
        self.assertEqual(existing_row(), before)

    def test_conflict_rolls_back_questions_inserted_before_it(self):
        self.repository.add_question(
            " 테스트 문제 ", question()["choices"], 1, question_id=2, hint=" 힌트 ",
        )
        original = self.database.read_bytes()
        for changes in (
            {"question": "다른 문제"},
            {"hint": None},
            {"choices": [" 첫째 ", "셋째", "둘째", "넷째"]},
            {"choices": [" 첫째 ", "둘째", "셋째", "다른 선택지"]},
            {"answer_number": 2, "answer": "둘째"},
        ):
            with self.subTest(changes=changes):
                self.write_source([question(7), question(**changes)])
                with self.assertRaisesRegex(MigrationError, "ID 2 충돌"):
                    self.migrate()
                self.assertEqual(self.database.read_bytes(), original)
                self.assert_counts(1, 4)

    def test_sql_error_rolls_back_all_rows(self):
        self.write_source([question(), question(7)])
        with closing(self.repository._connect()) as connection, connection:
            connection.execute("""
                CREATE TRIGGER fail_second_question
                BEFORE INSERT ON choices
                WHEN NEW.question_id = 7 AND NEW.display_order = 3
                BEGIN
                    SELECT RAISE(ABORT, 'test insert failure');
                END
            """)
        with self.assertRaisesRegex(sqlite3.IntegrityError, "test insert failure"):
            self.migrate()
        self.assert_counts(0, 0)

    def test_invalid_answers_are_rejected_before_opening_database(self):
        for changes in (
            {"answer_number": True}, {"answer_number": 0}, {"answer_number": 5},
            {"answer_number": "1"}, {"answer_number": 1.0}, {"answer": None},
            {"answer": "첫째"}, {"answer": "둘째"},
        ):
            with self.subTest(changes=changes):
                self.write_source([question(), question(7, **changes)])
                with patch.object(QuizRepository, "_connect") as connect:
                    with self.assertRaisesRegex(MigrationError, "정답"):
                        self.migrate()
                connect.assert_not_called()

    def test_duplicate_ids_and_invalid_types_are_rejected(self):
        for item in (
            question(), question(True), question(None), question("7"), question(2**63),
            question(-(2**63) - 1), question(7, hint=3), question(7, question="\t"),
            question(7, question=3), 7,
        ):
            with self.subTest(item=item):
                self.write_source([question(), item])
                with self.assertRaises(MigrationError):
                    self.migrate()
                self.assert_counts(0, 0)

    def test_blank_duplicate_and_malformed_choices_are_rejected(self):
        for choices in (
            [" 첫째 ", "둘째", "셋째", "　\t"],
            [" 첫째 ", "둘째", "셋째", "첫째"],
            [" 첫째 ", "둘째", "셋째", 4],
            [" 첫째 ", "둘째", "셋째"], None,
        ):
            with self.subTest(choices=choices):
                self.write_source([question(choices=choices)])
                with self.assertRaisesRegex(MigrationError, "선택지"):
                    self.migrate()
                self.assert_counts(0, 0)

    def test_subjective_questions_are_excluded_but_partial_multiple_choice_fails(self):
        subjective = {"id": 7, "question": "주관식 문제", "answer": "답"}
        self.write_source([subjective, question()])
        self.assertEqual(self.migrate(), MigrationResult(1, 0, 1))
        self.assert_counts(1, 4)
        for field in ("choices", "answer_number"):
            with self.subTest(field=field):
                self.write_source([dict(subjective, **{field: None})])
                with self.assertRaises(MigrationError):
                    self.migrate()
                self.assert_counts(1, 4)

    def test_subjective_question_requires_a_valid_id(self):
        self.repository.add_question("기존 문제", question()["choices"], 1, question_id=99)
        subjective = {"question": "주관식 문제", "answer": "답"}
        invalid = ({}, {"id": None}, {"id": True}, {"id": "7"}, {"id": 7.0},
                   {"id": 2**63}, {"id": -(2**63) - 1})
        for fields in invalid:
            with self.subTest(fields=fields):
                self.write_source([question(), dict(subjective, **fields)])
                self.assert_rejected_before_connection("문제 ID는")

    def test_rejects_duplicate_ids_across_question_types(self):
        self.repository.add_question("기존 문제", question()["choices"], 1, question_id=99)
        subjective = {"id": 7, "question": "주관식 문제", "answer": "답"}
        for items in (
            [question(7), question(7)],
            [subjective, dict(subjective, question="다른 주관식 문제")],
            [question(7), subjective],
            [subjective, question(7)],
        ):
            with self.subTest(items=items):
                self.write_source(items)
                self.assert_rejected_before_connection("문제 ID가 중복")

    def test_rejects_duplicate_json_fields_at_any_depth(self):
        self.repository.add_question("기존 문제", question()["choices"], 1, question_id=99)
        quizzes = json.dumps([question()])
        for source, field in (
            ('{"quizzes": [], "quizzes": ' + quizzes + '}', "quizzes"),
            ('[{"id": 7, ' + quizzes[2:], "id"),
            ('{"quizzes": ' + quizzes + ', "extra": {"x": 1, "x": 2}}', "x"),
        ):
            with self.subTest(field=field):
                self.source.write_text(source, encoding="utf-8")
                self.assert_rejected_before_connection(f"JSON 필드명이 중복.*{field}")

    def test_missing_invalid_json_and_invalid_utf8_fail_safely(self):
        with self.assertRaisesRegex(MigrationError, "원본 JSON 파일을 찾을 수 없습니다"):
            self.migrate()
        for content, message in (
            (b"{", "JSON 형식"),
            (b"\xff", "UTF-8"),
            (b"{}", "목록"),
            (b"[NaN]", "허용하지 않는 값"),
        ):
            with self.subTest(content=content):
                self.source.write_bytes(content)
                with self.assertRaisesRegex(MigrationError, message):
                    self.migrate()
        self.write_source([question(hint="\ud800")])
        with self.assertRaisesRegex(MigrationError, "유니코드"):
            self.migrate()
        self.assert_counts(0, 0)

    def test_missing_database_is_not_created(self):
        self.write_source([question()])
        missing = self.root / "missing.db"
        with self.assertRaisesRegex(MigrationError, "대상 DB 파일을 찾을 수 없습니다"):
            migrate_state(self.source, missing)
        self.assertFalse(missing.exists())

    def test_final_verification_rolls_back_silent_changes_to_content_or_status(self):
        self.write_source([question(), question(7)])
        for assignment in ("question = '다른 문제'", "review_status = 'reviewed'"):
            with self.subTest(assignment=assignment):
                with closing(self.repository._connect()) as connection, connection:
                    connection.execute(f"""
                        CREATE TRIGGER alter_new_question
                        AFTER INSERT ON questions WHEN NEW.id = 7
                        BEGIN
                            UPDATE questions SET {assignment} WHERE id = NEW.id;
                        END
                    """)
                with self.assertRaisesRegex(MigrationError, "저장 결과 검증 실패"):
                    self.migrate()
                self.assert_counts(0, 0)
                with closing(self.repository._connect()) as connection, connection:
                    connection.execute("DROP TRIGGER alter_new_question")

    def test_foreign_key_check_failure_rolls_back_new_rows(self):
        self.write_source([question()])
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("PRAGMA foreign_keys = OFF")
            connection.execute("INSERT INTO choices VALUES (1, 999, '고아 선택지', 1, 1)")
        before = self.database.read_bytes()
        with self.assertRaisesRegex(MigrationError, "외래키 무결성 검사"):
            self.migrate()
        self.assertEqual(self.database.read_bytes(), before)
        self.assert_counts(0, 1)

    def test_integrity_check_failure_rolls_back_new_rows(self):
        self.write_source([question()])
        with closing(self.repository._connect()) as connection, connection:
            connection.execute("PRAGMA ignore_check_constraints = ON")
            connection.execute("INSERT INTO questions (id, question) VALUES (999, '')")
        before = self.database.read_bytes()
        with self.assertRaisesRegex(MigrationError, "데이터베이스 무결성 검사"):
            self.migrate()
        self.assertEqual(self.database.read_bytes(), before)
        self.assert_counts(1, 0)

    def test_cli_default_and_custom_paths_from_other_directory(self):
        script = self.root / "scripts" / "migrate_state.py"
        script.parent.mkdir()
        shutil.copyfile(DEFAULT_SOURCE.parent / "scripts" / "migrate_state.py", script)
        shutil.copyfile(quiz_repository.__file__, self.root / "quiz_repository.py")
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        self.write_source([question(), {"id": 8, "question": "주관식", "answer": "답"}])

        def run(*args):
            return subprocess.run(
                [sys.executable, str(script), *args], cwd=elsewhere,
                capture_output=True, encoding="utf-8", timeout=10,
            )

        first = run()
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertIn("신규 등록 1개, 동일 데이터 건너뜀 0개, 이전 제외(주관식) 1개", first.stdout)
        self.assert_counts(1, 4)
        alternate_source = self.root / "alternate.json"
        alternate_source.write_text(json.dumps([question(7)]), encoding="utf-8")
        alternate_db = self.root / "data" / "alternate.db"
        self.assertTrue(initialize_database(alternate_db))
        custom = run("--source", "alternate.json", "--database", "data/alternate.db")
        self.assertEqual(custom.returncode, 0, custom.stderr)
        self.assertEqual(QuizRepository(alternate_db).get_question(7)["answer"], " 첫째 ")
        failed = run("--source", "missing.json")
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn("원본 JSON 파일을 찾을 수 없습니다", failed.stderr)
        self.assertEqual(list(elsewhere.iterdir()), [])
