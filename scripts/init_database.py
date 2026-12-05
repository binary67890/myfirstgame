"""프로젝트의 SQLite 데이터베이스를 초기화한다."""

import argparse
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DATABASE = ROOT / "data" / "quiz.db"
DEFAULT_SCHEMA = ROOT / "database" / "schema.sql"
SCHEMA_VERSION = 2

TABLES = {"bible_books", "bible_chapters", "questions", "choices", "question_references"}
TRIGGERS = {
    "question_references_check_verse_end_insert",
    "question_references_check_verse_end_update",
    "bible_chapters_preserve_reference_ranges",
}


def enable_foreign_keys(connection):
    connection.execute("PRAGMA foreign_keys = ON")
    if connection.execute("PRAGMA foreign_keys").fetchone() != (1,):
        raise RuntimeError("외래키 검사를 활성화할 수 없습니다.")


def verify_integrity(connection):
    if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise RuntimeError("외래키 무결성 검사에 실패했습니다.")
    if connection.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise RuntimeError("데이터베이스 무결성 검사에 실패했습니다.")


def verify_database(connection):
    """예상한 스키마 객체와 데이터 무결성을 검사한다."""
    for object_type, expected in (("table", TABLES), ("trigger", TRIGGERS)):
        rows = connection.execute(
            "SELECT name FROM sqlite_schema WHERE type = ?", (object_type,)
        )
        if {name for (name,) in rows} != expected:
            raise RuntimeError(f"스키마의 {object_type} 목록이 설계와 다릅니다.")

    if connection.execute("PRAGMA user_version").fetchone() != (SCHEMA_VERSION,):
        raise RuntimeError(f"초기화 스키마 버전은 {SCHEMA_VERSION}이어야 합니다.")
    verify_integrity(connection)


def create_database(path, schema):
    """임시 DB에 스키마를 적용하고 검증이 끝나면 커밋한다."""
    with closing(sqlite3.connect(path)) as connection:
        enable_foreign_keys(connection)

        # executescript() 안에서 트랜잭션을 시작한다.
        # 연결의 with 블록은 성공 시 커밋하고 예외 발생 시 롤백한다.
        with connection:
            connection.executescript("BEGIN;\n" + schema)
            verify_database(connection)


def initialize_database(database_path=DEFAULT_DATABASE, schema_path=DEFAULT_SCHEMA):
    """새 DB를 저장하면 True, 대상 경로가 이미 존재하면 False를 반환한다."""
    database_path = ROOT / Path(database_path)
    schema_path = ROOT / Path(schema_path)
    # 끊어진 심볼릭 링크도 이미 사용 중인 경로로 취급한다.
    if os.path.lexists(database_path):
        return False
    if sqlite3.sqlite_version_info < (3, 37, 0):
        raise RuntimeError(f"SQLite 3.37.0 이상이 필요합니다. 현재 {sqlite3.sqlite_version}")
    if not schema_path.is_file():
        raise FileNotFoundError(f"스키마 파일을 찾을 수 없습니다. {schema_path}")
    schema = schema_path.read_text(encoding="utf-8")
    database_path.parent.mkdir(parents=True, exist_ok=True)

    with TemporaryDirectory(prefix=".quiz-db-init-", dir=database_path.parent) as directory:
        temporary_database = Path(directory) / "quiz.db"
        create_database(temporary_database, schema)
        try:
            # 하드 링크 생성은 원자적이며 기존 대상이 있으면 실패한다.
            os.link(temporary_database, database_path)
        except FileExistsError:
            return False
    return True


def main():
    parser = argparse.ArgumentParser(description="퀴즈 SQLite 데이터베이스를 초기화합니다.")
    parser.add_argument("--database", type=Path, default=DEFAULT_DATABASE,
                        help="저장 경로 (상대 경로는 프로젝트 루트 기준)")
    args = parser.parse_args()
    path = ROOT / args.database
    try:
        created = initialize_database(path)
    except (OSError, UnicodeError, sqlite3.Error, RuntimeError) as error:
        print(f"데이터베이스 초기화 실패 ({path})\n{error}", file=sys.stderr)
        return 1

    if created:
        print(f"데이터베이스 초기화 완료 ({path})")
    else:
        print(f"기존 데이터베이스 경로를 보존했습니다 ({path})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
