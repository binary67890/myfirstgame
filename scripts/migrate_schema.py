"""기존 문제은행의 스키마를 버전 2로 올립니다."""

import argparse
import re
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

if __package__:
    from .init_database import (
        DEFAULT_DATABASE, ROOT, enable_foreign_keys, verify_integrity,
    )
else:
    from init_database import (
        DEFAULT_DATABASE, ROOT, enable_foreign_keys, verify_integrity,
    )


TARGET_VERSION = 2
VERSION_SCHEMAS = ROOT / "database" / "versions"
V1_SCHEMA = VERSION_SCHEMAS / "schema_v1.sql"
V2_SCHEMA = VERSION_SCHEMAS / "schema_v2.sql"
V1_TABLES = ("bible_books", "bible_chapters", "questions", "choices", "question_references")

REFERENCE_COLUMN = """reference_exception_reason TEXT CHECK (
        trim(reference_exception_reason, char(9, 10, 11, 12, 13, 32, 133, 160, 5760,
            8192, 8193, 8194, 8195, 8196, 8197, 8198, 8199, 8200, 8201,
            8202, 8232, 8233, 8239, 8287, 12288)) <> ''
    )"""

# ALTER TABLE은 열 앞의 쉼표와 공백 위치를 바꿀 수 있습니다.
# SQL 문자열과 인용된 식별자는 공백을 포함해서 그대로 비교합니다.
SQL_TOKENS = re.compile(
    r"""--[^\r\n]*|/\*[\s\S]*?\*/|'(?:''|[^'])*'|"(?:""|[^"])*"|"""
    r"""\[[^\]]*\]|`(?:``|[^`])*`|\w+|[^ \t\r\n\f\v]"""
)


def schema_signature(connection):
    """테이블과 열의 정의, 제약 조건, 인덱스, 트리거를 비교할 수 있게 읽습니다."""
    rows = connection.execute(
        "SELECT type, name, tbl_name, sql FROM sqlite_schema ORDER BY type, name"
    )
    return {
        (kind, name, table): SQL_TOKENS.findall(sql) if sql else None
        for kind, name, table, sql in rows
    }


def reference_signatures():
    """보존된 버전별 SQL에서 버전 0·1 및 버전 2의 기준 구조를 읽습니다."""
    with closing(sqlite3.connect(":memory:")) as old, closing(sqlite3.connect(":memory:")) as new:
        old.executescript(V1_SCHEMA.read_text(encoding="utf-8"))
        new.executescript(V2_SCHEMA.read_text(encoding="utf-8"))
        return schema_signature(old), schema_signature(new)


def verify_schema(connection, expected):
    actual = schema_signature(connection)
    if actual != expected:
        changed = sorted(key[1] for key in actual.keys() | expected.keys()
                         if actual.get(key, []) != expected.get(key, []))
        raise RuntimeError(f"예상 스키마와 다른 객체가 있습니다. {', '.join(changed)}")


def read_existing_data(connection, *, has_new_column=False):
    """기존 열의 값을 기본키 순서대로 읽습니다."""
    data = {}
    for table in V1_TABLES:
        # 테이블 이름은 스키마에서 정의한 고정 목록만 사용합니다.
        rows = connection.execute(f"SELECT * FROM {table} ORDER BY 1, 2").fetchall()
        if table == "questions" and has_new_column:
            if any(row[-1] is not None for row in rows):
                raise RuntimeError("기존 문제의 예외 사유 초기값이 NULL이 아닙니다.")
            rows = [row[:-1] for row in rows]
        data[table] = rows
    return data


def migrate_schema(database_path=DEFAULT_DATABASE):
    """기존 DB를 변경하면 True, 정상적인 버전 2이면 False를 반환합니다."""
    path = ROOT / Path(database_path)
    if not path.is_file():
        raise FileNotFoundError(f"대상 DB 파일을 찾을 수 없습니다. ({path})")
    legacy, current = reference_signatures()

    # mode=rw는 확인 직후 파일이 사라져도 새 DB를 만들지 않습니다.
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=rw", uri=True)) as connection:
        enable_foreign_keys(connection)
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, 1, TARGET_VERSION):
                raise RuntimeError(f"지원하지 않는 스키마 버전입니다. ({version})")
            verify_schema(connection, current if version == TARGET_VERSION else legacy)
            verify_integrity(connection)
            if version == TARGET_VERSION:
                return False

            before = read_existing_data(connection)
            if version == 0:
                connection.execute("PRAGMA user_version = 1")
            connection.execute(f"ALTER TABLE questions ADD COLUMN {REFERENCE_COLUMN}")
            connection.execute(f"PRAGMA user_version = {TARGET_VERSION}")
            verify_schema(connection, current)
            if read_existing_data(connection, has_new_column=True) != before:
                raise RuntimeError("기존 데이터가 변경되어 스키마 이전을 취소합니다.")
            verify_integrity(connection)
    return True


def main():
    parser = argparse.ArgumentParser(description="기존 SQLite 문제은행의 스키마를 이전합니다.")
    parser.add_argument("--database", type=Path, default=DEFAULT_DATABASE,
                        help="기존 DB 경로 (상대 경로는 프로젝트 루트 기준)")
    args = parser.parse_args()
    try:
        changed = migrate_schema(args.database)
    except (OSError, ValueError, sqlite3.Error, RuntimeError) as error:
        print(f"스키마 이전 실패. {error}", file=sys.stderr)
        return 1
    if changed:
        print(f"스키마를 버전 {TARGET_VERSION}으로 이전했습니다.")
    else:
        print(f"스키마가 이미 정상적인 버전 {TARGET_VERSION}입니다.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
