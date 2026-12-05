"""성경 퀴즈 문제를 등록하고 검토·공개하는 관리자 화면입니다."""

import hmac
import os
import sqlite3
from collections import Counter

import streamlit as st

from quiz_repository import (
    DIFFICULTIES,
    QuestionNotFoundError,
    QuizRepository,
    ReferenceInput,
    ReviewValidationError,
    StaleReviewSnapshotError,
)


STATUS_LABELS = {"draft": "초안", "reviewed": "검토 완료", "published": "공개"}


def require_login():
    password = os.environ.get("QUIZ_ADMIN_PASSWORD")
    if not password:
        st.session_state.clear()
        st.error("관리자 비밀번호가 설정되지 않았습니다. 서버에서 QUIZ_ADMIN_PASSWORD를 설정해 주세요.")
        return False
    if st.session_state.get("admin_logged_in"):
        if st.button("로그아웃", key="logout"):
            st.session_state.clear()
            st.rerun()
        return True

    def log_in():
        entered = st.session_state.pop("admin_password", "")
        st.session_state.admin_logged_in = hmac.compare_digest(entered.encode(), password.encode())

    with st.form("login"):
        st.text_input("관리자 비밀번호", type="password", key="admin_password")
        st.form_submit_button("로그인", key="login_submit", on_click=log_in)
    if st.session_state.get("admin_logged_in") is False:
        st.error("비밀번호가 올바르지 않습니다.")
    return False


def parse_references(text):
    references = []
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        fields = [field.strip() for field in line.split(",")]
        if len(fields) not in (4, 5) or (len(fields) == 5 and fields[4] not in ("0", "1")):
            raise ValueError(f"성경 참조 {number}행에 책 ID, 장, 시작 절, 마지막 절과 대표 여부를 확인해 주세요.")
        try:
            book, chapter, first, last = map(int, fields[:4])
        except ValueError as error:
            raise ValueError(f"성경 참조 {number}행의 책 ID, 장과 절은 정수로 입력해 주세요.") from error
        references.append(ReferenceInput(book, chapter, first, last, len(fields) == 5 and fields[4] == "1"))
    return references


def show_reference_catalog(chapters):
    if not chapters:
        st.info("등록된 성경 책·장 기준 데이터가 없습니다. 참조 없이 초안으로 저장할 수 있습니다.")
        return
    books = {row["book_id"]: row["book_name"] for row in chapters}
    with st.expander("등록된 성경 책과 장 확인"):
        book = st.selectbox("책", list(books), format_func=lambda key: f"{key} · {books[key]}")
        st.table([
            {"장": row["chapter_number"], "마지막 절": row["last_verse_number"]}
            for row in chapters if row["book_id"] == book
        ])


def _optional_text(value, original):
    return value if value or original == "" else None


