SELECT public_name FROM owned_events
WHERE owner_id = ?1
GROUP BY public_name ORDER BY MAX(seq) DESC;
