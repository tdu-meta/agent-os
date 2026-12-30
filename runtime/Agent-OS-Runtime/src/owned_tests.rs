//! These fixtures supply a verified subject directly. They exercise the
//! application data boundary, not authentication or HTTP middleware.
use crate::{db, owned::Principal};
use rusqlite::Connection;

fn setup() -> (Connection, Principal, Principal) {
    let c = Connection::open_in_memory().unwrap();
    c.execute_batch(include_str!("schema.sql")).unwrap();
    c.execute_batch(include_str!("../migrations/001_ownership.sql"))
        .unwrap();
    c.execute_batch("INSERT INTO users VALUES ('alice','admin'),('bob','user')")
        .unwrap();
    let alice = Principal::from_verified(&c, "alice").unwrap();
    let bob = Principal::from_verified(&c, "bob").unwrap();
    (c, alice, bob)
}

fn msg(session: &str, text: &str) -> db::Input {
    db::Input {
        session: session.into(),
        request_id: "same-request".into(),
        kind: "ask".into(),
        text: text.into(),
        hold_ms: 0,
        placement: None,
    }
}

#[test]
fn only_registered_principals_have_roles() {
    let (c, alice, bob) = setup();
    assert!(alice.is_admin());
    assert!(!bob.is_admin());
    for id in ["", "unknown", "alice ", "Alice"] {
        assert!(Principal::from_verified(&c, id).is_err());
    }
}

#[test]
fn request_body_cannot_select_another_owner_or_role() {
    let (c, alice, bob) = setup();
    let forged = serde_json::from_str::<db::Input>(
        r#"{"session":"main","request_id":"r","text":"ping","kind":"ask",
           "user_id":"alice","owner_id":"alice","role":"admin"}"#,
    );
    assert!(forged.is_err());
    let task = bob.submit(&c, msg("main", "ping")).unwrap().unwrap().task;
    let owner: String = c
        .query_row(
            "SELECT owner_id FROM owned_tasks WHERE id=?1",
            [task],
            |r| r.get(0),
        )
        .unwrap();
    assert_eq!(owner, "bob");
    assert!(!bob.is_admin());
    assert!(alice.sessions(&c).unwrap().is_empty());
    assert!(alice.events(&c, "main", 0).unwrap().is_empty());
    assert_eq!(bob.sessions(&c).unwrap(), ["main"]);
}

#[test]
fn retries_are_local_to_the_verified_subject_and_session() {
    let (c, alice, bob) = setup();
    let a = alice.submit(&c, msg("main", "ping")).unwrap().unwrap();
    let b = bob.submit(&c, msg("main", "MVP")).unwrap().unwrap();
    assert!(!a.duplicate && !b.duplicate);
    assert_ne!(a.task, b.task);
    let retry = alice.submit(&c, msg("main", "ping")).unwrap().unwrap();
    assert!(retry.duplicate);
    assert_eq!(retry.task, a.task);
    assert!(alice.submit(&c, msg("main", "MVP")).unwrap().is_none());
    assert!(bob.submit(&c, msg("main", "ping")).unwrap().is_none());
    for (user, task) in [(&alice, a.task), (&bob, b.task)] {
        let events = user.events(&c, "main", 0).unwrap();
        assert_eq!(events.len(), 3);
        assert!(events.iter().all(|e| e.task == task && e.session == "main"));
    }
}

#[test]
fn replay_filters_owner_before_applying_cursor_and_page_limit() {
    let (c, alice, bob) = setup();
    for i in 0..44 {
        let mut input = msg("main", "ping");
        input.request_id = i.to_string();
        alice.submit(&c, input).unwrap().unwrap();
    }
    let b = bob.submit(&c, msg("main", "MVP")).unwrap().unwrap();
    let visible = bob.events(&c, "main", 0).unwrap();
    assert_eq!(visible.len(), 3);
    assert!(visible.iter().all(|e| e.task == b.task));
    let first = alice.events(&c, "main", 0).unwrap();
    assert_eq!(first.len(), 128);
    let after = first.last().unwrap().seq;
    let remainder = alice.events(&c, "main", after).unwrap();
    assert_eq!(remainder.len(), 4);
    assert!(remainder.iter().all(|e| e.seq > after && e.task != b.task));
    assert!(alice
        .events(&c, "main", remainder.last().unwrap().seq)
        .unwrap()
        .is_empty());
}

