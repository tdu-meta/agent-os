-- Only the Host memory engine supplies the owner. No session or worker override.
-- Compare-and-set protects updates from concurrent sessions of the same owner.
INSERT INTO personal_memory(owner_id, revision, body)
SELECT u.user_id, ?2 + 1, ?3 FROM users AS u
LEFT JOIN personal_memory AS m ON m.owner_id = u.user_id
WHERE u.user_id = ?1 AND typeof(?2) = 'integer' AND ?2 = COALESCE(m.revision, 0)
ON CONFLICT(owner_id) DO UPDATE SET revision = excluded.revision, body = excluded.body;
