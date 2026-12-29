-- Child identities are immutable, per-account session keys. A parent cannot
-- adopt a pre-existing conversation or open a third level.
CREATE TABLE IF NOT EXISTS session_children (
    child TEXT PRIMARY KEY REFERENCES owned_sessions(storage_key),
    parent TEXT NOT NULL REFERENCES owned_sessions(storage_key),
    depth INTEGER NOT NULL CHECK (depth IN (1,2)),
    CHECK (parent <> child)
) STRICT, WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS by_parent ON session_children(parent);
CREATE TABLE IF NOT EXISTS session_messages (
    sender_task INTEGER PRIMARY KEY REFERENCES tasks(id),
    receiver_task INTEGER NOT NULL UNIQUE REFERENCES tasks(id)
) STRICT;
