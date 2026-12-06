import random
import sqlite3

import streamlit as st

from quiz import Quiz
from quiz_repository import DIFFICULTIES, QuizRepository


def start_game():
    """문제를 읽고 새 게임의 시작 상태를 만듭니다."""
    st.session_state.pop("start_error", None)
    st.session_state.pop("start_notice", None)
    repository = QuizRepository()
    try:
        if not repository.database_path.is_file():
            st.session_state.start_error = "성경 퀴즈 데이터베이스 파일을 찾을 수 없습니다."
            return
        quizzes = repository.list_published_questions()
    except (OSError, sqlite3.Error, RuntimeError):
        st.session_state.start_error = (
            "성경 퀴즈 데이터베이스를 읽을 수 없습니다. 잠시 후 다시 시도해 주세요."
        )
        return

    if not quizzes:
        st.session_state.start_notice = "아직 공개된 성경 퀴즈가 없습니다. 문제를 준비하고 있습니다."
        return

    difficulty = st.session_state.difficulty
    requested_count = st.session_state.question_count
    if difficulty != "전체":
        quizzes = [item for item in quizzes if item["difficulty"] == difficulty]
        if not quizzes:
            st.session_state.start_notice = (
                f"아직 공개된 {difficulty} 문제가 없어요. 다른 난이도를 골라 주세요."
            )
            return

    random.shuffle(quizzes)
    quizzes = quizzes[:requested_count]
    for item in quizzes:
        choice_order = list(range(len(item["choices"])))
        random.shuffle(choice_order)
        item["choices"] = [item["choices"][index] for index in choice_order]
        item["answer_number"] = choice_order.index(item["answer_number"] - 1) + 1

    st.session_state.game = {
        "quizzes": quizzes,
        "requested_count": requested_count,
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
        st.selectbox("난이도", ("전체", *DIFFICULTIES), key="difficulty")
        st.selectbox(
            "문제 수", (5, 10, 20), format_func=lambda count: f"{count}문제", key="question_count"
        )
        st.button("퀴즈 시작", key="start", on_click=start_game, type="primary", width="stretch")
        return

    quizzes = game["quizzes"]
    position = game["position"]
    total = len(quizzes)
    if position == total:
        st.header("퀴즈를 모두 풀었어요!")
        st.write("오늘도 말씀을 함께 떠올려 주셔서 감사해요. 정말 잘하셨어요! ❤️")
        st.write(f"{total}문제 중 {game['correct_count']}문제 정답")
        st.button(
            "다시 시작하기", key="restart", on_click=st.session_state.pop,
            args=("game",), type="primary", width="stretch",
        )
        return

    item = quizzes[position]
    hint = (item["hint"] or "").strip() or None
    quiz = Quiz(item["question"], item["choices"], item["answer_number"], hint)
    answer_key = f"answer_{position}"
    submitted = game["is_correct"] is not None

    requested_count = game.get("requested_count", total)
    if position == 0 and total < requested_count:
        st.warning(f"{requested_count}문제를 선택하셨지만, 공개된 {total}문제로 학습을 시작해요.")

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

    st.button(
        "힌트 보기", key="hint", on_click=show_hint, disabled=game["hint_visible"], width="stretch"
    )
    if game["hint_visible"]:
        st.info(f"힌트: {quiz.hint}" if quiz.hint else "이 문제에는 힌트가 없습니다.")

    st.button(
        "정답 확인",
        key="confirm",
        on_click=confirm_answer,
        args=(quiz, answer_key),
        disabled=submitted,
        type="primary",
        width="stretch",
    )
    if game["selection_missing"]:
        st.info("먼저 정답을 선택해 주세요.")

    if submitted:
        if game["is_correct"]:
            st.success("정답입니다! 말씀을 잘 기억하셨네요. ❤️")
        else:
            correct_text = quiz.choices[quiz.answer - 1]
            st.info(f"괜찮아요. 함께 말씀을 떠올려 봐요. 정답은 ‘{correct_text}’입니다.")

        st.info(f"정답 해설: {item['explanation']}")
        label = "결과 보기" if position + 1 == total else "다음 문제"
        st.button(label, key="next", on_click=next_question, type="primary", width="stretch")


st.set_page_config(page_title="기억 속의 은혜", layout="centered")
st.html("""
    <style>
    .stMain p, .stMain [data-baseweb="select"] {
        font-size: 1.125rem;
        line-height: 1.5;
    }
    .stMain button,
    .stMain [data-baseweb="select"] > div,
    .stMain [data-testid="stRadioOption"] {
        min-height: 48px;
    }
    .stMain [data-testid="stRadioOption"] {
        margin: 0;
    }
    </style>
""")

st.title("🌿 기억 속의 은혜")
st.subheader("부모님을 위한 따뜻한 성경 퀴즈")
st.write("말씀을 기억하며 은혜를 나누는 시간입니다.")
st.divider()

render_game()
if "start_error" in st.session_state:
    st.error(st.session_state.start_error)
elif "start_notice" in st.session_state:
    st.info(st.session_state.start_notice)
