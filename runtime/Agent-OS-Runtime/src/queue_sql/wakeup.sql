-- ?1 owner. The shared speaker takes the earliest non-null wakeup
-- among registered owners. Acknowledgments behind a busy head wait.
SELECT min(r.ready)
FROM owned_replies r JOIN users u ON u.user_id=r.owner_id
WHERE r.owner_id=?1 AND NOT EXISTS (
  SELECT 1 FROM owned_replies p
  WHERE p.owner_id=r.owner_id AND p.session=r.session AND p.n<r.n
);
