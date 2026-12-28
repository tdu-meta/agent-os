-- Optional M2 migration for an offline copy of the 0.1 database.
-- Run as a batch outside any transaction. Roll back on any error. Enable
-- foreign_keys on EVERY connection. Do not connect the old single-user Host:
-- it reads base tables directly and has no authenticated request context.
--
-- Keep 0.1 task/event/reply columns, ids and indexes intact. The Host must
-- generate a fresh opaque storage_key and resolve (authenticated user_id,
-- public_name) before using existing SQL. Never accept storage_key from a
-- client. Always filter owner_id in list/replay, worker, recovery and FIFO
-- paths. Views alone do not authenticate a caller or enforce row-level access.
PRAGMA foreign_keys = ON;
BEGIN IMMEDIATE;

-- Fail atomically on dangling or misrouted 0.1 callbacks.
CREATE TEMP TABLE ownership_check (mismatch INTEGER);
CREATE TEMP TRIGGER reject_invalid_route BEFORE INSERT ON ownership_check
WHEN NEW.mismatch <> 0 BEGIN
  SELECT RAISE(ROLLBACK, 'orphan or mismatched task route');
END;
INSERT INTO ownership_check SELECT EXISTS (
  SELECT 1 FROM events e LEFT JOIN tasks t ON t.id=e.task
  WHERE t.id IS NULL OR t.session<>e.session
  UNION ALL
  SELECT 1 FROM replies r LEFT JOIN tasks t ON t.id=r.task
  WHERE t.id IS NULL OR t.session<>r.session
);
DROP TABLE ownership_check;

CREATE TABLE IF NOT EXISTS users (
  user_id TEXT PRIMARY KEY NOT NULL CHECK(length(trim(user_id))>0),
  role TEXT NOT NULL CHECK(role IN ('admin','user'))
);
CREATE TABLE IF NOT EXISTS owned_sessions (
  storage_key TEXT PRIMARY KEY NOT NULL CHECK(length(trim(storage_key))>0),
  owner_id TEXT NOT NULL REFERENCES users(user_id),
  public_name TEXT NOT NULL CHECK(length(trim(public_name))>0),
  UNIQUE(owner_id, public_name)
);

-- Existing rows stay unassigned, hidden even from admins. Registration may
-- never adopt a legacy session or replace a mapping. Explicit legacy import
-- would require a separate, reviewed operation.
CREATE TRIGGER IF NOT EXISTS session_registration BEFORE INSERT ON owned_sessions
WHEN EXISTS (SELECT 1 FROM tasks WHERE session=NEW.storage_key)
  OR EXISTS (SELECT 1 FROM owned_sessions
             WHERE storage_key=NEW.storage_key
                OR (owner_id=NEW.owner_id AND public_name=NEW.public_name))
BEGIN SELECT RAISE(ABORT,'session identifier already reserved'); END;
CREATE TRIGGER IF NOT EXISTS session_immutable BEFORE UPDATE ON owned_sessions
BEGIN SELECT RAISE(ABORT,'session binding is immutable'); END;
CREATE TRIGGER IF NOT EXISTS session_retained BEFORE DELETE ON owned_sessions
BEGIN SELECT RAISE(ABORT,'session binding is retained'); END;

CREATE VIEW IF NOT EXISTS owned_tasks AS
  SELECT s.owner_id,s.public_name,t.* FROM tasks t
  JOIN owned_sessions s ON s.storage_key=t.session;
CREATE VIEW IF NOT EXISTS owned_events AS
  SELECT t.owner_id,t.public_name,e.* FROM events e
  JOIN owned_tasks t ON t.id=e.task AND t.session=e.session;
CREATE VIEW IF NOT EXISTS owned_replies AS
  SELECT t.owner_id,t.public_name,r.* FROM replies r
  JOIN owned_tasks t ON t.id=r.task AND t.session=r.session;

-- Prevent unowned writes and rebinding of existing task ids (including REPLACE).
CREATE TRIGGER IF NOT EXISTS require_owned_task BEFORE INSERT ON tasks
WHEN NOT EXISTS (SELECT 1 FROM owned_sessions WHERE storage_key=NEW.session)
  OR EXISTS (SELECT 1 FROM tasks WHERE id=NEW.id
             OR (session=NEW.session AND request_id=NEW.request_id))
BEGIN SELECT RAISE(ABORT,'unowned session or duplicate task'); END;
CREATE TRIGGER IF NOT EXISTS task_origin_fixed BEFORE UPDATE OF id,session,request_id ON tasks
BEGIN SELECT RAISE(ABORT,'task origin is immutable'); END;
CREATE TRIGGER IF NOT EXISTS preserve_unassigned BEFORE UPDATE ON tasks
WHEN NOT EXISTS (SELECT 1 FROM owned_sessions WHERE storage_key=OLD.session)
BEGIN SELECT RAISE(ABORT,'unassigned legacy task'); END;
CREATE TRIGGER IF NOT EXISTS preserve_task_ids BEFORE DELETE ON tasks
BEGIN SELECT RAISE(ABORT,'task history retained'); END;
CREATE TRIGGER IF NOT EXISTS event_route BEFORE INSERT ON events
WHEN NOT EXISTS (SELECT 1 FROM owned_tasks WHERE id=NEW.task AND session=NEW.session)
BEGIN SELECT RAISE(ABORT,'invalid event destination'); END;
CREATE TRIGGER IF NOT EXISTS reply_route BEFORE INSERT ON replies
WHEN NOT EXISTS (SELECT 1 FROM owned_tasks WHERE id=NEW.task AND session=NEW.session)
BEGIN SELECT RAISE(ABORT,'invalid reply destination'); END;
CREATE TRIGGER IF NOT EXISTS event_origin_fixed BEFORE UPDATE OF session,task ON events
BEGIN SELECT RAISE(ABORT,'event destination is immutable'); END;
CREATE TRIGGER IF NOT EXISTS reply_origin_fixed BEFORE UPDATE OF session,task ON replies
BEGIN SELECT RAISE(ABORT,'reply destination is immutable'); END;
COMMIT;
