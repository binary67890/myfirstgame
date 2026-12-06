import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from streamlit.testing.v1 import AppTest
from streamlit.testing.v1.errors import AppTestError

from quiz_repository import QuizRepository
from scripts.init_database import initialize_database


ROOT = Path(__file__).resolve().parents[1]


class WebQuizTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.database = Path(temporary.name) / "quiz.db"
        self.assertTrue(initialize_database(self.database))
        self.repository = QuizRepository(self.database)
        original_init = QuizRepository.__init__
        repository_patch = patch.object(
            QuizRepository, "__init__", autospec=True,
            side_effect=lambda repository: original_init(repository, self.database),
        )
        self.connect_repository = repository_patch.start()
        self.addCleanup(repository_patch.stop)
        self.app = AppTest.from_file(str(ROOT / "app.py"))
        self.quizzes = [self.add_question(number) for number in range(1, 3)]

    def add_question(self, number, *, status="published", explanation=True, difficulty="초급"):
        question_id = self.repository.add_question(
            f"테스트 문제 {number}", ["첫째", "둘째", "셋째", "넷째"], 2,
            difficulty=difficulty, hint="두 번째 항목을 떠올려 보세요." if number == 1 else "　 ",
            explanation=f"테스트 해설 {number}" if explanation else None,
            reference_exception_reason="테스트용 예외 사유",
        )
        if status == "reviewed":
            snapshot = self.repository.get_review_snapshot(question_id)
            self.repository.mark_reviewed(question_id, snapshot, review_confirmed=True)
        elif status == "published" and explanation:
            snapshot = self.repository.get_review_snapshot(question_id)
            self.repository.review_and_publish_question(
                question_id, snapshot, review_confirmed=True, publish_confirmed=True,
            )
        elif status == "published":
            # 공개 상태만 가진 불완전한 레코드를 임시 DB에서 재현합니다.
            with closing(sqlite3.connect(self.database)) as connection, connection:
                connection.execute("UPDATE questions SET review_status = 'published' WHERE id = ?", (question_id,))
        return self.repository.get_question(question_id)


    def click(self, key):
        self.app.button(key=key).click().run()
        self.assertFalse(self.app.exception)

    def select(self, number):
        self.app.radio[0].set_value(number).run()
        self.assertFalse(self.app.exception)

    def assert_problem(self, item, position, total):
        self.assertEqual(self.app.header[0].value, item["question"])
        self.assertEqual(self.app.markdown[1].value, f"문제 {position} / {total}")
        self.assertEqual(len(self.app.radio), 1)
        self.assertEqual(
            self.app.radio[0].options,
            [f"{number}. {choice}" for number, choice in enumerate(item["choices"], 1)],
        )
        self.assertIsNone(self.app.radio[0].value)

    def test_initial_screen(self):
        self.app.run()
        self.assertFalse(self.app.exception)
        self.assertEqual(self.app.title[0].value, "🌿 기억 속의 은혜")
        self.assertEqual(self.app.subheader[0].value, "부모님을 위한 따뜻한 성경 퀴즈")
        self.assertEqual(self.app.markdown[0].value, "말씀을 기억하며 은혜를 나누는 시간입니다.")
        self.assertEqual(self.app.button(key="start").label, "퀴즈 시작")
        self.assertEqual(len(self.app.radio), 0)

    def test_only_eligible_published_questions_appear_once_in_shuffled_order(self):
        self.add_question(3, status="draft")
        self.add_question(4, status="reviewed")
        self.add_question(5, explanation=False)
        expected = [
            {**item, "choices": item["choices"][::-1], "answer_number": 3}
            for item in reversed(self.quizzes)
        ]
        self.app.run()
        with patch("random.shuffle", side_effect=lambda items: items.reverse()) as shuffle:
            self.click("start")
            for position, item in enumerate(expected, 1):
                self.assert_problem(item, position, len(expected))
                self.select(item["answer_number"])
                self.assertEqual(self.app.header[0].value, item["question"])
                self.click("confirm")
                self.assertEqual(self.app.header[0].value, item["question"])
                self.click("next")
            self.assertEqual(shuffle.call_count, 3)

        self.assertEqual(self.app.header[0].value, "퀴즈를 모두 풀었어요!")
        self.assertEqual(self.app.markdown[-1].value, "2문제 중 2문제 정답")
        self.connect_repository.assert_called_once()
        self.assertEqual(len(self.app.radio), 0)

    def test_difficulty_selection_recovers_from_empty_pool_and_reports_shortfall(self):
        intermediate = self.add_question(3, difficulty="중급")
        self.add_question(4, difficulty="고급", status="draft")
        self.app.run()
        difficulty = self.app.selectbox(key="difficulty")
        self.assertEqual(difficulty.options, ["전체", "초급", "중급", "고급"])
        count = self.app.selectbox(key="question_count")
        self.assertEqual(count.options, ["5문제", "10문제", "20문제"])
        difficulty.select("고급").run()
        self.click("start")
        self.assertIn("공개된 고급 문제가 없어요", self.app.info[0].value)
        self.assertEqual(len(self.app.radio), 0)

        self.app.selectbox(key="difficulty").select("중급")
        self.app.selectbox(key="question_count").select(20).run()
        with patch("random.shuffle"):
            self.click("start")
        self.assert_problem(intermediate, 1, 1)
        self.assertIn("20문제를 선택하셨지만, 공개된 1문제", self.app.warning[0].value)

    def test_selected_count_limits_the_session(self):
        for number in range(3, 12):
            self.add_question(number)
        self.app.run()
        self.app.selectbox(key="difficulty").select("초급")
        self.app.selectbox(key="question_count").select(10).run()
        self.click("start")
        quizzes = self.app.session_state["game"]["quizzes"]
        self.assertEqual(len(quizzes), 10)
        self.assertEqual(len({item["id"] for item in quizzes}), 10)
        self.assertEqual(len(self.app.warning), 0)

    def test_feedback_hint_submission_reset_and_restart(self):
        temporary_bytes = self.database.read_bytes()
        with patch("random.shuffle") as shuffle:
            self.app.run()
            self.click("start")
            self.assert_problem(self.quizzes[0], 1, 2)
            self.assertNotIn("next", [button.key for button in self.app.button])
            self.assertEqual(len(self.app.info), 0)
            self.click("confirm")
            self.assertIn("먼저 정답을 선택", self.app.info[0].value)
            self.click("hint")
            self.assertIn(self.quizzes[0]["hint"], self.app.info[0].value)
            self.assertEqual(self.app.radio[0].options[1], "2. 둘째")
            self.select(2)
            self.assertIn(self.quizzes[0]["hint"], self.app.info[0].value)
            self.click("confirm")
            self.assertIn("정답입니다", self.app.success[0].value)
            self.assertIn("정답 해설: 테스트 해설 1", [item.value for item in self.app.info])
            self.assertEqual(self.app.radio[0].value, 2)
            self.assertTrue(self.app.radio[0].disabled)
            self.assertTrue(self.app.button(key="confirm").disabled)
            with self.assertRaisesRegex(AppTestError, "disabled button"):
                self.app.button(key="confirm").click()
            self.app.run()
            self.assertFalse(self.app.exception)
            self.assertEqual(self.app.session_state["game"]["correct_count"], 1)

            self.click("next")
            self.assert_problem(self.quizzes[1], 2, 2)
            self.assertEqual(len(self.app.info), 0)
            self.assertEqual(len(self.app.success), 0)
            self.assertFalse(self.app.button(key="confirm").disabled)
            self.click("hint")
            self.assertIn("힌트가 없습니다", self.app.info[0].value)
            self.select(1)
            self.click("confirm")
            self.assertTrue(any("정답은 ‘둘째’입니다" in item.value for item in self.app.info))
            self.assertIn("정답 해설: 테스트 해설 2", [item.value for item in self.app.info])
            self.assertEqual(self.app.session_state["game"]["correct_count"], 1)
            self.assertEqual(self.app.button(key="next").label, "결과 보기")
            self.click("next")
            self.assertEqual(self.app.header[0].value, "퀴즈를 모두 풀었어요!")
            self.assertIn("감사해요", self.app.markdown[-2].value)
            self.assertEqual(self.app.markdown[-1].value, "2문제 중 1문제 정답")
            self.click("restart")
            self.click("start")
            self.assert_problem(self.quizzes[0], 1, 2)
            self.assertEqual(self.app.session_state["game"]["correct_count"], 0)
            self.assertEqual(self.connect_repository.call_count, 2)
            self.assertEqual(shuffle.call_count, 6)
        self.assertEqual(self.database.read_bytes(), temporary_bytes)

    def test_data_errors_show_messages_and_allow_retry(self):
        self.app.run()
        backup = self.database.read_bytes()
        self.database.unlink()
        self.click("start")
        self.assertIn("데이터베이스 파일을 찾을 수 없습니다", self.app.error[0].value)
        self.assertFalse(self.database.exists())
        self.assertEqual(len(self.app.radio), 0)
        self.database.write_bytes(b"invalid database")
        self.click("start")
        self.assertIn("데이터베이스를 읽을 수 없습니다", self.app.error[0].value)
        self.assertEqual(len(self.app.radio), 0)
        self.database.write_bytes(backup)
        self.click("start")
        self.assertEqual(len(self.app.error), 0)
        self.assertEqual(len(self.app.radio), 1)

    def test_no_published_questions_shows_notice_and_allows_retry(self):
        for item in self.quizzes:
            snapshot = self.repository.get_review_snapshot(item["id"])
            self.repository.unpublish_question(item["id"], snapshot)
        self.add_question(3, status="draft")
        self.app.run()
        self.click("start")
        self.assertEqual(self.app.info[0].value,
                         "아직 공개된 성경 퀴즈가 없습니다. 문제를 준비하고 있습니다.")
        self.assertEqual(len(self.app.error), 0)
        self.assertEqual(len(self.app.radio), 0)
        new_question = self.add_question(4)
        with patch("random.shuffle"):
            self.click("start")
        self.assert_problem(new_question, 1, 1)
        self.assertEqual(len(self.app.info), 0)

    def test_game_uses_original_questions_until_restart(self):
        self.app.run()
        with patch("random.shuffle"):
            self.click("start")
            snapshot = self.repository.get_review_snapshot(self.quizzes[1]["id"])
            self.repository.unpublish_question(snapshot.id, snapshot)
            new_question = self.add_question(3)
            self.select(2)
            self.click("confirm")
            self.click("next")
            self.assert_problem(self.quizzes[1], 2, 2)
            self.select(2)
            self.click("confirm")
            self.assertIn("정답 해설: 테스트 해설 2", [item.value for item in self.app.info])
            self.click("next")
            self.click("restart")
            self.click("start")
            self.assert_problem(self.quizzes[0], 1, 2)
            self.select(2)
            self.click("confirm")
            self.click("next")
            self.assert_problem(new_question, 2, 2)
        self.assertEqual(self.connect_repository.call_count, 2)


if __name__ == "__main__":
    unittest.main()
