SELECT seq, public_name, task, at, role, stage, text, progress
FROM owned_events
WHERE owner_id = ?1 AND public_name = ?2 AND seq > ?3
ORDER BY seq LIMIT 128;