#[test]
fn admin_cannot_read_by_another_users_internal_storage_key() {
    let (c, alice, bob) = setup();
    bob.submit(&c, msg("private", "ping")).unwrap().unwrap();
    let key: String = c
        .query_row(
            "SELECT storage_key FROM owned_sessions WHERE owner_id='bob'",
            [],
            |r| r.get(0),
        )
        .unwrap();
    assert!(alice.events(&c, "private", 0).unwrap().is_empty());
    assert!(alice.events(&c, &key, 0).unwrap().is_empty());
    assert!(alice.sessions(&c).unwrap().is_empty());
    let count: i64 = c
        .query_row("SELECT COUNT(*) FROM owned_sessions", [], |r| r.get(0))
        .unwrap();
    assert_eq!(count, 1, "reads must not create new session bindings");
}

#[test]
fn interleaved_worker_results_are_replayed_only_to_their_owner() {
    let (c, alice, bob) = setup();
    let dispatch = |user: &Principal, text| {
        let mut req = msg("main", text);
        req.kind = "dispatch".into();
        user.submit(&c, req).unwrap().unwrap().task
    };
    let a = dispatch(&alice, "TODO: alpha");
    let b = dispatch(&bob, "TODO: beta");
    assert_eq!(db::claim_for(&c, "alice").unwrap().unwrap().id, a);
    assert_eq!(db::claim_for(&c, "bob").unwrap().unwrap().id, b);
    for (task, text) in [(b, "beta"), (a, "alpha")] {
        assert!(db::finish_for(
            &c,
            if task == a { "alice" } else { "bob" },
            task,
            Ok(text.into())
        )
        .unwrap());
    }
    for (user, task, text) in [(&alice, a, "alpha"), (&bob, b, "beta")] {
        let rows = user.events(&c, "main", 0).unwrap();
        assert!(rows.iter().all(|e| e.task == task && e.session == "main"));
        let last = rows.last().unwrap();
        assert_eq!(last.stage, "delivered");
        assert_eq!(last.text, text);
    }
}

#[test]
fn scoped_submit_skips_legacy_and_other_users_ready_replies() {
    let c = Connection::open_in_memory().unwrap();
    c.execute_batch(include_str!("schema.sql")).unwrap();
    c.execute_batch(
        "INSERT INTO tasks VALUES(1,'main','legacy','ask','private',0,'replying');
         INSERT INTO replies(session,task,stage,body,ready) VALUES('main',1,'answer','old',0);",
    )
    .unwrap();
    c.execute_batch(include_str!("../migrations/001_ownership.sql"))
        .unwrap();
    c.execute_batch(
        "INSERT INTO users VALUES('alice','admin'),('bob','user');
         INSERT INTO owned_sessions VALUES('keyB','bob','main');
         INSERT INTO tasks VALUES(2,'keyB','other','ask','ping',0,'replying');
         INSERT INTO replies(session,task,stage,body,ready) VALUES('keyB',2,'answer','pong',0);",
    )
    .unwrap();
    let alice = Principal::from_verified(&c, "alice").unwrap();
    alice.submit(&c, msg("main", "ping")).unwrap().unwrap();
    assert_eq!(
        alice.events(&c, "main", 0).unwrap().last().unwrap().text,
        "pong"
    );
    let remaining: i64 = c
        .query_row(
            "SELECT count(*) FROM replies WHERE task IN (1,2)",
            [],
            |r| r.get(0),
        )
        .unwrap();
    assert_eq!(remaining, 2);
}

#[test]
fn wrong_owner_fails_before_duplicate_receipt_is_returned() {
    let (c, _, bob) = setup();
    bob.submit(&c, msg("main", "ping")).unwrap().unwrap();
    let key: String = c
        .query_row("SELECT storage_key FROM owned_sessions", [], |row| {
            row.get(0)
        })
        .unwrap();
    assert!(db::submit_inner(&c, msg(&key, "ping"), Some("alice")).is_err());
}
