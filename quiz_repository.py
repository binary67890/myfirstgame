"""SQLite 문제은행에 객관식 문제를 저장하고 조회합니다."""

import sqlite3
from contextlib import closing
from itertools import groupby
from pathlib import Path


ROOT = Path(__file__).resolve().parent
DEFAULT_DATABASE = ROOT / "data" / "quiz.db"
DIFFICULTIES = ("초급", "중급", "고급")
PUBLIC_FIELDS = ("id", "question", "difficulty", "hint", "explanation", "review_status")


def _is_nonblank_text(value):
    return isinstance(value, str) and bool(value.strip())


def _has_duplicate_choices(texts):
    return len({text.strip() for text in texts}) != len(texts)


class QuizRepository:
    def __init__(self, database_path: str | Path = DEFAULT_DATABASE) -> None:
        self.database_path = ROOT / Path(database_path)

    def _connect(self, *, read_only: bool = False) -> sqlite3.Connection:
        """기존 DB에 연결하고 외래키 검사를 활성화합니다."""
        mode = "ro" if read_only else "rw"
        connection = sqlite3.connect(f"{self.database_path.as_uri()}?mode={mode}", uri=True)
        try:
            connection.execute("PRAGMA foreign_keys = ON")
            if connection.execute("PRAGMA foreign_keys").fetchone() != (1,):
                raise RuntimeError("SQLite 외래키 검사를 활성화할 수 없습니다.")
            connection.row_factory = sqlite3.Row
        except BaseException:
            connection.close()
            raise
        return connection

    def add_question(
        self,
        question: str,
        choices: list[str],
        answer_number: int,
        *,
        question_id: int | None = None,
        difficulty: str | None = None,
        hint: str | None = None,
        explanation: str | None = None,
    ) -> int:
        """문제와 선택지 4개를 draft로 저장하고 문제 ID를 반환합니다."""
        self._validate_question(
            question, choices, answer_number, question_id=question_id,
            difficulty=difficulty, hint=hint, explanation=explanation,
        )
        # 첫 INSERT에서 트랜잭션이 시작되고, with 블록이 커밋 또는 롤백합니다.
        with closing(self._connect()) as connection, connection:
            return self._insert_question(
                connection, question, choices, answer_number, question_id=question_id,
                difficulty=difficulty, hint=hint, explanation=explanation,
            )

    @staticmethod
    def _validate_question(
        question, choices, answer_number, *, question_id=None,
        difficulty=None, hint=None, explanation=None,
    ):
        if not _is_nonblank_text(question):
            raise ValueError("문제는 비어 있지 않은 문자열이어야 합니다.")
        if not isinstance(choices, list) or len(choices) != 4:
            raise ValueError("선택지는 문자열 4개가 담긴 목록이어야 합니다.")
        if any(not _is_nonblank_text(choice) for choice in choices):
            raise ValueError("각 선택지는 비어 있지 않은 문자열이어야 합니다.")
        if _has_duplicate_choices(choices):
            raise ValueError("선택지는 서로 달라야 합니다.")
        if type(answer_number) is not int or not 1 <= answer_number <= 4:
            raise ValueError("정답 번호는 1부터 4 사이의 정수여야 합니다.")
        if question_id is not None:
            QuizRepository._validate_question_id(question_id)
        if difficulty is not None and (
            not isinstance(difficulty, str) or difficulty not in DIFFICULTIES
        ):
            raise ValueError("난이도는 초급, 중급, 고급 또는 None이어야 합니다.")
        for field, value in (("힌트", hint), ("해설", explanation)):
            if value is not None and not isinstance(value, str):
                raise ValueError(f"{field}는 문자열 또는 None이어야 합니다.")

    @staticmethod
    def _insert_question(
        connection, question, choices, answer_number, *, question_id=None,
        difficulty=None, hint=None, explanation=None,
    ):
        """검증된 문제를 호출자가 관리하는 트랜잭션에 추가합니다."""
        cursor = connection.execute(
            """
            INSERT INTO questions (id, question, difficulty, hint, explanation, review_status)
            VALUES (?, ?, ?, ?, ?, 'draft')
            """,
            (question_id, question, difficulty, hint, explanation),
        )
        saved_id = cursor.lastrowid
        connection.executemany(
            """
            INSERT INTO choices (question_id, choice_text, is_correct, display_order)
            VALUES (?, ?, ?, ?)
            """,
            [
                (saved_id, text, int(order == answer_number), order)
                for order, text in enumerate(choices, start=1)
            ],
        )
        return saved_id

    @staticmethod
    def _validate_question_id(question_id: int) -> None:
        if type(question_id) is not int or not -(2**63) <= question_id < 2**63:
            raise ValueError("문제 ID는 SQLite에서 지원하는 64비트 정수여야 합니다.")

    def get_question(self, question_id: int) -> dict | None:
        """ID에 해당하는 문제를 반환합니다. 해당 ID가 없으면 None을 반환합니다."""
        self._validate_question_id(question_id)
        questions = self._read_questions(question_id=question_id)
        return questions[0] if questions else None

    def list_questions(self) -> list[dict]:
        """모든 문제를 ID 순서로 반환합니다."""
        return self._read_questions()

    def list_published_questions(self) -> list[dict]:
        """공통 데이터 검증을 통과한 공개 문제만 ID 순서로 반환합니다."""
        return self._read_questions(published_only=True)

    def validate_for_review(self, question_id: int) -> dict | None:
        """검증 결과와 오류 목록을 반환합니다. 없는 ID는 None을 반환합니다."""
        self._validate_question_id(question_id)
        with closing(self._connect(read_only=True)) as connection, connection:
            connection.execute("BEGIN")
            questions = self._select_question_data(connection, question_id=question_id)
            if not questions:
                return None
            errors = self._review_errors(questions[0])
            return {"valid": not errors, "errors": errors}

    def _read_questions(
        self, *, question_id: int | None = None, published_only: bool = False
    ) -> list[dict]:
        with closing(self._connect(read_only=True)) as connection, connection:
            if published_only:
                connection.execute("BEGIN")
            return self._select_questions(
                connection, question_id=question_id, published_only=published_only,
            )

    @staticmethod
    def _select_questions(
        connection, *, question_id: int | None = None, published_only: bool = False
    ) -> list[dict]:
        questions = QuizRepository._select_question_data(
            connection, question_id=question_id, published_only=published_only,
            include_references=published_only,
        )
        result = []
        for data in questions:
            if published_only and QuizRepository._review_errors(data):
                continue
            choices = data["choices"]
            correct = [row for row in choices if row["is_correct"] == 1]
            question = {field: data[field] for field in PUBLIC_FIELDS}
            question["choices"] = [row["choice_text"] for row in choices]
            question["answer_number"] = correct[0]["display_order"] if len(correct) == 1 else None
            question["answer"] = correct[0]["choice_text"] if len(correct) == 1 else None
            result.append(question)
        return result

    @staticmethod
    def _select_question_data(
        connection, *, question_id=None, published_only=False, include_references=True,
    ):
        """호출자의 연결에서 검증에 필요한 원시 선택지와 참조 정보를 읽습니다."""
        parameters = (question_id, question_id, int(published_only))
        fields = PUBLIC_FIELDS
        review_columns = ""
        if include_references:
            fields += ("created_at", "updated_at", "reference_exception_reason")
            review_columns = "q.created_at, q.updated_at, q.reference_exception_reason,"
        rows = connection.execute(
            f"""
            SELECT q.id, q.question, q.difficulty, q.hint, q.explanation,
                   q.review_status, {review_columns}
                   c.id AS choice_id, c.choice_text, c.is_correct, c.display_order
            FROM questions AS q
            LEFT JOIN choices AS c ON c.question_id = q.id
            WHERE (? IS NULL OR q.id = ?)
              AND (? = 0 OR q.review_status = 'published')
            ORDER BY q.id, c.display_order
            """,
            parameters,
        )

        questions = {}
        for identifier, group in groupby(rows, key=lambda row: row["id"]):
            question_rows = list(group)
            question = {field: question_rows[0][field] for field in fields}
            question["choices"] = [row for row in question_rows if row["choice_id"] is not None]
            question["references"] = []
            questions[identifier] = question

        if include_references and questions:
            references = connection.execute(
                """
                SELECT r.*, b.id AS matched_book_id, bc.last_verse_number
                FROM question_references AS r
                JOIN questions AS q ON q.id = r.question_id
                LEFT JOIN bible_books AS b ON b.id = r.book_id
                LEFT JOIN bible_chapters AS bc
                    ON bc.book_id = r.book_id AND bc.chapter_number = r.chapter_number
                WHERE (? IS NULL OR q.id = ?)
                  AND (? = 0 OR q.review_status = 'published')
                ORDER BY r.question_id, r.id
                """,
                parameters,
            )
            for reference in references:
                questions[reference["question_id"]]["references"].append(reference)
        return list(questions.values())

    @staticmethod
    def _review_errors(question):
        """DB를 변경하지 않고 검토 및 공개에 필요한 데이터 오류를 모두 반환합니다."""
        errors = []
        if not _is_nonblank_text(question["question"]):
            errors.append("문제 내용은 비어 있지 않은 문자열이어야 합니다.")

        choices = question["choices"]
        if len(choices) != 4:
            errors.append("선택지는 정확히 4개여야 합니다.")
        valid_texts = [row["choice_text"] for row in choices if _is_nonblank_text(row["choice_text"])]
        if len(valid_texts) != len(choices):
            errors.append("모든 선택지는 비어 있지 않은 문자열이어야 합니다.")
        if _has_duplicate_choices(valid_texts):
            errors.append("선택지는 앞뒤 공백을 제외하고 서로 달라야 합니다.")
        if [row["display_order"] for row in choices] != [1, 2, 3, 4]:
            errors.append("선택지 순서는 1, 2, 3, 4여야 합니다.")
        if sum(row["is_correct"] == 1 for row in choices) != 1:
            errors.append("정답은 정확히 1개여야 합니다.")

        if question["difficulty"] not in DIFFICULTIES:
            errors.append("난이도는 초급, 중급, 고급 중 하나여야 합니다.")
        if not _is_nonblank_text(question["explanation"]):
            errors.append("정답 해설은 비어 있지 않은 문자열이어야 합니다.")

        reason = question["reference_exception_reason"]
        if reason is not None and not _is_nonblank_text(reason):
            errors.append("참조 예외 사유는 비어 있지 않은 문자열이어야 합니다.")
        if not question["references"] and not _is_nonblank_text(reason):
            errors.append("성경 참조 구절 또는 유효한 참조 예외 사유가 필요합니다.")
        for reference in question["references"]:
            limit = reference["last_verse_number"]
            if reference["matched_book_id"] is None or limit is None:
                errors.append(f"참조 ID {reference['id']}의 책 또는 장이 존재하지 않습니다.")
            elif not 1 <= reference["verse_start"] <= reference["verse_end"] <= limit:
                errors.append(f"참조 ID {reference['id']}의 절 범위가 유효하지 않습니다.")
        return errors
