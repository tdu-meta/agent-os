SELECT storage_key FROM owned_sessions
WHERE owner_id = ?1 AND public_name = ?2;
