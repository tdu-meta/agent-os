-- One snapshot. No row for an unknown session; revision 0 for a fresh one.
SELECT COALESCE(c.revision, 0), c.task, t.body, c.answer,
       (SELECT session_note FROM turn_checkpoints
        WHERE storage_key = s.storage_key AND session_note IS NOT NULL
        ORDER BY revision DESC LIMIT 1),
       (SELECT review_md FROM turn_checkpoints
        WHERE storage_key = s.storage_key AND review_md IS NOT NULL
        ORDER BY revision DESC LIMIT 1),
       COALESCE(m.revision, 0), m.body
FROM owned_sessions AS s
LEFT JOIN turn_checkpoints AS c ON c.storage_key = s.storage_key
LEFT JOIN tasks AS t ON t.id = c.task AND t.session = s.storage_key
LEFT JOIN personal_memory AS m ON m.owner_id = s.owner_id
WHERE s.owner_id = ?1 AND s.public_name = ?2
ORDER BY c.revision DESC LIMIT 1;
