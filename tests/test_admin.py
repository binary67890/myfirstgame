import os
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from streamlit.testing.v1 import AppTest

from quiz_repository import QuizRepository, ReferenceInput
from scripts.init_database import initialize_database


ROOT = Path(__file__).resolve().parents[1]


class AdminAppTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.database = Path(temporary.name) / "admin.db"
        self.assertTrue(initialize_database(self.database))
        self.repository = QuizRepository(self.database)
        env_patch = patch.dict(os.environ, {"QUIZ_ADMIN_PASSWORD": "테스트 비밀번호"})
        env_patch.start()
        self.addCleanup(env_patch.stop)
        init = QuizRepository.__init__
        repository_patch = patch.object(
            QuizRepository, "__init__", autospec=True,
            side_effect=lambda repository: init(repository, self.database),
        )
        self.connect_repository = repository_patch.start()
        self.addCleanup(repository_patch.stop)
        self.app = AppTest.from_file(str(ROOT / "admin.py"))

    def click(self, key):
        self.app.button(key=key).click().run()
        self.assertFalse(self.app.exception)

    def login(self, password="테스트 비밀번호"):
        self.app.run()
        self.app.text_input(key="admin_password").set_value(password)
        self.click("login_submit")

    def add_question(self, **overrides):
        values = {
            "question": "테스트 문제", "choices": ["첫째", "둘째", "셋째", "넷째"], "answer_number": 2,
        }
        return self.repository.add_question(**dict(values, **overrides))

    def open_review(self):
        self.app.radio(key="edit_mode").set_value("검토 및 공개").run()
        self.assertFalse(self.app.exception)

    def checkbox(self, prefix):
        return next(widget for widget in self.app.checkbox if widget.key.startswith(prefix + "_"))

    def test_missing_password_disables_access_without_reading_database(self):
        os.environ.pop("QUIZ_ADMIN_PASSWORD")
        self.app.run()
        self.assertIn("비밀번호가 설정되지 않았습니다", self.app.error[0].value)
        self.assertEqual(len(self.app.metric), 0)
        self.assertEqual(len(self.app.text_input), 0)
        self.connect_repository.assert_not_called()

    def test_wrong_password_login_logout_and_separate_sessions(self):
        self.login("틀린 비밀번호")
        self.assertIn("비밀번호가 올바르지 않습니다", self.app.error[0].value)
        self.assertEqual(len(self.app.metric), 0)
        self.connect_repository.assert_not_called()
        self.app.text_input(key="admin_password").set_value("테스트 비밀번호")
        self.click("login_submit")
        self.assertEqual(len(self.app.metric), 4)
        self.assertEqual(len(self.app.error), 0)
        another = AppTest.from_file(str(ROOT / "admin.py")).run()
        self.assertEqual(len(another.metric), 0)
        self.assertEqual(another.text_input(key="admin_password").value, "")
        self.click("logout")
        self.assertEqual(len(self.app.metric), 0)
        self.assertEqual(self.app.text_input(key="admin_password").value, "")

    def test_register_without_reference_data_and_edit_existing_fields(self):
        self.login()
        self.app.radio(key="admin_page").set_value("새 문제 등록").run()
        self.assertIn("등록된 성경 책·장", self.app.info[0].value)
        self.app.text_area(key="new_0_question").set_value("등록할 문제")
        for order, choice in enumerate(("하나", "둘", "셋", "넷"), 1):
            self.app.text_input(key=f"new_0_choice_{order}").set_value(choice)
        self.app.selectbox(key="new_0_answer").set_value(2)
        self.app.text_input(key="new_0_hint").set_value("힌트")
        self.click("new_0_submit")
        identifier = self.repository.list_questions()[0]["id"]
        saved = self.repository.get_review_snapshot(identifier)
        self.assertEqual((saved.question, saved.hint, saved.review_status), ("등록할 문제", "힌트", "draft"))
        self.assertEqual(saved.references, ())
        self.assertIsNone(saved.reference_exception_reason)
        self.assertIn("초안으로 등록했습니다", self.app.success[0].value)
        self.app.radio(key="admin_page").set_value("문제 목록").run()
        revision = self.app.session_state["form_revision"]
        prefix = f"edit_{revision}"
        self.assertEqual(self.app.text_area(key=f"{prefix}_question").value, "등록할 문제")
        self.assertEqual(self.app.text_input(key=f"{prefix}_choice_2").value, "둘")
        self.assertEqual(self.app.selectbox(key=f"{prefix}_answer").value, 2)
        self.app.text_area(key=f"{prefix}_question").set_value("수정한 문제")
        self.app.selectbox(key=f"{prefix}_difficulty").set_value("중급")
        self.app.text_area(key=f"{prefix}_explanation").set_value("정답 해설")
        self.click(f"{prefix}_submit")
        updated = self.repository.get_review_snapshot(identifier)
        self.assertEqual((updated.question, updated.difficulty, updated.explanation, updated.review_status),
                         ("수정한 문제", "중급", "정답 해설", "draft"))
        self.assertEqual(saved.choices, updated.choices)

    def test_validation_guidance_and_status_filter(self):
        self.add_question()
        self.login()
        self.open_review()
        self.assertTrue(self.app.button(key="mark_reviewed").disabled)
        self.assertTrue(self.app.button(key="review_and_publish").disabled)
        warnings = [item.value for item in self.app.warning]
        for field in ("난이도", "정답 해설", "성경 참조"):
            self.assertTrue(any(field in warning for warning in warnings), warnings)
        self.assertEqual([metric.value for metric in self.app.metric], ["1", "1", "0", "0"])
        self.app.selectbox(key="status_filter").set_value("published").run()
        self.assertEqual(self.app.info[0].value, "해당 상태의 문제가 없습니다.")

    def test_review_publish_unpublish_and_cancel_review(self):
        identifier = self.add_question(difficulty="초급", explanation="해설", reference_exception_reason="테스트 근거")
        self.login()
        self.open_review()
        self.assertTrue(self.app.button(key="mark_reviewed").disabled)
        self.checkbox("review").check().run()
        self.assertFalse(self.app.button(key="mark_reviewed").disabled)
        self.assertTrue(self.app.button(key="review_and_publish").disabled)
        self.click("mark_reviewed")
        self.assertEqual(self.repository.get_question(identifier)["review_status"], "reviewed")
        self.assertTrue(self.app.button(key="publish_question").disabled)
        self.checkbox("publish").check().run()
        self.click("publish_question")
        self.assertEqual([item["id"] for item in self.repository.list_published_questions()], [identifier])
        self.assertEqual([metric.value for metric in self.app.metric], ["1", "0", "0", "1"])
        self.click("unpublish_question")
        self.assertEqual(self.repository.list_published_questions(), [])
        self.click("cancel_review")
        self.assertEqual(self.repository.get_question(identifier)["review_status"], "draft")
        self.assertFalse(self.checkbox("review").value)
        self.assertFalse(self.checkbox("publish").value)
        self.checkbox("review").check().run()
        self.checkbox("publish").check().run()
        self.click("review_and_publish")
        self.assertEqual(self.repository.get_question(identifier)["review_status"], "published")

    def test_edit_loaded_reference_and_report_invalid_input(self):
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("INSERT INTO bible_books VALUES (1, '테스트 책', '테', '구약', '분류', 1)")
            connection.execute("INSERT INTO bible_chapters VALUES (1, 1, 10)")
        identifier = self.add_question(references=[ReferenceInput(1, 1, 2, 3, True)])
        self.login()
        revision = self.app.session_state["form_revision"]
        prefix = f"edit_{revision}"
        self.assertEqual(self.app.text_area(key=f"{prefix}_references").value, "1, 1, 2, 3, 1")
        self.app.text_area(key=f"{prefix}_references").set_value("1, 1, 1, 11")
        self.click(f"{prefix}_submit")
        self.assertIn("절 범위", self.app.error[0].value)
        self.app.text_area(key=f"{prefix}_references").set_value("1, 1, 1, 10")
        self.click(f"{prefix}_submit")
        reference, = self.repository.get_review_snapshot(identifier).references
        self.assertEqual((reference.verse_start, reference.verse_end, reference.is_primary), (1, 10, 0))

    def test_stale_admin_form_does_not_overwrite_newer_data(self):
        identifier = self.add_question()
        self.login()
        revision = self.app.session_state["form_revision"]
        prefix = f"edit_{revision}"
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("UPDATE questions SET question = '다른 곳에서 수정' WHERE id = ?", (identifier,))
        self.app.text_area(key=f"{prefix}_question").set_value("이전 폼에서 수정")
        self.click(f"{prefix}_submit")
        self.assertIn("최신 내용을 불러온 뒤", self.app.error[0].value)
        self.assertEqual(self.repository.get_question(identifier)["question"], "다른 곳에서 수정")
        self.click("reload_question")
        revision = self.app.session_state["form_revision"]
        self.assertEqual(self.app.text_area(key=f"edit_{revision}_question").value, "다른 곳에서 수정")
