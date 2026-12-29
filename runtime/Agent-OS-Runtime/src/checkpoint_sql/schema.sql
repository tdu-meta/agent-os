-- Host-only. Apply after 001_ownership.sql in an authenticated database.
-- NULL for a note or file means no change; the empty string clears its text.
CREATE TABLE IF NOT EXISTS turn_checkpoints (
    storage_key TEXT NOT NULL REFERENCES owned_sessions(storage_key),
    revision INTEGER NOT NULL CHECK(revision > 0),
    task INTEGER NOT NULL UNIQUE REFERENCES tasks(id),
    answer TEXT NOT NULL CHECK(length(CAST(answer AS BLOB)) BETWEEN 1 AND 16384),
    session_note TEXT CHECK(length(CAST(session_note AS BLOB)) <= 16384),
    review_md TEXT CHECK(length(CAST(review_md AS BLOB)) <= 16384),
    PRIMARY KEY(storage_key, revision)
) STRICT, WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS personal_memory (
    owner_id TEXT PRIMARY KEY REFERENCES users(user_id),
    revision INTEGER NOT NULL CHECK(revision > 0),
    body TEXT NOT NULL CHECK(length(CAST(body AS BLOB)) <= 16384)
) STRICT, WITHOUT ROWID;
