-- Check for an existing pair inside the writer statement. The migration
-- forbids a second INSERT, including INSERT OR IGNORE, for the same pair.
INSERT INTO owned_sessions (storage_key, owner_id, public_name)
SELECT lower(hex(randomblob(16))), user_id, ?2
FROM users
WHERE user_id = ?1 AND NOT EXISTS (
    SELECT 1 FROM owned_sessions WHERE owner_id = ?1 AND public_name = ?2
)
RETURNING storage_key;