def question_form(key, snapshot=None):
    existing_choices = {row.display_order: row.choice_text for row in snapshot.choices} if snapshot else {}
    correct = [row.display_order for row in snapshot.choices if row.is_correct] if snapshot else []
    ref_text = "\n".join(
        f"{ref.book_id}, {ref.chapter_number}, {ref.verse_start}, {ref.verse_end}, {ref.is_primary}"
        for ref in snapshot.references
    ) if snapshot else ""
    with st.form(key):
        question = st.text_area("문제 내용", value=snapshot.question if snapshot else "", key=f"{key}_question")
        difficulties = (None, *DIFFICULTIES)
        difficulty = st.selectbox(
            "난이도", difficulties, index=difficulties.index(snapshot.difficulty) if snapshot else 0,
            format_func=lambda value: value or "미지정", key=f"{key}_difficulty",
        )
        choices = [
            st.text_input(f"선택지 {order}", value=existing_choices.get(order, ""), key=f"{key}_choice_{order}")
            for order in range(1, 5)
        ]
        answer = st.selectbox(
            "정답 번호", (1, 2, 3, 4), index=correct[0] - 1 if len(correct) == 1 else None,
            key=f"{key}_answer",
        )
        hint = st.text_input("힌트", value=(snapshot.hint or "") if snapshot else "", key=f"{key}_hint")
        explanation = st.text_area(
            "정답 해설", value=(snapshot.explanation or "") if snapshot else "", key=f"{key}_explanation",
        )
        references = st.text_area(
            "성경 참조 구절", value=ref_text, key=f"{key}_references",
            help="한 줄에 책 ID, 장, 시작 절, 마지막 절을 쉼표로 입력합니다. "
                 "대표 참조는 마지막에 1을 추가합니다. 여러 장은 줄을 나눕니다.",
        )
        reason = st.text_area(
            "참조 예외 사유", value=(snapshot.reference_exception_reason or "") if snapshot else "",
            key=f"{key}_reason", help="특정 구절을 지정할 필요가 없는 문제에만 실제 이유를 기록해 주세요. "
                                      "기준 데이터가 비어 있으면 참조와 예외 사유를 비워 두고 초안으로 저장하세요.",
        )
        submitted = st.form_submit_button("수정 저장" if snapshot else "초안 등록", key=f"{key}_submit")
    if not submitted:
        return None
    return {
        "question": question, "difficulty": difficulty, "choices": choices, "answer_number": answer,
        "hint": _optional_text(hint, snapshot.hint if snapshot else None),
        "explanation": _optional_text(explanation, snapshot.explanation if snapshot else None),
        "references": parse_references(references), "reference_exception_reason": reason or None,
    }


def show_saved_question(snapshot):
    st.subheader("저장된 문제")
    st.text(snapshot.question)
    st.write(f"난이도 · {snapshot.difficulty or '미지정'}")
    for choice in snapshot.choices:
        st.text(f"{choice.display_order}. {choice.choice_text}" + (" (정답)" if choice.is_correct else ""))
    st.write("힌트")
    st.text(snapshot.hint or "없음")
    st.write("정답 해설")
    st.text(snapshot.explanation or "없음")
    st.write("성경 참조")
    if snapshot.references:
        for ref in snapshot.references:
            book = ref.book_name or f"책 ID {ref.book_id}"
            st.text(f"{book} {ref.chapter_number}:{ref.verse_start}–{ref.verse_end}"
                    + (" (대표)" if ref.is_primary else ""))
    else:
        st.text("없음")
    st.write("참조 예외 사유")
    st.text(snapshot.reference_exception_reason or "없음")


def finish(message, snapshot=None):
    st.session_state.admin_notice = message
    st.session_state.form_revision = st.session_state.get("form_revision", 0) + 1
    st.session_state.edit_snapshot = snapshot
    st.rerun()


def review_question(repository, snapshot, revision):
    show_saved_question(snapshot)
    validation = repository.validate_for_review(snapshot.id)
    if validation is None:
        raise QuestionNotFoundError()
    ready = validation["valid"]
    if ready:
        st.success("데이터 검증을 통과했습니다.")
    else:
        for error in validation["errors"]:
            st.warning(error)
    question = (snapshot.id, snapshot)
    status = snapshot.review_status
    if status == "draft":
        reviewed = st.checkbox("문제와 해설, 참조 근거를 직접 검토했습니다.", key=f"review_{revision}")
        published = st.checkbox("이 문제를 학습자에게 공개하는 데 동의합니다.", key=f"publish_{revision}")
        if st.button("검토 완료", key="mark_reviewed", disabled=not (ready and reviewed)):
            repository.mark_reviewed(*question, review_confirmed=reviewed)
            finish("검토를 완료했습니다.")
        if st.button("검토 완료 및 공개", key="review_and_publish", disabled=not (ready and reviewed and published)):
            repository.review_and_publish_question(*question, review_confirmed=reviewed, publish_confirmed=published)
            finish("검토를 완료하고 문제를 공개했습니다.")
    elif status == "reviewed":
        published = st.checkbox("이 문제를 학습자에게 공개하는 데 동의합니다.", key=f"publish_{revision}")
        if st.button("공개 승인", key="publish_question", disabled=not (ready and published)):
            repository.publish_question(*question, publish_confirmed=published)
            finish("문제를 공개했습니다.")
        if st.button("검토 취소", key="cancel_review"):
            repository.cancel_review(*question)
            finish("검토를 취소하고 초안으로 전환했습니다.")
    elif st.button("공개 취소", key="unpublish_question"):
        repository.unpublish_question(*question)
        finish("공개를 취소했습니다.")


