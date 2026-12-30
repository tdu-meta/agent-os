use crate::db::*;
use rusqlite::Connection;
fn fresh() -> Connection {
    let c = Connection::open_in_memory().unwrap();
    c.execute_batch(include_str!("schema.sql")).unwrap();
    c
}
fn msg(session: &str, key: &str, kind: &str, text: &str, hold: i64) -> Input {
    Input {
        session: session.into(),
        request_id: key.into(),
        kind: kind.into(),
        text: text.into(),
        hold_ms: hold,
        placement: None,
    }
}
fn start(c: &Connection) -> i64 {
    let r = submit(c, msg("A", "one", "dispatch", "TODO: review", 0))
        .unwrap()
        .unwrap();
    assert_eq!(claim(c).unwrap().unwrap().id, r.task);
    r.task
}
fn trace(c: &Connection, s: &str) -> Vec<String> {
    events(c, s, 0)
        .unwrap()
        .into_iter()
        .map(|e| e.stage)
        .collect()
}
#[test]
fn background_allows_fast_answer_and_only_one_return() {
    let c = fresh();
    let id = start(&c);
    submit(&c, msg("A", "q", "ask", "MVP 是什么意思？", 0)).unwrap();
    assert_eq!(trace(&c, "A").last().unwrap(), "answer");
    assert!(finish(&c, id, Ok("1. review".into())).unwrap());
    assert!(!finish(&c, id, Ok("another".into())).unwrap());
    assert_eq!(
        trace(&c, "A"),
        [
            "submitted",
            "registered",
            "dispatched",
            "ack",
            "running",
            "submitted",
            "answer_queued",
            "answer",
            "returned",
            "callback_queued",
            "delivered"
        ]
    );
}
#[test]
fn duplicate_is_idempotent_conflict_is_rejected() {
    let c = fresh();
    let id = start(&c);
    let input = msg("A", "one", "dispatch", "TODO: review", 0);
    let again = submit(&c, input.clone()).unwrap().unwrap();
    assert!(again.duplicate);
    assert_eq!(id, again.task);
    assert!(submit(
        &c,
        Input {
            text: "other".into(),
            ..input
        }
    )
    .unwrap()
    .is_none());
    assert!(claim(&c).unwrap().is_none());
    assert_eq!(trace(&c, "A").len(), 5);
}
#[test]
fn busy_speaker_is_local_to_one_session() {
    let c = fresh();
    let id = start(&c);
    submit(&c, msg("A", "q", "ask", "ping", 15000)).unwrap();
    finish(&c, id, Ok("a".into())).unwrap();
    assert_eq!(trace(&c, "A").last().unwrap(), "callback_queued");
    submit(&c, msg("B", "q", "ask", "ping", 0)).unwrap();
    assert_eq!(trace(&c, "B"), ["submitted", "answer_queued", "answer"]);
    c.execute("UPDATE replies SET ready=0", []).unwrap();
    assert_eq!(flush(&c).unwrap(), 2);
    assert!(trace(&c, "A").ends_with(&["answer".into(), "delivered".into()]));
    assert_eq!(flush(&c).unwrap(), 0);
}
#[test]
fn cursor_replay_and_failure() {
    let c = fresh();
    let id = start(&c);
    let seq = events(&c, "A", 0).unwrap().last().unwrap().seq;
    finish(&c, id, Err("输入缺失".into())).unwrap();
    let tail = events(&c, "A", seq).unwrap();
    assert_eq!(tail.len(), 3);
    assert_eq!(tail[2].stage, "failed");
    assert!(tail[2].text.contains("输入缺失"));
    assert!(events(&c, "B", 0).unwrap().is_empty());
}
#[test]
fn unknown_question_waits_without_blocking_others() {
    let c = fresh();
    submit(&c, msg("A", "q", "ask", "总结昨天的会议", 0)).unwrap();
    assert_eq!(trace(&c, "A").last().unwrap(), "waiting_model");
    let id = start(&c);
    finish(&c, id, Ok("a".into())).unwrap();
    assert_eq!(trace(&c, "A").last().unwrap(), "delivered");
}
#[test]
fn validation_is_bounded() {
    assert!(!msg("", "x", "ask", "ping", 0).valid());
    assert!(!msg("s", "x", "ask", "ping", -1).valid());
    assert!(!msg("s", "x", "dispatch", "x", 3000).valid());
    assert!(!msg("s", "x", "ask", &"b".repeat(17000), 0).valid());
    assert!(msg("主会话", "id", "dispatch", "待办：复盘", 0).valid());
}
