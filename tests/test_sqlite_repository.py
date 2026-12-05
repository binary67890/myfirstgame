import shutil
import sqlite3
import subprocess
import sys
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

import quiz_repository
from quiz_repository import QuizRepository
from scripts.init_database import initialize_database


class QuizRepositoryTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.database = self.root / "data" / "quiz.db"
        self.assertTrue(initialize_database(self.database))
        self.repository = QuizRepository(self.database)
        self.choices = ["첫째", "둘째", "셋째", "넷째"]

    def add_question(self, **overrides):
        values = {"question": "테스트 문제", "choices": self.choices, "answer_number": 2}
        values.update(overrides)
        return self.repository.add_question(**values)

    def test_add_and_get_preserve_text_and_default_to_draft(self):
        choices = ["첫째", " 둘째's ", "셋째", "넷째"]
        question_id = self.add_question(
            question=" 테스트 문제? ", choices=choices, difficulty="중급",
            hint=" 힌트 ", explanation=" 해설 ",
        )
        self.assertEqual(self.repository.get_question(question_id), {
            "id": question_id,
            "question": " 테스트 문제? ",
            "choices": choices,
            "answer_number": 2,
            "answer": " 둘째's ",
            "difficulty": "중급",
            "hint": " 힌트 ",
            "explanation": " 해설 ",
            "review_status": "draft",
        })

    def test_automatic_and_explicit_ids_and_missing_question(self):
        first = self.add_question()
        manual = self.add_question(question_id=42)
        following = self.add_question()
        self.assertIs(type(first), int)
        self.assertEqual(manual, 42)
        self.assertGreater(following, manual)
        self.assertIsNone(self.repository.get_question(999))

    def test_id_conflict_preserves_original_question_and_choices(self):
        question_id = self.add_question(question_id=42)
        original = self.database.read_bytes()
        with self.assertRaises(sqlite3.IntegrityError):
            self.add_question(question_id=question_id, question="다른 문제", answer_number=4)
        self.assertEqual(self.database.read_bytes(), original)
        self.assertEqual(self.repository.get_question(question_id)["question"], "테스트 문제")

    def test_lists_all_questions_in_id_order_with_nullable_fields(self):
        self.assertEqual(self.repository.list_questions(), [])
        self.add_question(question_id=9)
        self.add_question(question_id=3)
        items = self.repository.list_questions()
        self.assertEqual([item["id"] for item in items], [3, 9])
        for field in ("difficulty", "hint", "explanation"):
            self.assertIsNone(items[0][field])

    def test_choices_and_answer_follow_display_order(self):
        with closing(self.repository._connect()) as connection, connection:
            cursor = connection.execute("INSERT INTO questions (question) VALUES (?)", ("문제",))
            question_id = cursor.lastrowid
            connection.executemany(
                "INSERT INTO choices (question_id, choice_text, is_correct, display_order)"
                " VALUES (?, ?, ?, ?)",
                [(question_id, self.choices[order - 1], int(order == 3), order)
                 for order in (4, 2, 1, 3)],
            )
        result = self.repository.get_question(question_id)
        self.assertEqual(result["choices"], self.choices)
        self.assertEqual((result["answer_number"], result["answer"]), (3, "셋째"))

    def test_published_list_excludes_draft_and_reviewed_without_writes(self):
        draft_id = self.add_question()
        reviewed_id = self.add_question()
        published_id = self.add_question()
        with closing(self.repository._connect()) as connection, connection:
            connection.executemany(
                "UPDATE questions SET review_status = ? WHERE id = ?",
                [("reviewed", reviewed_id), ("published", published_id)],
            )
        original = self.database.read_bytes()
        self.assertEqual(
            [item["id"] for item in self.repository.list_published_questions()], [published_id]
        )
        self.assertEqual(
            [item["id"] for item in self.repository.list_questions()],
            [draft_id, reviewed_id, published_id],
        )
        self.assertEqual(self.repository.get_question(reviewed_id)["review_status"], "reviewed")
        self.assertEqual(self.database.read_bytes(), original)

    def test_published_list_excludes_incomplete_questions(self):
        valid = self.add_question()
        too_few = self.add_question()
        no_answer = self.add_question()
        multiple_answers = self.add_question()
        with closing(self.repository._connect()) as connection, connection:
            cursor = connection.execute("INSERT INTO questions (question) VALUES ('선택지 없음')")
            no_choices = cursor.lastrowid
            connection.execute("UPDATE questions SET review_status = 'published'")
            connection.execute(
                "DELETE FROM choices WHERE question_id = ? AND display_order = 4", (too_few,)
            )
            connection.execute("UPDATE choices SET is_correct = 0 WHERE question_id = ?", (no_answer,))
            # 테스트 DB에서만 인덱스를 제거해 비정상적으로 정답이 2개인 상태를 재현합니다.
            connection.execute("DROP INDEX choices_one_correct_per_question")
            connection.execute(
                "UPDATE choices SET is_correct = 1 WHERE question_id = ? AND display_order = 1",
                (multiple_answers,),
            )
        self.assertEqual(
            [item["id"] for item in self.repository.list_published_questions()], [valid]
        )
        self.assertEqual(self.repository.get_question(no_choices)["choices"], [])
        self.assertIsNone(self.repository.get_question(no_answer)["answer_number"])
        self.assertIsNone(self.repository.get_question(multiple_answers)["answer"])

    def test_rejects_incorrect_choice_count_and_container(self):
        for choices in ([], self.choices[:3], self.choices + ["다섯째"], "1234"):
            with self.subTest(choices=choices), self.assertRaises(ValueError):
                self.add_question(choices=choices)
        self.assertEqual(self.repository.list_questions(), [])

    def test_rejects_duplicate_blank_and_non_text_choices(self):
        for choice in ("첫째", "", "\u3000\t", 4, False):
            with self.subTest(choice=choice), self.assertRaises(ValueError):
                self.add_question(choices=[*self.choices[:3], choice])
        self.assertEqual(self.repository.list_questions(), [])

    def test_rejects_choices_differing_only_in_outer_whitespace_without_writes(self):
        choices = ["첫째", "둘째", "셋째", " \t첫째 "]
        with self.assertRaisesRegex(ValueError, "선택지는 서로 달라야 합니다"):
            self.add_question(choices=choices)

        with closing(self.repository._connect(read_only=True)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM questions").fetchone()[0], 0)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM choices").fetchone()[0], 0)

    def test_rejects_out_of_range_and_non_integer_answer_numbers(self):
        for answer_number in (0, 5, True, False, "2", 2.0, None, [1, 2]):
            with self.subTest(answer_number=answer_number), self.assertRaises(ValueError):
                self.add_question(answer_number=answer_number)
        self.assertEqual(self.repository.list_questions(), [])

    def test_validates_question_id_and_optional_text_types(self):
        for field, value in (
            ("question", " \n"), ("question", 3), ("question_id", True),
            ("question_id", "2"), ("question_id", 2**63),
            ("hint", False), ("explanation", ["해설"]),
        ):
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                self.add_question(**{field: value})
        with self.assertRaises(ValueError):
            self.repository.get_question(True)
        self.assertEqual(self.repository.list_questions(), [])

    def test_validates_difficulty(self):
        for difficulty in ("초급", "중급", "고급", None):
            with self.subTest(difficulty=difficulty):
                question_id = self.add_question(difficulty=difficulty)
                self.assertEqual(self.repository.get_question(question_id)["difficulty"], difficulty)
        for difficulty in ("쉬움", " 초급 ", "", 1, True):
            with self.subTest(difficulty=difficulty), self.assertRaises(ValueError):
                self.add_question(difficulty=difficulty)
        self.assertEqual(len(self.repository.list_questions()), 4)

    def test_sql_failure_on_third_choice_rolls_back_question_and_prior_choices(self):
        existing_id = self.add_question()
        with closing(self.repository._connect()) as connection, connection:
            connection.execute("""
                CREATE TRIGGER test_fail_third_choice
                BEFORE INSERT ON choices
                WHEN NEW.display_order = 3
                BEGIN
                    SELECT RAISE(ABORT, 'test failure on third choice');
                END
            """)

        with self.assertRaisesRegex(sqlite3.IntegrityError, "test failure on third choice"):
            self.add_question(question_id=42)

        self.assertEqual([item["id"] for item in self.repository.list_questions()], [existing_id])
        with closing(self.repository._connect(read_only=True)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM choices").fetchone()[0], 4)

    def test_foreign_keys_are_enabled_on_read_and_write_connections(self):
        for read_only in (True, False):
            with self.subTest(read_only=read_only):
                with closing(self.repository._connect(read_only=read_only)) as connection:
                    self.assertEqual(connection.execute("PRAGMA foreign_keys").fetchone()[0], 1)

    def test_missing_database_is_not_created_by_reads_or_writes(self):
        missing = self.root / "missing.db"
        repository = QuizRepository(missing)
        with self.assertRaises(sqlite3.OperationalError):
            repository.list_questions()
        with self.assertRaises(sqlite3.OperationalError):
            repository.add_question("문제", self.choices, 1)
        self.assertFalse(missing.exists())

    def test_default_and_relative_paths_work_from_different_working_directory(self):
        shutil.copyfile(quiz_repository.__file__, self.root / "quiz_repository.py")
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        special_path = self.root / "data" / "quiz #1%.db"
        self.assertTrue(initialize_database(special_path))
        self.add_question(question_id=42)
        QuizRepository(special_path).add_question("별도 문제", self.choices, 3, question_id=7)
        script = self.root / "check_paths.py"
        script.write_text(
            "from quiz_repository import QuizRepository\n"
            "assert QuizRepository().get_question(42)['answer_number'] == 2\n"
            "assert QuizRepository('data/quiz #1%.db').get_question(7)['answer_number'] == 3\n",
            encoding="utf-8",
        )
        result = subprocess.run(
            [sys.executable, str(script)], cwd=elsewhere, capture_output=True, text=True, timeout=10
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(list(elsewhere.iterdir()), [])
