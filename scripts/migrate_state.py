"""기존 JSON의 객관식 문제를 SQLite로 이전합니다."""

import argparse
import json
import sqlite3
import sys
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
if __package__ in (None, ""):
    # 스크립트를 파일 경로로 직접 실행해도 프로젝트의 Repository를 찾습니다.
    sys.path.insert(0, str(ROOT))

from quiz_repository import DEFAULT_DATABASE, QuizRepository


DEFAULT_SOURCE = ROOT / "state.json"
SOURCE_FIELDS = ("id", "question", "choices", "answer_number", "answer", "hint")


class MigrationError(ValueError):
    """원본 내용, 데이터 충돌 또는 저장 결과 검증 오류입니다."""


@dataclass(frozen=True)
class MigrationResult:
    inserted: int
    skipped: int
    excluded: int


def _reject_json_constant(value):
    raise MigrationError(f"JSON에서 허용하지 않는 값입니다. ({value})")


def _read_json_object(pairs):
    fields = {}
    for name, value in pairs:
        if name in fields:
            raise MigrationError(f"JSON 필드명이 중복되었습니다. ({name!r})")
        fields[name] = value
    return fields


def load_questions(source_path):
    """원본 전체를 검사하고 이전할 문제와 제외한 주관식 문제 수를 반환합니다."""
    try:
        with source_path.open(encoding="utf-8") as source:
            data = json.load(
                source, parse_constant=_reject_json_constant, object_pairs_hook=_read_json_object,
            )
    except FileNotFoundError as error:
        raise MigrationError(f"원본 JSON 파일을 찾을 수 없습니다. ({source_path})") from error
    except UnicodeDecodeError as error:
        raise MigrationError("원본 JSON 파일을 UTF-8로 읽을 수 없습니다.") from error
    except json.JSONDecodeError as error:
        raise MigrationError(
            f"원본 JSON 형식이 잘못되었습니다. ({error.lineno}행 {error.colno}열)"
        ) from error

    items = data.get("quizzes") if isinstance(data, dict) else data
    if not isinstance(items, list) or not items:
        raise MigrationError("원본에는 하나 이상의 문제가 담긴 목록이 필요합니다.")

    questions = {}
    seen_ids = set()
    excluded = 0
    for position, item in enumerate(items, start=1):
        if not isinstance(item, dict):
            raise MigrationError(f"원본 {position}번째 문제는 JSON 객체여야 합니다.")
        question_id = item.get("id")
        try:
            QuizRepository._validate_question_id(question_id)
        except ValueError as error:
            raise MigrationError(f"원본 {position}번째 문제 검증 실패. {error}") from error
        if question_id in seen_ids:
            raise MigrationError(f"원본 {position}번째 문제 ID가 중복되었습니다. ({question_id})")
        seen_ids.add(question_id)

        question = {field: item.get(field) for field in SOURCE_FIELDS}
        if "choices" not in item and "answer_number" not in item:
            if all(isinstance(question[key], str) and question[key].strip()
                   for key in ("question", "answer")):
                excluded += 1
                continue
            raise MigrationError(f"원본 {position}번째 주관식 문제의 문제 또는 정답이 비어 있습니다.")

        try:
            QuizRepository._validate_question(
                question["question"], question["choices"], question["answer_number"],
                hint=question["hint"],
            )
            if question["answer"] != question["choices"][question["answer_number"] - 1]:
                raise MigrationError("정답 문자열이 정답 번호의 선택지와 일치해야 합니다.")
            # JSON 이스케이프로 들어온 잘못된 유니코드도 연결을 열기 전에 거부합니다.
            for value in (question["question"], question["hint"], *question["choices"]):
                if value is not None:
                    value.encode("utf-8")
        except UnicodeEncodeError as error:
            raise MigrationError(f"원본 {position}번째 문제에 잘못된 유니코드 문자가 있습니다.") from error
        except ValueError as error:
            raise MigrationError(f"원본 {position}번째 문제 검증 실패. {error}") from error
        questions[question_id] = question
    return questions, excluded


def _same_question(source, saved):
    return saved is not None and all(source[field] == saved[field] for field in SOURCE_FIELDS)


def verify_migration(repository, connection, questions, inserted_ids):
    """현재 트랜잭션의 저장 내용과 데이터베이스 무결성을 검증합니다."""
    stored = {item["id"]: item for item in repository._select_questions(connection)}
    for question_id, question in questions.items():
        saved = stored.get(question_id)
        if not _same_question(question, saved):
            raise MigrationError(f"저장 결과 검증 실패. 문제 ID {question_id}의 내용이 일치하지 않습니다.")
        if question_id in inserted_ids and saved["review_status"] != "draft":
            raise MigrationError(f"저장 결과 검증 실패. 신규 문제 ID {question_id}의 상태가 draft가 아닙니다.")

    if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise MigrationError("외래키 무결성 검사에 실패했습니다.")
    if [row[0] for row in connection.execute("PRAGMA integrity_check")] != ["ok"]:
        raise MigrationError("데이터베이스 무결성 검사에 실패했습니다.")


def migrate_state(source_path=DEFAULT_SOURCE, database_path=DEFAULT_DATABASE):
    """원본을 검증하고 하나의 트랜잭션으로 이전한 뒤 처리 건수를 반환합니다."""
    questions, excluded = load_questions(ROOT / Path(source_path))
    repository = QuizRepository(database_path)
    if not repository.database_path.is_file():
        raise MigrationError(f"대상 DB 파일을 찾을 수 없습니다. ({repository.database_path})")

    inserted_ids = set()
    skipped = 0
    with closing(repository._connect()) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        existing = {item["id"]: item for item in repository._select_questions(connection)}
        for question_id, question in questions.items():
            if question_id in existing:
                if not _same_question(question, existing[question_id]):
                    raise MigrationError(f"문제 ID {question_id} 충돌. 기존 문제와 내용이 다릅니다.")
                skipped += 1
                continue
            repository._insert_question(
                connection, question["question"], question["choices"], question["answer_number"],
                question_id=question_id, hint=question["hint"],
            )
            inserted_ids.add(question_id)
        verify_migration(repository, connection, questions, inserted_ids)

    return MigrationResult(len(inserted_ids), skipped, excluded)


def main():
    parser = argparse.ArgumentParser(description="기존 JSON의 객관식 문제를 SQLite로 이전합니다.")
    parser.add_argument("--source", type=Path, default=DEFAULT_SOURCE,
                        help="원본 JSON 경로 (상대 경로는 프로젝트 루트 기준)")
    parser.add_argument("--database", type=Path, default=DEFAULT_DATABASE,
                        help="기존 DB 경로 (상대 경로는 프로젝트 루트 기준)")
    args = parser.parse_args()
    try:
        result = migrate_state(args.source, args.database)
    except (OSError, sqlite3.Error, ValueError, RuntimeError) as error:
        print(f"데이터 이전 실패. {error}", file=sys.stderr)
        return 1

    print(
        f"데이터 이전 완료. 신규 등록 {result.inserted}개, 동일 데이터 건너뜀 {result.skipped}개, "
        f"이전 제외(주관식) {result.excluded}개"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
