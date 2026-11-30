import random

import streamlit as st

from quiz import Quiz
from quiz_game import QuizGame


def start_game():
    """문제를 읽고 새 게임의 시작 상태를 만듭니다."""
    try:
        quizzes = QuizGame().load_quizzes()
    except FileNotFoundError:
        st.session_state.start_error = "문제 파일(state.json)을 찾을 수 없습니다."
        return
    except (OSError, ValueError):
        st.session_state.start_error = (
            "퀴즈 데이터를 불러올 수 없습니다. 문제 파일의 내용과 형식을 확인해 주세요."
        )
        return

    if any("choices" not in item for item in quizzes):
        st.session_state.start_error = (
            "문제 파일에 주관식 문제가 포함되어 있습니다. 웹 퀴즈는 객관식 문제만 지원합니다."
        )
        return

    random.shuffle(quizzes)
    st.session_state.pop("start_error", None)
    st.session_state.game = {
        "quizzes": quizzes,
        "position": 0,
        "correct_count": 0,
        "hint_visible": False,
        "is_correct": None,
        "selection_missing": False,
    }


def show_hint():
    st.session_state.game["hint_visible"] = True
    st.session_state.game["selection_missing"] = False


def confirm_answer(quiz, answer_key):
    game = st.session_state.game
    if game["is_correct"] is not None:
        return

    answer = st.session_state.get(answer_key)
    game["selection_missing"] = answer is None
    if answer is None:
        return

    game["is_correct"] = quiz.check_answer(answer)
    if game["is_correct"]:
        game["correct_count"] += 1


def next_question():
    game = st.session_state.game
    game["position"] += 1
    game["hint_visible"] = False
    game["is_correct"] = None
    game["selection_missing"] = False


def render_game():
    game = st.session_state.get("game")
    if game is None:
        st.button("퀴즈 시작", key="start", on_click=start_game)
        return

    quizzes = game["quizzes"]
    position = game["position"]
    total = len(quizzes)
    if position == total:
        st.header("퀴즈를 모두 풀었어요!")
        st.write("오늘도 말씀을 함께 떠올려 주셔서 감사해요. 정말 잘하셨어요! ❤️")
        st.write(f"{total}문제 중 {game['correct_count']}문제 정답")
        st.button("다시 시작하기", key="restart", on_click=start_game)
        return

    item = quizzes[position]
    quiz = Quiz(item["question"], item["choices"], item["answer_number"], item.get("hint"))
    answer_key = f"answer_{position}"
    submitted = game["is_correct"] is not None

    st.write(f"문제 {position + 1} / {total}")
    st.header(quiz.question)
    st.radio(
        "정답을 선택해 주세요.",
        options=range(1, len(quiz.choices) + 1),
        format_func=lambda number: f"{number}. {quiz.choices[number - 1]}",
        index=None,
        key=answer_key,
        disabled=submitted,
    )

    st.button("힌트 보기", key="hint", on_click=show_hint, disabled=game["hint_visible"])
    if game["hint_visible"]:
        st.info(f"힌트: {quiz.hint}" if quiz.hint else "이 문제에는 힌트가 없습니다.")

    st.button(
        "정답 확인",
        key="confirm",
        on_click=confirm_answer,
        args=(quiz, answer_key),
        disabled=submitted,
    )
    if game["selection_missing"]:
        st.info("먼저 정답을 선택해 주세요.")

    if submitted:
        if game["is_correct"]:
            st.success("정답입니다! 말씀을 잘 기억하셨네요. ❤️")
        else:
            correct_text = quiz.choices[quiz.answer - 1]
            st.info(f"괜찮아요. 함께 말씀을 떠올려 봐요. 정답은 ‘{correct_text}’입니다.")

        label = "결과 보기" if position + 1 == total else "다음 문제"
        st.button(label, key="next", on_click=next_question)


st.title("🌿 기억 속의 은혜")
st.subheader("부모님을 위한 따뜻한 성경 퀴즈")
st.write("말씀을 기억하며 은혜를 나누는 시간입니다.")
st.divider()

render_game()
if "start_error" in st.session_state:
    st.error(st.session_state.start_error)
