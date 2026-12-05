"""SQLite 문제은행에 객관식 문제를 저장하고 조회합니다."""

import sqlite3
from contextlib import closing
from itertools import groupby
from pathlib import Path


ROOT = Path(__file__).resolve().parent
DEFAULT_DATABASE = ROOT / "data" / "quiz.db"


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
        if not isinstance(question, str) or not question.strip():
            raise ValueError("문제는 비어 있지 않은 문자열이어야 합니다.")
        if not isinstance(choices, list) or len(choices) != 4:
            raise ValueError("선택지는 문자열 4개가 담긴 목록이어야 합니다.")
        if any(not isinstance(choice, str) or not choice.strip() for choice in choices):
            raise ValueError("각 선택지는 비어 있지 않은 문자열이어야 합니다.")
        if len({choice.strip() for choice in choices}) != 4:
            raise ValueError("선택지는 서로 달라야 합니다.")
        if type(answer_number) is not int or not 1 <= answer_number <= 4:
            raise ValueError("정답 번호는 1부터 4 사이의 정수여야 합니다.")
        if question_id is not None:
            QuizRepository._validate_question_id(question_id)
        if difficulty is not None and (
            not isinstance(difficulty, str) or difficulty not in ("초급", "중급", "고급")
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
        """선택지 4개와 정답 1개를 갖춘 공개 문제만 ID 순서로 반환합니다."""
        return self._read_questions(published_only=True)

    def _read_questions(
        self, *, question_id: int | None = None, published_only: bool = False
    ) -> list[dict]:
        with closing(self._connect(read_only=True)) as connection:
            return self._select_questions(
                connection, question_id=question_id, published_only=published_only,
            )

    @staticmethod
    def _select_questions(
        connection, *, question_id: int | None = None, published_only: bool = False
    ) -> list[dict]:
        # 같은 연결에서 문제와 선택지를 읽어 아직 커밋하지 않은 데이터도 확인합니다.
        rows = connection.execute(
            """
            SELECT q.id, q.question, q.difficulty, q.hint, q.explanation,
                   q.review_status, c.choice_text, c.is_correct, c.display_order
            FROM questions AS q
            LEFT JOIN choices AS c ON c.question_id = q.id
            WHERE (? IS NULL OR q.id = ?)
              AND (? = 0 OR q.review_status = 'published')
            ORDER BY q.id, c.display_order
            """,
            (question_id, question_id, int(published_only)),
        ).fetchall()

        questions = []
        for _, group in groupby(rows, key=lambda row: row["id"]):
            question_rows = list(group)
            choices = [row for row in question_rows if row["display_order"] is not None]
            correct = [row for row in choices if row["is_correct"] == 1]
            if published_only and (
                [row["display_order"] for row in choices] != [1, 2, 3, 4]
                or len(correct) != 1
            ):
                continue

            fields = ("id", "question", "difficulty", "hint", "explanation", "review_status")
            question = {field: question_rows[0][field] for field in fields}
            question["choices"] = [row["choice_text"] for row in choices]
            question["answer_number"] = correct[0]["display_order"] if len(correct) == 1 else None
            question["answer"] = correct[0]["choice_text"] if len(correct) == 1 else None
            questions.append(question)
        return questions
