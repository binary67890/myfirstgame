-- Enable PRAGMA foreign_keys = ON for each connection before starting a transaction.
PRAGMA user_version = 2;

CREATE TABLE bible_books (
    id INTEGER PRIMARY KEY CHECK (id BETWEEN 1 AND 66),
    name TEXT NOT NULL UNIQUE CHECK (
        trim(name, char(9, 10, 11, 12, 13, 32, 133, 160, 5760,
            8192, 8193, 8194, 8195, 8196, 8197, 8198, 8199, 8200, 8201,
            8202, 8232, 8233, 8239, 8287, 12288)) <> ''
    ),
    abbreviation TEXT NOT NULL UNIQUE CHECK (
        trim(abbreviation, char(9, 10, 11, 12, 13, 32, 133, 160, 5760,
            8192, 8193, 8194, 8195, 8196, 8197, 8198, 8199, 8200, 8201,
            8202, 8232, 8233, 8239, 8287, 12288)) <> ''
    ),
    testament TEXT NOT NULL CHECK (testament IN ('구약', '신약')),
    category TEXT NOT NULL CHECK (
        trim(category, char(9, 10, 11, 12, 13, 32, 133, 160, 5760,
            8192, 8193, 8194, 8195, 8196, 8197, 8198, 8199, 8200, 8201,
            8202, 8232, 8233, 8239, 8287, 12288)) <> ''
    ),
    chapter_count INTEGER NOT NULL CHECK (chapter_count >= 1)
) STRICT;

CREATE TABLE bible_chapters (
    book_id INTEGER NOT NULL,
    chapter_number INTEGER NOT NULL CHECK (chapter_number >= 1),
    last_verse_number INTEGER NOT NULL CHECK (last_verse_number >= 1),
    PRIMARY KEY (book_id, chapter_number),
    FOREIGN KEY (book_id) REFERENCES bible_books(id) ON DELETE RESTRICT
) STRICT;

-- The Repository will validate the approval workflow and update updated_at.
CREATE TABLE questions (
    id INTEGER PRIMARY KEY,
    question TEXT NOT NULL CHECK (trim(question, char(9, 10, 11, 12, 13, 32)) <> ''),
    difficulty TEXT CHECK (difficulty IN ('초급', '중급', '고급')),
    hint TEXT,
    explanation TEXT,
    review_status TEXT NOT NULL DEFAULT 'draft'
        CHECK (review_status IN ('draft', 'reviewed', 'published')),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    reference_exception_reason TEXT CHECK (
        trim(reference_exception_reason, char(9, 10, 11, 12, 13, 32, 133, 160, 5760,
            8192, 8193, 8194, 8195, 8196, 8197, 8198, 8199, 8200, 8201,
            8202, 8232, 8233, 8239, 8287, 12288)) <> ''
    )
) STRICT;

CREATE TABLE choices (
    id INTEGER PRIMARY KEY,
    question_id INTEGER NOT NULL,
    choice_text TEXT NOT NULL CHECK (trim(choice_text, char(9, 10, 11, 12, 13, 32)) <> ''),
    is_correct INTEGER NOT NULL CHECK (is_correct IN (0, 1)),
    display_order INTEGER NOT NULL CHECK (display_order IN (1, 2, 3, 4)),
    FOREIGN KEY (question_id) REFERENCES questions(id) ON DELETE CASCADE,
    UNIQUE (question_id, choice_text),
    UNIQUE (question_id, display_order)
) STRICT;

CREATE UNIQUE INDEX choices_one_correct_per_question
    ON choices (question_id) WHERE is_correct = 1;

CREATE TABLE question_references (
    id INTEGER PRIMARY KEY,
    question_id INTEGER NOT NULL,
    book_id INTEGER NOT NULL,
    chapter_number INTEGER NOT NULL,
    verse_start INTEGER NOT NULL CHECK (verse_start >= 1),
    verse_end INTEGER NOT NULL CHECK (verse_end >= verse_start),
    is_primary INTEGER NOT NULL DEFAULT 0 CHECK (is_primary IN (0, 1)),
    FOREIGN KEY (question_id) REFERENCES questions(id) ON DELETE CASCADE,
    FOREIGN KEY (book_id, chapter_number)
        REFERENCES bible_chapters (book_id, chapter_number) ON DELETE RESTRICT,
    UNIQUE (question_id, book_id, chapter_number, verse_start, verse_end)
) STRICT;

CREATE UNIQUE INDEX question_references_one_primary_per_question
    ON question_references (question_id) WHERE is_primary = 1;

CREATE INDEX question_references_by_chapter
    ON question_references (book_id, chapter_number);

-- The composite foreign key checks chapter existence. These triggers check its verse limit.
CREATE TRIGGER question_references_check_verse_end_insert
BEFORE INSERT ON question_references
WHEN NEW.verse_end > (
    SELECT last_verse_number
    FROM bible_chapters
    WHERE book_id = NEW.book_id AND chapter_number = NEW.chapter_number
)
BEGIN
    SELECT RAISE(ABORT, 'Reference ends after the last verse of its chapter');
END;

CREATE TRIGGER question_references_check_verse_end_update
BEFORE UPDATE OF book_id, chapter_number, verse_end ON question_references
WHEN NEW.verse_end > (
    SELECT last_verse_number
    FROM bible_chapters
    WHERE book_id = NEW.book_id AND chapter_number = NEW.chapter_number
)
BEGIN
    SELECT RAISE(ABORT, 'Reference ends after the last verse of its chapter');
END;

-- Protect existing references when a chapter's limit is lowered.
CREATE TRIGGER bible_chapters_preserve_reference_ranges
BEFORE UPDATE OF last_verse_number ON bible_chapters
WHEN EXISTS (
    SELECT 1
    FROM question_references
    WHERE book_id = OLD.book_id AND chapter_number = OLD.chapter_number
        AND verse_end > NEW.last_verse_number
)
BEGIN
    SELECT RAISE(ABORT, 'Chapter limit would invalidate an existing reference');
END;
