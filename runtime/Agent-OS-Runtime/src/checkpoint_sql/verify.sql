-- Same bindings as save.sql. A retried turn may predate the current revision.
SELECT c.revision
FROM owned_tasks AS t
JOIN turn_checkpoints AS c ON c.storage_key = t.session AND c.task = t.id
WHERE t.owner_id = ?1 AND t.public_name = ?2 AND t.id = ?3
  AND typeof(?4) = 'integer' AND c.revision = ?4 + 1
  AND c.answer = ?5 AND c.session_note IS ?6 AND c.review_md IS ?7;
