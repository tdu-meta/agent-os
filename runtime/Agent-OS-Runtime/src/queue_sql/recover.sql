-- Startup only. ?1 is the authenticated/Host-selected owner. Within a
-- transaction, drain RETURNING and log recovered events before committing.
UPDATE tasks SET status='pending'
WHERE status='running' AND kind='dispatch'
  AND id IN (
    SELECT t.id FROM owned_tasks t JOIN users u ON u.user_id=t.owner_id
    WHERE t.owner_id=?1 AND t.status='running' AND t.kind='dispatch'
  )
RETURNING id;
