PRAGMA journal_mode=WAL;
PRAGMA synchronous=FULL;
PRAGMA foreign_keys=ON;
CREATE TABLE IF NOT EXISTS tasks (
  id INTEGER PRIMARY KEY,
  session TEXT NOT NULL, request_id TEXT NOT NULL, kind TEXT NOT NULL,
  body TEXT NOT NULL, hold_ms INTEGER NOT NULL, status TEXT NOT NULL,
  UNIQUE(session,request_id)
);
CREATE INDEX IF NOT EXISTS by_status ON tasks(status,id);
CREATE TABLE IF NOT EXISTS replies (
  n INTEGER PRIMARY KEY AUTOINCREMENT, session TEXT NOT NULL,
  task INTEGER NOT NULL REFERENCES tasks(id), stage TEXT NOT NULL, body TEXT NOT NULL, ready INTEGER NOT NULL,
  UNIQUE(task,stage)
);
CREATE INDEX IF NOT EXISTS fifo ON replies(session,n);
CREATE TABLE IF NOT EXISTS events (
  seq INTEGER PRIMARY KEY AUTOINCREMENT, session TEXT NOT NULL, task INTEGER NOT NULL REFERENCES tasks(id),
  at INTEGER NOT NULL, role TEXT NOT NULL, stage TEXT NOT NULL, text TEXT NOT NULL, progress INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS replay ON events(session,seq);
CREATE UNIQUE INDEX IF NOT EXISTS single_terminal ON events(task) WHERE stage IN ('delivered','failed','answer');
