-- ?1 is bound by the Host. Consume RETURNING, log running and commit
-- before handing the input to the worker. Requires SQLite 3.35+.
UPDATE tasks SET status='running'
WHERE status='pending' AND id=(
  SELECT t.id FROM owned_tasks t JOIN users u ON u.user_id=t.owner_id
  WHERE t.owner_id=?1 AND t.status='pending' AND t.kind='dispatch'
  ORDER BY t.id LIMIT 1
)
RETURNING id,body;
