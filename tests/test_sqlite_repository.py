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
from quiz_repository import QuizRepository, ReferenceInput
from scripts.init_database import initialize_database
from scripts.migrate_state import migrate_state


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

    def add_reviewable_question(self, *, reason="테스트용 예외 사유", **overrides):
        question_id = self.add_question(**{"difficulty": "초급", "explanation": "해설", **overrides})
        with closing(self.repository._connect()) as connection, connection:
            connection.execute(
                "UPDATE questions SET reference_exception_reason = ? WHERE id = ?",
                (reason, question_id),
            )
        return question_id

    def add_test_reference(self, question_id):
        self.seed_reference_data()
        with closing(self.repository._connect()) as connection, connection:
            connection.execute(
                """
                INSERT INTO question_references (question_id, book_id, chapter_number, verse_start, verse_end)
                VALUES (?, 1, 1, 1, 10)
                """,
                (question_id,),
            )

    def seed_reference_data(self):
        with closing(self.repository._connect()) as connection, connection:
            connection.execute(
                "INSERT OR IGNORE INTO bible_books VALUES (1, '테스트 책', '테', '구약', '분류', 1)"
            )
            connection.execute("INSERT OR IGNORE INTO bible_chapters VALUES (1, 1, 10)")

    def edit_fields(self, snapshot, **overrides):
        fields = {name: getattr(snapshot, name) for name in (
            "question", "difficulty", "hint", "explanation", "reference_exception_reason",
        )}
        fields.update(
            choices=[choice.choice_text for choice in snapshot.choices],
            answer_number=next(choice.display_order for choice in snapshot.choices if choice.is_correct),
            references=[ReferenceInput(
                ref.book_id, ref.chapter_number, ref.verse_start, ref.verse_end, bool(ref.is_primary),
            ) for ref in snapshot.references],
        )
        return dict(fields, **overrides)

    def review_data(self, question_id):
        with closing(self.repository._connect(read_only=True)) as connection, connection:
            connection.execute("BEGIN")
            return self.repository._select_question_data(connection, question_id=question_id)[0]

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

    def test_add_question_with_optional_references_and_reason(self):
        self.seed_reference_data()
        for refs, reason, identifier in (
            ((), None, None),
            ((ReferenceInput(1, 1, 1, 10),), None, 40),
            ((ReferenceInput(1, 1, 2, 4, True),), " 사유 ", None),
            ((), " 사유만 ", None),
        ):
            with self.subTest(refs=refs, reason=reason):
                saved_id = self.add_question(
                    question_id=identifier, references=refs, reference_exception_reason=reason,
                )
                if identifier is not None:
                    self.assertEqual(saved_id, identifier)
                snapshot = self.repository.get_review_snapshot(saved_id)
                self.assertEqual(snapshot.review_status, "draft")
                self.assertIsNone(snapshot.difficulty)
                self.assertEqual(snapshot.reference_exception_reason, reason)
                self.assertEqual(self.edit_fields(snapshot)["references"], list(refs))

    def test_add_and_update_reject_invalid_reference_inputs(self):
        self.seed_reference_data()
        question_id = self.add_question()
        original = self.repository.get_review_snapshot(question_id)
        before = self.database.read_bytes()
        for refs, reason, message in (
            (None, None, "목록 또는 튜플"),
            ([(1, 1, 1, 1)], None, "ReferenceInput"),
            ([ReferenceInput(True, 1, 1, 1)], None, "양의 정수"),
            ([ReferenceInput(1, "1", 1, 1)], None, "양의 정수"),
            ([ReferenceInput(1, 1, 0, 1)], None, "양의 정수"),
            ([ReferenceInput(1, 1, 1, 2**63)], None, "양의 정수"),
            ([ReferenceInput(1, 1, 1, 1, 1)], None, "bool"),
            ([ReferenceInput(1, 1, 1, 1), ReferenceInput(1, 1, 1, 1, True)], None, "중복"),
            ([ReferenceInput(1, 1, 1, 1, True), ReferenceInput(1, 1, 2, 2, True)], None, "한 개"),
            ([ReferenceInput(2, 1, 1, 1)], None, "책 또는 장"),
            ([ReferenceInput(1, 2, 1, 1)], None, "책 또는 장"),
            ([ReferenceInput(1, 1, 3, 2)], None, "절 범위"),
            ([ReferenceInput(1, 1, 1, 11)], "예외 사유", "절 범위"),
            ([], "\u3000\t", "예외 사유"),
            ([], True, "예외 사유"),
        ):
            with self.subTest(refs=refs, reason=reason):
                options = {"references": refs, "reference_exception_reason": reason}
                with self.assertRaisesRegex(ValueError, message):
                    self.add_question(**options)
                with self.assertRaisesRegex(ValueError, message):
                    self.repository.update_question(question_id, original, **self.edit_fields(original, **options))
                self.assertEqual(self.database.read_bytes(), before)

    def test_extended_add_rolls_back_problem_and_choices_on_reference_failure(self):
        self.seed_reference_data()
        with closing(self.repository._connect()) as connection, connection:
            connection.execute("""
                CREATE TRIGGER fail_reference_insert BEFORE INSERT ON question_references
                WHEN NEW.verse_start = 2
                BEGIN SELECT RAISE(ABORT, 'reference insert error'); END
            """)
        original = self.database.read_bytes()
        with self.assertRaisesRegex(sqlite3.IntegrityError, "reference insert error"):
            self.add_question(references=[ReferenceInput(1, 1, 1, 1), ReferenceInput(1, 1, 2, 2)])
        self.assertEqual(self.database.read_bytes(), original)

    def test_update_resets_reviewed_and_published_to_draft_and_allows_reapproval(self):
        for status in ("draft", "reviewed", "published"):
            with self.subTest(status=status):
                question_id = self.add_reviewable_question()
                snapshot = self.repository.get_review_snapshot(question_id)
                if status == "reviewed":
                    self.repository.mark_reviewed(question_id, snapshot, review_confirmed=True)
                elif status == "published":
                    self.repository.review_and_publish_question(
                        question_id, snapshot, review_confirmed=True, publish_confirmed=True,
                    )
                    self.assertIn(question_id, [item["id"] for item in self.repository.list_published_questions()])
                before = self.repository.get_review_snapshot(question_id)
                after = self.repository.update_question(
                    question_id, before, **self.edit_fields(before, explanation=" 새 해설 "),
                )
                self.assertEqual(after, before._replace(
                    explanation=" 새 해설 ", review_status="draft", updated_at=after.updated_at,
                ))
                self.assertNotEqual(after.updated_at, before.updated_at)
                self.assertEqual(after, self.repository.get_review_snapshot(question_id))
                self.assertNotIn(question_id, [item["id"] for item in self.repository.list_published_questions()])
                self.repository.review_and_publish_question(
                    question_id, after, review_confirmed=True, publish_confirmed=True,
                )
                self.assertIn(question_id, [item["id"] for item in self.repository.list_published_questions()])

    def test_update_reordered_references_is_noop_without_data_change_sql(self):
        self.seed_reference_data()
        refs = [ReferenceInput(1, 1, 1, 2), ReferenceInput(1, 1, 3, 4, True)]
        identifier = self.add_question(difficulty="초급", explanation="해설", references=refs)
        original = self.repository.get_review_snapshot(identifier)
        self.repository.review_and_publish_question(
            identifier, original, review_confirmed=True, publish_confirmed=True,
        )
        snapshot = self.repository.get_review_snapshot(identifier)
        original_bytes = self.database.read_bytes()
        statements = []
        connection = self.repository._connect()
        connection.set_trace_callback(statements.append)
        with patch.object(self.repository, "_connect", return_value=connection):
            after = self.repository.update_question(
                identifier, snapshot, **self.edit_fields(snapshot, references=refs[::-1]),
            )
        self.assertEqual(after, snapshot)
        self.assertTrue(any(sql == "BEGIN IMMEDIATE" for sql in statements))
        self.assertFalse(any(sql.lstrip().upper().startswith(("UPDATE ", "INSERT ", "DELETE "))
                             for sql in statements))
        self.assertEqual(self.database.read_bytes(), original_bytes)

    def test_update_replaces_only_changed_lists_and_can_clear_optional_values(self):
        self.seed_reference_data()
        refs = [ReferenceInput(1, 1, 1, 2, True), ReferenceInput(1, 1, 3, 4)]
        identifier = self.add_question(
            difficulty="초급", hint="힌트", explanation="해설", references=refs,
            reference_exception_reason="사유",
        )
        initial = self.repository.get_review_snapshot(identifier)
        whitespace = self.repository.update_question(
            identifier, initial, **self.edit_fields(initial, question=" 테스트 문제 "),
        )
        self.assertEqual(whitespace.question, " 테스트 문제 ")
        self.assertEqual(whitespace.choices, initial.choices)
        self.assertEqual(whitespace.references, initial.references)
        choices = list(reversed(self.choices))
        reordered = self.repository.update_question(
            identifier, whitespace, **self.edit_fields(whitespace, choices=choices, answer_number=1),
        )
        self.assertEqual(self.edit_fields(reordered)["choices"], choices)
        self.assertEqual(self.repository.get_question(identifier)["answer"], "넷째")
        self.assertEqual(reordered.references, whitespace.references)
        new_refs = [ReferenceInput(1, 1, 3, 5, True), ReferenceInput(1, 1, 7, 8)]
        changed_refs = self.repository.update_question(
            identifier, reordered, **self.edit_fields(reordered, references=new_refs),
        )
        self.assertEqual(self.edit_fields(changed_refs)["references"], new_refs)
        self.assertEqual(changed_refs.choices, reordered.choices)
        cleared = self.repository.update_question(identifier, changed_refs, **self.edit_fields(
            changed_refs, references=[], reference_exception_reason=None, difficulty=None,
            hint=None, explanation=None,
        ))
        self.assertEqual((cleared.id, cleared.created_at), (initial.id, initial.created_at))
        self.assertEqual(cleared.references, ())
        self.assertEqual(cleared.choices, reordered.choices)
        for field in ("difficulty", "hint", "explanation", "reference_exception_reason"):
            self.assertIsNone(getattr(cleared, field))
        self.assertEqual(cleared, self.repository.get_review_snapshot(identifier))

    def test_update_rejects_wrong_missing_and_stale_requests(self):
        identifier = self.add_question()
        original = self.repository.get_review_snapshot(identifier)
        fields = self.edit_fields(original)
        with self.assertRaises(ValueError):
            self.repository.update_question(identifier + 1, original, **fields)
        with self.assertRaises(ValueError):
            self.repository.update_question(True, original, **fields)
        for field in fields:
            with self.subTest(field=field), self.assertRaises(TypeError):
                self.repository.update_question(identifier, original, **{
                    key: value for key, value in fields.items() if key != field
                })
        updated = self.repository.update_question(identifier, original, **dict(fields, question="수정"))
        with self.assertRaises(quiz_repository.StaleReviewSnapshotError):
            self.repository.update_question(identifier, original, **fields)
        with closing(self.repository._connect()) as connection, connection:
            connection.execute("DELETE FROM questions WHERE id = ?", (identifier,))
        with self.assertRaises(quiz_repository.QuestionNotFoundError):
            self.repository.update_question(identifier, updated, **fields)

    def test_update_on_write_lock_preserves_state(self):
        identifier = self.add_question()
        snapshot = self.repository.get_review_snapshot(identifier)
        before = self.database.read_bytes()
        with closing(self.repository._connect()) as blocker, blocker:
            blocker.execute("BEGIN IMMEDIATE")
            contender = self.repository._connect()
            contender.execute("PRAGMA busy_timeout = 0")
            with patch.object(self.repository, "_connect", return_value=contender):
                with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                    self.repository.update_question(
                        identifier, snapshot, **self.edit_fields(snapshot, question="변경"),
                    )
        self.assertEqual(self.database.read_bytes(), before)

    def test_update_rolls_back_both_lists_and_status_after_sql_failure(self):
        self.seed_reference_data()
        identifier = self.add_question(
            difficulty="초급", explanation="해설", references=[ReferenceInput(1, 1, 1, 1)],
        )
        draft = self.repository.get_review_snapshot(identifier)
        self.repository.review_and_publish_question(
            identifier, draft, review_confirmed=True, publish_confirmed=True,
        )
        snapshot = self.repository.get_review_snapshot(identifier)
        with closing(self.repository._connect()) as connection, connection:
            connection.execute("""
                CREATE TRIGGER fail_edit_reference BEFORE INSERT ON question_references
                WHEN NEW.verse_start = 2
                BEGIN SELECT RAISE(ABORT, 'edit reference error'); END
            """)
        before = self.database.read_bytes()
        with self.assertRaisesRegex(sqlite3.IntegrityError, "edit reference error"):
            self.repository.update_question(identifier, snapshot, **self.edit_fields(
                snapshot, choices=list(reversed(self.choices)), references=[ReferenceInput(1, 1, 2, 2)],
            ))
        self.assertEqual(self.database.read_bytes(), before)
        self.assertEqual(self.repository.get_review_snapshot(identifier), snapshot)

    def test_update_rolls_back_on_row_count_or_saved_data_mismatch(self):
        identifier = self.add_question()
        snapshot = self.repository.get_review_snapshot(identifier)
        for trigger, message in (
            ("BEFORE UPDATE ON questions BEGIN SELECT RAISE(IGNORE); END", "정확히 한 개"),
            ("AFTER UPDATE ON questions BEGIN UPDATE questions SET question = '다른 값' "
             "WHERE id = NEW.id; END", "수정 결과와 다릅니다"),
        ):
            with self.subTest(trigger=trigger):
                with closing(self.repository._connect()) as connection, connection:
                    connection.execute(f"CREATE TRIGGER test_edit {trigger}")
                before = self.database.read_bytes()
                with self.assertRaisesRegex(RuntimeError, message):
                    self.repository.update_question(
                        identifier, snapshot, **self.edit_fields(snapshot, question="변경"),
                    )
                self.assertEqual(self.database.read_bytes(), before)
                with closing(self.repository._connect()) as connection, connection:
                    connection.execute("DROP TRIGGER test_edit")

    def test_legacy_registration_and_migration_work_and_new_editing_requires_v2(self):
        path = self.root / "legacy.db"
        legacy_schema = quiz_repository.ROOT / "database" / "versions" / "schema_v1.sql"
        with closing(sqlite3.connect(path)) as connection:
            connection.executescript(legacy_schema.read_text(encoding="utf-8"))
        repository = QuizRepository(path)
        self.assertEqual(repository.add_question("기존 문제", self.choices, 1, question_id=20), 20)
        self.assertGreater(repository.add_question("자동 ID", self.choices, 2), 20)
        source = self.root / "legacy.json"
        source.write_text(json.dumps([{
            "id": 3, "question": "이전 문제", "choices": self.choices, "answer_number": 1,
            "answer": "첫째", "hint": None,
        }]), encoding="utf-8")
        self.assertEqual(migrate_state(source, path).inserted, 1)
        snapshot = self.repository.get_review_snapshot(self.add_question(question_id=3))
        before = path.read_bytes()
        for options in ({"references": [ReferenceInput(1, 1, 1, 1)]},
                        {"reference_exception_reason": "사유"}):
            with self.subTest(options=options), self.assertRaisesRegex(RuntimeError, "migrate_schema"):
                repository.add_question("새 문제", self.choices, 1, **options)
        with self.assertRaisesRegex(RuntimeError, "migrate_schema"):
            repository.update_question(3, snapshot, **self.edit_fields(snapshot))
        self.assertEqual(path.read_bytes(), before)

    def test_json_reimport_preserves_reference_and_exception_metadata(self):
        self.seed_reference_data()
        identifier = self.add_question(
            references=[ReferenceInput(1, 1, 1, 1)], reference_exception_reason="사유",
        )
        snapshot = self.repository.get_review_snapshot(identifier)
        source = self.root / "reimport.json"
        item = self.repository.get_question(identifier)
        source.write_text(json.dumps([item]), encoding="utf-8")
        before = self.database.read_bytes()
        self.assertEqual(migrate_state(source, self.database).skipped, 1)
        self.assertEqual(self.repository.get_review_snapshot(identifier), snapshot)
        self.assertEqual(self.database.read_bytes(), before)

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
        draft_id = self.add_reviewable_question()
        reviewed_id = self.add_reviewable_question()
        published_id = self.add_reviewable_question()
        with closing(self.repository._connect()) as connection, connection:
            connection.executemany(
                "UPDATE questions SET review_status = ? WHERE id = ?",
                [("reviewed", reviewed_id), ("published", published_id)],
            )
        original = self.database.read_bytes()
        self.assertEqual(
            [item["id"] for item in self.repository.list_published_questions()], [published_id]
        )
        self.assertEqual(self.repository.list_published_questions(),
                         [self.repository.get_question(published_id)])
        self.assertEqual(
            [item["id"] for item in self.repository.list_questions()],
            [draft_id, reviewed_id, published_id],
        )
        self.assertEqual(self.repository.get_question(reviewed_id)["review_status"], "reviewed")
        self.assertEqual(self.database.read_bytes(), original)

    def test_published_list_excludes_incomplete_questions(self):
        valid = self.add_reviewable_question(reason=None)
        self.add_test_reference(valid)
        too_few = self.add_reviewable_question()
        no_answer = self.add_reviewable_question()
        multiple_answers = self.add_reviewable_question()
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

    def test_validate_for_review_accepts_reference_exception_or_both(self):
        for reason, include_reference in ((None, True), ("예외 사유", False), ("예외 사유", True)):
            with self.subTest(reason=reason, include_reference=include_reference):
                question_id = self.add_reviewable_question(reason=reason)
                if include_reference:
                    self.add_test_reference(question_id)
                original = self.database.read_bytes()
                self.assertEqual(self.repository.validate_for_review(question_id),
                                 {"valid": True, "errors": []})
                self.assertEqual(self.database.read_bytes(), original)
                detail = self.review_data(question_id)
                self.assertTrue(detail["created_at"])
                self.assertTrue(detail["updated_at"])
                if include_reference:
                    self.assertEqual(detail["references"][0]["is_primary"], 0)
                    self.assertEqual(detail["references"][0]["last_verse_number"], 10)

    def test_validate_for_review_distinguishes_missing_id_from_invalid_data(self):
        self.assertIsNone(self.repository.validate_for_review(999))
        with self.assertRaises(ValueError):
            self.repository.validate_for_review(True)
        question_id = self.add_question(explanation=" \u3000")
        original = self.database.read_bytes()
        result = self.repository.validate_for_review(question_id)
        self.assertFalse(result["valid"])
        self.assertEqual(len(result["errors"]), 3)
        for field in ("난이도", "정답 해설", "성경 참조 구절"):
            self.assertTrue(any(field in error for error in result["errors"]), result)
        self.assertEqual(self.database.read_bytes(), original)

    def test_review_errors_report_each_required_condition(self):
        question_id = self.add_reviewable_question()
        detail = self.review_data(question_id)
        choices = [dict(row) for row in detail["choices"]]
        for changes, message in (
            ({"question": " \u3000"}, "문제 내용"),
            ({"choices": choices[:3]}, "정확히 4개"),
            ({"choices": [*choices[:3], dict(choices[3], choice_text="\t")]}, "모든 선택지"),
            ({"choices": [*choices[:3], dict(choices[3], choice_text=" 첫째 ")]}, "앞뒤 공백"),
            ({"choices": [*choices[:3], dict(choices[3], display_order=5)]}, "선택지 순서"),
            ({"choices": [dict(row, is_correct=0) for row in choices]}, "정답은 정확히 1개"),
            ({"choices": [dict(row, is_correct=1) for row in choices]}, "정답은 정확히 1개"),
            ({"difficulty": None}, "난이도"),
            ({"difficulty": "기타"}, "난이도"),
            ({"explanation": " \u3000"}, "정답 해설"),
            ({"reference_exception_reason": None}, "성경 참조 구절"),
        ):
            with self.subTest(message=message, changes=changes):
                errors = self.repository._review_errors(dict(detail, **changes))
                self.assertTrue(any(message in error for error in errors), errors)

    def test_review_rejects_any_invalid_reference_even_with_exception_reason(self):
        question_id = self.add_reviewable_question()
        self.add_test_reference(question_id)
        detail = self.review_data(question_id)
        valid = dict(detail["references"][0])
        for changes, message in (
            ({"matched_book_id": None}, "책 또는 장"),
            ({"last_verse_number": None}, "책 또는 장"),
            ({"verse_start": 0}, "절 범위"),
            ({"verse_start": 3, "verse_end": 2}, "절 범위"),
            ({"verse_end": 11}, "절 범위"),
        ):
            with self.subTest(changes=changes):
                invalid = dict(valid, **changes)
                errors = self.repository._review_errors(dict(detail, references=[valid, invalid]))
                self.assertEqual(len(errors), 1)
                self.assertIn(message, errors[0])

        blank_reason = dict(detail, reference_exception_reason=" \u3000")
        self.assertEqual(len(self.repository._review_errors(blank_reason)), 1)
        self.assertIn("참조 예외 사유", self.repository._review_errors(blank_reason)[0])

    def test_published_list_excludes_questions_that_fail_common_validation(self):
        valid = self.add_reviewable_question()
        no_reason_or_reference = self.add_reviewable_question(reason=None)
        blank_explanation = self.add_reviewable_question(explanation=" \u3000")
        no_difficulty = self.add_reviewable_question(difficulty=None)
        duplicate_choice = self.add_reviewable_question()
        with closing(self.repository._connect()) as connection, connection:
            connection.execute("UPDATE questions SET review_status = 'published'")
            connection.execute(
                "UPDATE choices SET choice_text = ? WHERE question_id = ? AND display_order = 4",
                (" 첫째 ", duplicate_choice),
            )
        original = self.database.read_bytes()
        self.assertEqual([item["id"] for item in self.repository.list_published_questions()], [valid])
        for identifier in (no_reason_or_reference, blank_explanation, no_difficulty, duplicate_choice):
            self.assertFalse(self.repository.validate_for_review(identifier)["valid"])
            self.assertEqual(self.repository.get_question(identifier)["review_status"], "published")
        self.assertEqual(self.database.read_bytes(), original)

    def test_validation_and_published_list_propagate_database_errors(self):
        with self.assertRaises(sqlite3.OperationalError):
            QuizRepository(self.root / "missing.db").validate_for_review(1)
        old_path = self.root / "legacy.db"
        legacy_schema = quiz_repository.ROOT / "database" / "versions" / "schema_v1.sql"
        with closing(sqlite3.connect(old_path)) as connection:
            connection.executescript(legacy_schema.read_text(encoding="utf-8"))
        repository = QuizRepository(old_path)
        question_id = repository.add_question("기존 문제", self.choices, 2)
        self.assertEqual(repository.get_question(question_id)["answer"], "둘째")
        for operation in (repository.list_published_questions,
                          lambda: repository.validate_for_review(question_id)):
            with self.assertRaisesRegex(sqlite3.OperationalError, "reference_exception_reason"):
                operation()

    def test_review_snapshot_is_complete_immutable_and_independent(self):
        question_id = self.add_reviewable_question(hint="힌트")
        self.add_test_reference(question_id)
        original = self.database.read_bytes()
        snapshot = self.repository.get_review_snapshot(question_id)
        self.assertEqual(snapshot, self.repository.get_review_snapshot(question_id))
        self.assertEqual(self.database.read_bytes(), original)
        self.assertEqual((snapshot.id, snapshot.question, snapshot.difficulty, snapshot.hint,
                          snapshot.explanation, snapshot.review_status),
                         (question_id, "테스트 문제", "초급", "힌트", "해설", "draft"))
        self.assertTrue(snapshot.created_at)
        self.assertTrue(snapshot.updated_at)
        self.assertEqual(snapshot.reference_exception_reason, "테스트용 예외 사유")
        self.assertEqual(
            [(row.choice_text, row.display_order, row.is_correct) for row in snapshot.choices],
            [("첫째", 1, 0), ("둘째", 2, 1), ("셋째", 3, 0), ("넷째", 4, 0)],
        )
        reference, = snapshot.references
        self.assertEqual(
            (reference.book_id, reference.chapter_number, reference.verse_start, reference.verse_end,
             reference.is_primary, reference.book_name, reference.last_verse_number, reference.valid),
            (1, 1, 1, 10, 0, "테스트 책", 10, True),
        )
        for item, field in ((snapshot, "question"), (snapshot.choices[0], "choice_text"),
                            (reference, "book_name")):
            with self.subTest(field=field), self.assertRaises(AttributeError):
                setattr(item, field, "변경")
        with closing(self.repository._connect()) as connection, connection:
            connection.execute("UPDATE questions SET question = '변경된 문제' WHERE id = ?", (question_id,))
        self.assertEqual(snapshot.question, "테스트 문제")
        self.assertEqual(self.repository.get_review_snapshot(question_id).question, "변경된 문제")

    def test_all_allowed_transitions_preserve_content_and_update_public_list(self):
        question_id = self.add_reviewable_question()
        self.add_test_reference(question_id)
        for method, target, confirmations in (
            (self.repository.mark_reviewed, "reviewed", {"review_confirmed": True}),
            (self.repository.publish_question, "published", {"publish_confirmed": True}),
            (self.repository.unpublish_question, "reviewed", {}),
            (self.repository.cancel_review, "draft", {}),
            (self.repository.review_and_publish_question, "published",
             {"review_confirmed": True, "publish_confirmed": True}),
        ):
            with self.subTest(method=method.__name__):
                before = self.repository.get_review_snapshot(question_id)
                self.assertIsNone(method(question_id, before, **confirmations))
                after = self.repository.get_review_snapshot(question_id)
                self.assertNotEqual(after.updated_at, before.updated_at)
                self.assertEqual(after, before._replace(review_status=target, updated_at=after.updated_at))
                expected = [question_id] if target == "published" else []
                self.assertEqual([item["id"] for item in self.repository.list_published_questions()], expected)

    def test_invalid_and_same_state_transitions_leave_database_unchanged(self):
        question_id = self.add_reviewable_question()
        snapshot = self.repository.get_review_snapshot(question_id)
        before = self.database.read_bytes()
        for method, confirmations in (
            (self.repository.publish_question, {"publish_confirmed": True}),
            (self.repository.cancel_review, {}),
            (self.repository.unpublish_question, {}),
        ):
            with self.subTest(method=method.__name__), self.assertRaises(
                quiz_repository.InvalidReviewTransitionError
            ):
                method(question_id, snapshot, **confirmations)
        self.assertEqual(self.database.read_bytes(), before)
        self.repository.mark_reviewed(question_id, snapshot, review_confirmed=True)
        reviewed = self.repository.get_review_snapshot(question_id)
        before = self.database.read_bytes()
        with self.assertRaises(quiz_repository.InvalidReviewTransitionError):
            self.repository.mark_reviewed(question_id, reviewed, review_confirmed=True)
        self.assertEqual(self.database.read_bytes(), before)

    def test_confirmation_requires_actual_true_for_each_requested_action(self):
        question_id = self.add_reviewable_question()
        draft = self.repository.get_review_snapshot(question_id)
        cases = (
            (self.repository.mark_reviewed, {}, "검토"),
            (self.repository.review_and_publish_question, {"review_confirmed": True}, "공개"),
            (self.repository.review_and_publish_question, {"publish_confirmed": True}, "검토"),
        )
        for operation, arguments, message in cases:
            with self.subTest(arguments=arguments), self.assertRaisesRegex(
                quiz_repository.ReviewConfirmationError, message
            ):
                operation(question_id, draft, **arguments)
        for invalid in (False, 1, "True", None):
            with self.subTest(invalid=invalid):
                with self.assertRaisesRegex(quiz_repository.ReviewConfirmationError, "검토"):
                    self.repository.mark_reviewed(question_id, draft, review_confirmed=invalid)
                with self.assertRaisesRegex(quiz_repository.ReviewConfirmationError, "공개"):
                    self.repository.review_and_publish_question(
                        question_id, draft, review_confirmed=True, publish_confirmed=invalid,
                    )
        self.assertEqual(self.repository.get_review_snapshot(question_id), draft)
        self.repository.mark_reviewed(question_id, draft, review_confirmed=True)
        reviewed = self.repository.get_review_snapshot(question_id)
        for arguments in ({}, {"publish_confirmed": False}, {"publish_confirmed": 1}):
            with self.subTest(arguments=arguments), self.assertRaisesRegex(
                quiz_repository.ReviewConfirmationError, "공개"
            ):
                self.repository.publish_question(question_id, reviewed, **arguments)
        self.assertEqual(self.repository.get_review_snapshot(question_id), reviewed)

    def test_snapshot_and_transition_handle_invalid_and_missing_ids(self):
        question_id = self.add_reviewable_question()
        snapshot = self.repository.get_review_snapshot(question_id)
        for invalid in (True, "1", 2**63):
            with self.subTest(invalid=invalid):
                with self.assertRaises(ValueError):
                    self.repository.get_review_snapshot(invalid)
                with self.assertRaises(ValueError):
                    self.repository.mark_reviewed(invalid, snapshot, review_confirmed=True)
        for invalid in (None, tuple(snapshot), snapshot._replace(id=999)):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "스냅샷"):
                self.repository.mark_reviewed(question_id, invalid, review_confirmed=True)
        with closing(self.repository._connect()) as connection, connection:
            connection.execute("DELETE FROM questions WHERE id = ?", (question_id,))
        self.assertIsNone(self.repository.get_review_snapshot(question_id))
        with self.assertRaises(quiz_repository.QuestionNotFoundError):
            self.repository.mark_reviewed(question_id, snapshot, review_confirmed=True)

    def test_transition_rejects_stale_content_without_relying_on_timestamp(self):
        question_id = self.add_reviewable_question()
        self.add_test_reference(question_id)
        for statements in (
            ("UPDATE questions SET question = '개정 문제'",),
            ("UPDATE choices SET choice_text = '개정 선택지' WHERE display_order = 4",),
            ("UPDATE choices SET is_correct = 0 WHERE is_correct = 1",
             "UPDATE choices SET is_correct = 1 WHERE display_order = 3"),
            ("UPDATE question_references SET verse_end = 9, is_primary = 1",),
            ("UPDATE questions SET reference_exception_reason = '개정 사유'",),
            ("UPDATE bible_chapters SET last_verse_number = 11",),
            ("UPDATE bible_books SET name = '개정 책 이름'",),
            ("UPDATE questions SET review_status = 'reviewed'",),
        ):
            with self.subTest(statements=statements):
                snapshot = self.repository.get_review_snapshot(question_id)
                with closing(self.repository._connect()) as connection, connection:
                    for sql in statements:
                        connection.execute(sql)
                current = self.repository.get_review_snapshot(question_id)
                self.assertEqual(snapshot.updated_at, current.updated_at)
                before = self.database.read_bytes()
                with self.assertRaises(quiz_repository.StaleReviewSnapshotError):
                    self.repository.mark_reviewed(question_id, snapshot, review_confirmed=True)
                self.assertEqual(self.database.read_bytes(), before)

    def test_incomplete_questions_cannot_be_approved_but_can_be_withdrawn(self):
        question_id = self.add_question()
        draft = self.repository.get_review_snapshot(question_id)
        for operation, arguments in (
            (self.repository.mark_reviewed, {"review_confirmed": True}),
            (self.repository.review_and_publish_question,
             {"review_confirmed": True, "publish_confirmed": True}),
        ):
            with self.subTest(operation=operation.__name__), self.assertRaises(
                quiz_repository.ReviewValidationError
            ) as caught:
                operation(question_id, draft, **arguments)
            expected = self.repository.validate_for_review(question_id)["errors"]
            self.assertEqual(caught.exception.errors, tuple(expected))
            self.assertEqual(self.repository.get_review_snapshot(question_id), draft)
        with closing(self.repository._connect()) as connection, connection:
            connection.execute("UPDATE questions SET review_status = 'published' WHERE id = ?", (question_id,))
        published = self.repository.get_review_snapshot(question_id)
        self.repository.unpublish_question(question_id, published)
        reviewed = self.repository.get_review_snapshot(question_id)
        self.assertEqual(reviewed.review_status, "reviewed")
        with self.assertRaises(quiz_repository.ReviewValidationError):
            self.repository.publish_question(question_id, reviewed, publish_confirmed=True)
        self.assertEqual(self.repository.get_review_snapshot(question_id), reviewed)
        self.repository.cancel_review(question_id, reviewed)
        self.assertEqual(self.repository.get_review_snapshot(question_id).review_status, "draft")

    def test_transition_surfaces_another_connections_write_lock(self):
        question_id = self.add_reviewable_question()
        snapshot = self.repository.get_review_snapshot(question_id)
        original = self.database.read_bytes()
        with closing(self.repository._connect()) as blocker, blocker:
            blocker.execute("BEGIN IMMEDIATE")
            contender = self.repository._connect()
            contender.execute("PRAGMA busy_timeout = 0")
            with patch.object(self.repository, "_connect", return_value=contender):
                with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                    self.repository.mark_reviewed(question_id, snapshot, review_confirmed=True)
        self.assertEqual(self.database.read_bytes(), original)
        self.assertEqual(self.repository.get_review_snapshot(question_id), snapshot)
        self.repository.mark_reviewed(question_id, snapshot, review_confirmed=True)

    def test_transition_rolls_back_after_update_trigger_failure(self):
        question_id = self.add_reviewable_question()
        snapshot = self.repository.get_review_snapshot(question_id)
        with closing(self.repository._connect()) as connection, connection:
            connection.execute("""
                CREATE TRIGGER test_fail_status_update
                AFTER UPDATE OF review_status ON questions
                BEGIN
                    SELECT RAISE(FAIL, 'test error after update');
                END
            """)
        original = self.database.read_bytes()
        with self.assertRaisesRegex(sqlite3.IntegrityError, "test error after update"):
            self.repository.mark_reviewed(question_id, snapshot, review_confirmed=True)
        self.assertEqual(self.database.read_bytes(), original)
        self.assertEqual(self.repository.get_review_snapshot(question_id), snapshot)

    def test_transition_rejects_update_that_changes_no_rows(self):
        question_id = self.add_reviewable_question()
        snapshot = self.repository.get_review_snapshot(question_id)
        with closing(self.repository._connect()) as connection, connection:
            connection.execute("""
                CREATE TRIGGER test_ignore_status_update
                BEFORE UPDATE OF review_status ON questions
                BEGIN
                    SELECT RAISE(IGNORE);
                END
            """)
        original = self.database.read_bytes()
        with self.assertRaisesRegex(RuntimeError, "정확히 한 개"):
            self.repository.mark_reviewed(question_id, snapshot, review_confirmed=True)
        self.assertEqual(self.database.read_bytes(), original)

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
