-- Bind: authenticated owner, public session, task ID, base revision,
--       answer, optional note update, optional review.md update.
-- Execute BEFORE moving the task to replying, in the same write transaction.
-- On zero changes verify an exact replay; never enqueue a second reply.
INSERT INTO turn_checkpoints(storage_key, revision, task, answer, session_note, review_md)
SELECT t.session, ?4 + 1, t.id, ?5, ?6, ?7
FROM owned_tasks AS t
WHERE t.owner_id = ?1 AND t.public_name = ?2 AND t.id = ?3
  AND t.kind = 'model' AND t.status = 'waiting_model'
  AND typeof(?4) = 'integer'
  AND ?4 = COALESCE((SELECT MAX(revision) FROM turn_checkpoints
                     WHERE storage_key = t.session), 0)
ON CONFLICT(task) DO NOTHING;
