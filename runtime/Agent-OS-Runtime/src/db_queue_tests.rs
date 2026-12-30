use super::*;
use crate::owned::Principal;

fn accounts() -> Vec<(String, String)> {
    vec![
        ("bob".into(), "user".into()),
        ("alice".into(), "admin".into()),
    ]
}

fn dispatch(c: &Connection, uid: &str) -> i64 {
    Principal::from_verified(c, uid)
        .unwrap()
        .submit(
            c,
            Input {
                session: "main".into(),
                request_id: "same-key".into(),
                kind: "dispatch".into(),
                text: uid.into(),
                hold_ms: 0,
                placement: None,
            },
        )
        .unwrap()
        .unwrap()
        .task
}

#[test]
fn workers_can_only_update_their_own_running_dispatch() {
    let db = Db::open_owned(":memory:", &accounts()).unwrap();
    let c = db.0.lock().unwrap();
    let a = dispatch(&c, "alice");
    let b = dispatch(&c, "bob");
    assert!(progress_for(&c, "alice", a).is_err());
    assert_eq!(claim_for(&c, "bob").unwrap().unwrap().id, b);
    assert!(claim_for(&c, "bob").unwrap().is_none());
    assert_eq!(claim_for(&c, "alice").unwrap().unwrap().id, a);
    assert!(progress_for(&c, "alice", b).is_err());
    assert!(!finish_for(&c, "alice", b, Ok("forged".into())).unwrap());
    progress_for(&c, "bob", b).unwrap();
    assert!(finish_for(&c, "bob", b, Ok("right".into())).unwrap());
    assert!(!finish_for(&c, "bob", b, Err("late".into())).unwrap());
    assert!(progress_for(&c, "bob", b).is_err());
    let rows = Principal::from_verified(&c, "bob")
        .unwrap()
        .events(&c, "main", 0)
        .unwrap();
    assert_eq!(rows.iter().filter(|e| e.stage == "progress").count(), 1);
    assert_eq!(rows.last().unwrap().text, "right");
    assert!(rows.iter().all(|e| e.task == b));
}

#[test]
fn speaker_and_finish_skip_other_users_due_replies() {
    let db = Db::open_owned(":memory:", &accounts()).unwrap();
    let c = db.0.lock().unwrap();
    let a = dispatch(&c, "alice");
    let b = Principal::from_verified(&c, "bob")
        .unwrap()
        .submit(
            &c,
            Input {
                session: "main".into(),
                request_id: "same-key".into(),
                kind: "ask".into(),
                text: "MVP".into(),
                hold_ms: 15000,
                placement: None,
            },
        )
        .unwrap()
        .unwrap()
        .task;
    let at: i64 = c
        .query_row("SELECT ready FROM replies WHERE task=?1", [b], |r| r.get(0))
        .unwrap();
    assert_eq!(speaker_for(&c, "bob").unwrap(), (0, Some(at)));
    assert_eq!(speaker_for(&c, "alice").unwrap(), (0, None));
    c.execute("UPDATE replies SET ready=0 WHERE task=?1", [b])
        .unwrap();
    assert_eq!(claim_for(&c, "alice").unwrap().unwrap().id, a);
    assert!(finish_for(&c, "alice", a, Ok("result".into())).unwrap());
    assert_eq!(speaker_for(&c, "alice").unwrap(), (0, None));
    assert_eq!(speaker_for(&c, "bob").unwrap(), (1, None));
    assert_eq!(speaker_for(&c, "bob").unwrap(), (0, None));
}

#[test]
fn reopen_requires_matching_accounts_before_recovery_and_refuses_legacy() {
    let dir = std::env::temp_dir().join(format!("aos-restart-{}-{}", std::process::id(), now()));
    std::fs::create_dir(&dir).unwrap();
    let file = dir.join("owned.db");
    let path = file.to_str().unwrap();
    let users = accounts();
    let original = {
        let db = Db::open_owned(path, &users).unwrap();
        let c = db.0.lock().unwrap();
        let id = dispatch(&c, "bob");
        assert_eq!(claim_for(&c, "bob").unwrap().unwrap().id, id);
        id
    };
    let mut changed = users.clone();
    changed[0].1 = "admin".into();
    changed[1].1 = "user".into();
    assert!(Db::open_owned(path, &changed).is_err());
    assert!(Db::open_owned(path, &users[1..]).is_err());
    assert!(Db::open(path).is_err());
    {
        let c = Connection::open(path).unwrap();
        assert_eq!(
            c.query_row("SELECT status FROM tasks WHERE id=?1", [original], |r| {
                r.get::<_, String>(0)
            })
            .unwrap(),
            "running"
        );
    }
    {
        let db = Db::open_owned(path, &users).unwrap();
        let c = db.0.lock().unwrap();
        assert!(claim_for(&c, "alice").unwrap().is_none());
        assert_eq!(claim_for(&c, "bob").unwrap().unwrap().id, original);
        assert_eq!(
            c.query_row(
                "SELECT count(*) FROM events WHERE stage='recovered' AND task=?1",
                [original],
                |r| r.get::<_, i64>(0)
            )
            .unwrap(),
            1
        );
    }
    let legacy = dir.join("legacy.db");
    let path = legacy.to_str().unwrap();
    drop(Db::open(path).unwrap());
    let before = std::fs::read(path).unwrap();
    assert!(Db::open_owned(path, &users).is_err());
    assert_eq!(std::fs::read(path).unwrap(), before);
    std::fs::remove_dir_all(dir).unwrap();
}