def manage_questions(repository, questions, chapters):
    selected_status = st.selectbox(
        "상태 필터", (None, *STATUS_LABELS), format_func=lambda value: STATUS_LABELS.get(value, "전체"),
        key="status_filter",
    )
    available = {
        item["id"]: item for item in questions if selected_status in (None, item["review_status"])
    }
    if not available:
        st.info("해당 상태의 문제가 없습니다.")
        return
    identifier = st.selectbox(
        "문제 선택", list(available), key="question_id",
        format_func=lambda key: f"#{key} · {STATUS_LABELS[available[key]['review_status']]} · {available[key]['question']}",
    )
    reload_requested = st.button("최신 내용 불러오기", key="reload_question")
    snapshot = st.session_state.get("edit_snapshot")
    if snapshot is None or snapshot.id != identifier or reload_requested:
        snapshot = repository.get_review_snapshot(identifier)
        if snapshot is None:
            raise QuestionNotFoundError()
        st.session_state.edit_snapshot = snapshot
        st.session_state.form_revision = st.session_state.get("form_revision", 0) + 1
    revision = st.session_state.form_revision
    st.write(f"현재 상태 · {STATUS_LABELS[snapshot.review_status]}")
    mode = st.radio("작업", ("내용 수정", "검토 및 공개"), horizontal=True, key="edit_mode")
    if mode == "검토 및 공개":
        review_question(repository, snapshot, revision)
    else:
        show_reference_catalog(chapters)
        fields = question_form(f"edit_{revision}", snapshot)
        if fields is not None:
            updated = repository.update_question(identifier, snapshot, **fields)
            finish("변경 사항이 없습니다." if updated == snapshot else "수정 내용을 초안으로 저장했습니다.", updated)


def main():
    st.title("기억 속의 은혜 · 문제 관리")
    if not require_login():
        return
    if notice := st.session_state.pop("admin_notice", None):
        st.success(notice)
    repository = QuizRepository()
    try:
        questions = repository.list_questions()
        chapters = repository.list_reference_chapters()
        counts = Counter(item["review_status"] for item in questions)
        metrics = [("전체", len(questions))]
        metrics.extend((label, counts[key]) for key, label in STATUS_LABELS.items())
        for column, (label, count) in zip(st.columns(len(metrics)), metrics):
            column.metric(label, count)

        page = st.radio("메뉴", ("문제 목록", "새 문제 등록"), horizontal=True, key="admin_page")
        if page == "새 문제 등록":
            show_reference_catalog(chapters)
            fields = question_form(f"new_{st.session_state.get('form_revision', 0)}")
            if fields is not None:
                identifier = repository.add_question(**fields)
                finish(f"문제 #{identifier}을(를) 초안으로 등록했습니다.")
        else:
            manage_questions(repository, questions, chapters)
    except StaleReviewSnapshotError:
        st.error("다른 작업에서 문제가 변경되었습니다. 최신 내용을 불러온 뒤 다시 확인해 주세요.")
    except QuestionNotFoundError:
        st.error("선택한 문제를 찾을 수 없습니다. 문제 목록을 다시 확인해 주세요.")
    except ReviewValidationError as error:
        for reason in error.errors:
            st.error(reason)
    except ValueError as error:
        st.error(str(error))
    except (OSError, sqlite3.Error, RuntimeError):
        st.error("문제은행을 읽거나 저장할 수 없습니다. DB 파일과 스키마를 확인한 뒤 다시 시도해 주세요.")


if __name__ == "__main__":
    main()
