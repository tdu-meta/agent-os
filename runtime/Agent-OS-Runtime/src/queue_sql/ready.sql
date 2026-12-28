-- ?1 owner, ?2 now (ms). Log, update status and delete the exact returned
-- queue entry in the same transaction. Compare internal session keys.
SELECT r.n,r.task,r.stage,r.body
FROM owned_replies r JOIN users u ON u.user_id=r.owner_id
WHERE r.owner_id=?1 AND r.ready<=?2
AND NOT EXISTS (
  SELECT 1 FROM owned_replies p
  WHERE p.owner_id=r.owner_id AND p.session=r.session AND p.n<r.n
)
ORDER BY r.n LIMIT 1;
