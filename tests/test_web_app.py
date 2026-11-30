import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from streamlit.testing.v1 import AppTest
from streamlit.testing.v1.errors import AppTestError

from quiz_game import QuizGame


ROOT = Path(__file__).resolve().parents[1]


class WebQuizTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.state_path = Path(temporary.name) / "state.json"
        self.real_bytes = (ROOT / "state.json").read_bytes()
        self.addCleanup(self.assert_state_unchanged)
        self.app = AppTest.from_file(str(ROOT / "app.py"))
        self.quizzes = [
            {
                "question": f"테스트 문제 {number}",
                "choices": ["첫째", "둘째", "셋째", "넷째"],
                "answer": "둘째",
                "answer_number": 2,
                "hint": "두 번째 항목을 떠올려 보세요.",
            }
            for number in range(1, 3)
        ]
        self.write_quizzes(self.quizzes)

    def assert_state_unchanged(self):
        self.assertEqual((ROOT / "state.json").read_bytes(), self.real_bytes)

    def write_quizzes(self, quizzes):
        self.state_path.write_text(
            json.dumps({"quizzes": quizzes}, ensure_ascii=False), encoding="utf-8"
        )

    def use_temporary_quizzes(self):
        original_load = QuizGame.load_quizzes
        return patch.object(
            QuizGame, "load_quizzes",
            autospec=True,
            side_effect=lambda _game: original_load(QuizGame(self.state_path)),
        )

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

    def test_all_real_questions_appear_once_and_order_stays_fixed(self):
        expected = list(reversed(json.loads(self.real_bytes)["quizzes"]))
        self.assertEqual(len(expected), 11)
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
            shuffle.assert_called_once()

        self.assertEqual(self.app.header[0].value, "퀴즈를 모두 풀었어요!")
        self.assertEqual(self.app.markdown[-1].value, "11문제 중 11문제 정답")
        self.assertEqual(len(self.app.radio), 0)

    def test_feedback_hint_submission_reset_and_restart(self):
        temporary_bytes = self.state_path.read_bytes()
        with (
            self.use_temporary_quizzes() as load,
            patch("random.shuffle") as shuffle,
        ):
            self.app.run()
            self.click("start")
            self.assert_problem(self.quizzes[0], 1, 2)
            self.assertNotIn("next", [button.key for button in self.app.button])
            self.click("confirm")
            self.assertIn("먼저 정답을 선택", self.app.info[0].value)
            self.click("hint")
            self.assertIn(self.quizzes[0]["hint"], self.app.info[0].value)
            self.select(2)
            self.assertIn(self.quizzes[0]["hint"], self.app.info[0].value)
            self.click("confirm")
            self.assertIn("정답입니다", self.app.success[0].value)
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
            self.select(1)
            self.click("confirm")
            self.assertIn("정답은 ‘둘째’입니다", self.app.info[0].value)
            self.assertEqual(self.app.session_state["game"]["correct_count"], 1)
            self.assertEqual(self.app.button(key="next").label, "결과 보기")
            self.click("next")
            self.assertEqual(self.app.header[0].value, "퀴즈를 모두 풀었어요!")
            self.assertIn("감사해요", self.app.markdown[-2].value)
            self.assertEqual(self.app.markdown[-1].value, "2문제 중 1문제 정답")
            self.click("restart")
            self.assert_problem(self.quizzes[0], 1, 2)
            self.assertEqual(self.app.session_state["game"]["correct_count"], 0)
            self.assertEqual(load.call_count, 2)
            self.assertEqual(shuffle.call_count, 2)
        self.assertEqual(self.state_path.read_bytes(), temporary_bytes)

    def test_data_errors_show_messages_and_allow_retry(self):
        self.app.run()
        datasets = [
            (None, "문제 파일(state.json)을 찾을 수 없습니다"),
            ("{broken", "퀴즈 데이터를 불러올 수 없습니다"),
            ('{"quizzes": []}', "퀴즈 데이터를 불러올 수 없습니다"),
            (
                json.dumps({"quizzes": self.quizzes + [{"question": "누구?", "answer": "바울"}]}),
                "웹 퀴즈는 객관식 문제만 지원합니다",
            ),
        ]
        with self.use_temporary_quizzes():
            for payload, message in datasets:
                with self.subTest(message=message):
                    if payload is None:
                        self.state_path.unlink()
                    else:
                        self.state_path.write_text(payload, encoding="utf-8")
                    self.click("start")
                    self.assertIn(message, self.app.error[0].value)
                    self.assertEqual(len(self.app.radio), 0)
            self.write_quizzes(self.quizzes)
            self.click("start")
            self.assertEqual(len(self.app.error), 0)
            self.assertEqual(len(self.app.radio), 1)


if __name__ == "__main__":
    unittest.main()