#[test]
fn only_explicit_model_requests_can_be_resumed_by_their_owner() {
    let db = Db::open_owned(":memory:", &accounts()).unwrap();
    let c = db.0.lock().unwrap();
    let a = Principal::from_verified(&c, "alice").unwrap();
    let submit = |kind: &str| {
        a.submit(
            &c,
            Input {
                session: "main".into(),
                request_id: kind.into(),
                kind: kind.into(),
                text: "synthetic question".into(),
                hold_ms: 0,
                placement: None,
            },
        )
        .unwrap()
        .unwrap()
        .task
    };
    let historical = submit("ask");
    assert!(next_model(&c, "alice").unwrap().is_none());
    let task = submit("model");
    let turn = next_model(&c, "alice").unwrap().unwrap();
    assert_eq!(turn.id, task);
    assert!(next_model(&c, "bob").unwrap().is_none());
    assert!(model_answer(&c, "bob", &turn, "wrong").is_err());
    let other = ModelTurn {
        id: historical,
        ..turn.clone()
    };
    assert!(model_answer(&c, "alice", &other, "wrong").is_err());
    model_answer(&c, "alice", &turn, "right").unwrap();
    assert!(model_answer(&c, "alice", &turn, "late").is_err());
    assert!(next_model(&c, "alice").unwrap().is_none());
    let events = a.events(&c, "main", 0).unwrap();
    assert_eq!(events.iter().filter(|e| e.stage == "answer").count(), 1);
    assert_eq!(events.last().unwrap().text, "right");
}

#[test]
fn checkpoint_and_reply_are_atomic_and_idempotent() -> Result<()> {
    let db = Db::open_owned(":memory:", &accounts())?;
    let c = db.0.lock().unwrap();
    let bob = Principal::from_verified(&c, "bob")?;
    let submit = |key: &str| {
        bob.submit(
            &c,
            Input {
                session: "main".into(),
                request_id: key.into(),
                kind: "model".into(),
                text: "question".into(),
                hold_ms: 0,
                placement: None,
            },
        )
    };
    submit("one")?;
    crate::resources::put(&c, "bob", "main", "artifact", "review.md", "initial")?;
    let first = next_model(&c, "bob")?.unwrap();
    let latest = || {
        crate::checkpoint::latest(&c, "bob", "main")
            .unwrap()
            .unwrap()
    };
    let answers = || {
        bob.events(&c, "main", 0)
            .unwrap()
            .iter()
            .filter(|e| e.stage == "answer")
            .count()
    };
    // A failure after saving the checkpoint must roll back the entire turn.
    c.execute_batch(
        "CREATE TEMP TRIGGER fail_queue BEFORE INSERT ON replies
         BEGIN SELECT RAISE(ABORT, 'queue failed'); END;",
    )?;
    assert!(model_answer(&c, "bob", &first, "one").is_err());
    assert_eq!(latest().revision, 0);
    assert_eq!(next_model(&c, "bob")?.unwrap().id, first.id);
    assert_eq!(answers(), 0);
    c.execute_batch("DROP TRIGGER fail_queue;")?;

    crate::resources::put(&c, "bob", "main", "artifact", "review.md", "edited")?;
    model_answer(&c, "bob", &first, "one")?;
    assert_eq!(latest().review_md.as_deref(), Some("initial"));
    assert_eq!(answers(), 1);

    submit("two")?;
    let second = next_model(&c, "bob")?.unwrap();
    let stale = ModelTurn {
        base: 0,
        ..second.clone()
    };
    assert!(model_answer(&c, "bob", &stale, "stale").is_err());
    assert_eq!(latest().revision, 1);
    model_answer(&c, "bob", &second, "two")?;
    model_answer(&c, "bob", &first, "one")?;
    assert!(model_answer(&c, "alice", &first, "one").is_err());
    assert!(model_answer(&c, "bob", &first, "changed").is_err());
    assert_eq!(answers(), 2);
    assert_eq!(latest().review_md.as_deref(), Some("edited"));

    submit("three")?;
    let third = next_model(&c, "bob")?.unwrap();
    assert!(third.review_md.is_none());
    model_answer(&c, "bob", &third, "three")?;
    assert_eq!(latest().revision, 3);
    assert_eq!(latest().review_md.as_deref(), Some("edited"));
    Ok(())
}
