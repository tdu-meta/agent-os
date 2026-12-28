SELECT EXISTS(
    SELECT 1 FROM owned_sessions s JOIN users u ON s.owner_id=u.user_id
    WHERE s.owner_id=?1 AND s.storage_key=?2
);
