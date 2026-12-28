-- An anonymous listener must never open the migration's multi-user store.
SELECT EXISTS(
  SELECT 1 FROM sqlite_master
  WHERE lower(name) IN ('owned_sessions', 'owned_tasks', 'owned_replies', 'owned_events')
);
