//! Durable, one-hop delegation. An explicit message starts one model turn.
//! Its return wakes only the originating session's speaker, never a new turn.
use crate::{db, placement, storage_error, Failure, Host, Subject};
use axum::{
    extract::{Query, State},
    http::StatusCode,
    Extension, Json,
};
use rusqlite::{params, Connection, OptionalExtension, Result, Transaction};
use serde::Deserialize;
use serde_json::{json, Value};

pub(crate) fn init(c: &Connection) -> Result<()> {
    c.execute_batch(include_str!("children.sql"))
}

const MISSING: Failure = (StatusCode::NOT_FOUND, "未找到会话关系");
const CONFLICT: Failure = (
    StatusCode::CONFLICT,
    "会话已存在、请求编号已使用或执行设置已变更",
);
const INVALID: Failure = (StatusCode::BAD_REQUEST, "请检查会话名、请求编号和消息内容");

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Parent {
    parent: String,
}

pub(crate) async fn list(
    State(host): State<Host>,
    Extension(actor): Extension<Subject>,
    Query(q): Query<Parent>,
) -> std::result::Result<Json<Vec<Value>>, Failure> {
    let uid = actor.0.ok_or(MISSING)?;
    if !db::valid_name(&q.parent) {
        return Err(INVALID);
    }
    host.db
        .call(move |c| {
            let mut stmt = c.prepare(
                "SELECT ch.public_name, e.depth,
           (SELECT min(t.id) FROM tasks t WHERE t.session=e.child
            AND t.kind='model' AND t.status='waiting_model')
           FROM session_children e
           JOIN owned_sessions p ON e.parent=p.storage_key
           JOIN owned_sessions ch ON e.child=ch.storage_key
           WHERE p.owner_id=?1 AND ch.owner_id=?1 AND p.public_name=?2
           ORDER BY ch.public_name",
            )?;
            let rows = stmt.query_map(params![uid, q.parent], |r| {
                Ok(json!({
                    "parent":q.parent,"session":r.get::<_,String>(0)?,
                    "depth":r.get::<_,i64>(1)?,"pending_task":r.get::<_,Option<i64>>(2)?
                }))
            })?;
            rows.collect::<Result<Vec<_>>>()
        })
        .await
        .map(Json)
        .map_err(storage_error)
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Create {
    parent: String,
    session: String,
    request_id: String,
    text: String,
    placement: Option<placement::Expected>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Message {
    from: String,
    to: String,
    request_id: String,
    text: String,
    placement: Option<placement::Expected>,
}

type Receipt = std::result::Result<(StatusCode, Json<Value>), Failure>;

pub(crate) async fn create(
    State(host): State<Host>,
    Extension(actor): Extension<Subject>,
    Json(q): Json<Create>,
) -> Receipt {
    dispatch(
        host,
        actor,
        Message {
            from: q.parent,
            to: q.session,
            request_id: q.request_id,
            text: q.text,
            placement: q.placement,
        },
        true,
    )
    .await
}

pub(crate) async fn send(
    State(host): State<Host>,
    Extension(actor): Extension<Subject>,
    Json(q): Json<Message>,
) -> Receipt {
    dispatch(host, actor, q, false).await
}

async fn dispatch(host: Host, actor: Subject, msg: Message, create: bool) -> Receipt {
    let uid = actor.0.ok_or(MISSING)?;
    if host.model_owner.as_ref() != Some(&uid) {
        return Err((StatusCode::FORBIDDEN, "当前账号未启用模型"));
    }
    if !db::valid_name(&msg.from)
        || !db::valid_name(&msg.to)
        || !db::valid_name(&msg.request_id)
        || msg.from == msg.to
        || msg.text.trim().is_empty()
        || msg.text.len() > 16384
    {
        return Err(INVALID);
    }
    let receipt = host
        .db
        .call(move |c| enqueue(c, &uid, &msg, create))
        .await
        .map_err(storage_error)??;
    host.notify();
    host.work.send_replace(());
    Ok((StatusCode::ACCEPTED, Json(receipt)))
}

// Resolve public names within this owner only. Fresh mappings are created
// inside the same transaction as the edge and both sides of the handoff.
fn key(c: &Connection, uid: &str, name: &str, create: bool) -> Result<Option<String>> {
    let existing = c
        .query_row(
            include_str!("owned_sql/lookup.sql"),
            params![uid, name],
            |r| r.get(0),
        )
        .optional()?;
    if existing.is_some() || !create {
        return Ok(existing);
    }
    c.query_row(
        include_str!("owned_sql/create.sql"),
        params![uid, name],
        |r| r.get(0),
    )
    .optional()
}

fn depth(c: &Connection, key: &str) -> Result<i64> {
    c.query_row(
        "SELECT COALESCE((SELECT depth FROM session_children WHERE child=?1),0)",
        [key],
        |r| r.get(0),
    )
}

fn enqueue(
    c: &Connection,
    uid: &str,
    m: &Message,
    create: bool,
) -> Result<std::result::Result<Value, Failure>> {
    let tx = c.unchecked_transaction()?;
    let Some(from) = key(&tx, uid, &m.from, create)? else {
        return Ok(Err(MISSING));
    };
    let Some(to) = key(&tx, uid, &m.to, create)? else {
        return Ok(Err(MISSING));
    };
    let kind = if create {
        "delegate"
    } else {
        "session_message"
    };
    // request_id is scoped to the authenticated source session across all
    // message types. The receiver's internal ID cannot be submitted by users.
    let old = tx
        .query_row(
            "SELECT CASE WHEN s.kind=?3 AND s.body=?4 AND t.session=?5 AND t.owner_id=?6
            THEN t.id END FROM tasks s LEFT JOIN session_messages m ON m.sender_task=s.id
         LEFT JOIN owned_tasks t ON t.id=m.receiver_task
         WHERE s.session=?1 AND s.request_id=?2",
            params![from, m.request_id, kind, m.text, to, uid],
            |r| r.get::<_, Option<i64>>(0),
        )
        .optional()?;
    if let Some(previous) = old {
        if let Some(task) = previous {
            if !placement::confirmed(&tx, task, m.placement.as_ref())? {
                return Ok(Err(CONFLICT));
            }
        }
        let d = depth(&tx, &to)?;
        return Ok(previous
            .map(|id| json!({"task":id,"session":m.to,"depth":d,"duplicate":true}))
            .ok_or(CONFLICT));
    }
    if create {
        let d = depth(&tx, &from)? + 1;
        if d > 2 {
            return Ok(Err((StatusCode::CONFLICT, "子会话最多两层")));
        }
        let added = tx.execute(
            "INSERT INTO session_children(child,parent,depth)
            SELECT ?1,?2,?3 WHERE NOT EXISTS(SELECT 1 FROM tasks WHERE session=?1)
            AND NOT EXISTS(SELECT 1 FROM session_resources WHERE storage_key=?1)
            AND NOT EXISTS(SELECT 1 FROM session_children WHERE child=?1 OR parent=?1)",
            params![to, from, d],
        )?;
        if added == 0 {
            return Ok(Err(CONFLICT));
        }
        placement::inherit(&tx, &from, &to)?;
        // Only the explicit delegation content is carried into the child.
        // No parent history or personal memory is copied.
        if !crate::resources::put(&tx, uid, &m.to, "memory", "session.md", &m.text)? {
            return Err(rusqlite::Error::InvalidQuery);
        }
    } else if !tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM session_children
        WHERE (parent=?1 AND child=?2) OR (parent=?2 AND child=?1))",
        params![from, to],
        |r| r.get::<_, bool>(0),
    )? {
        return Ok(Err(MISSING));
    }
    tx.execute(
        "INSERT INTO tasks(session,request_id,kind,body,hold_ms,status)
        VALUES(?1,?2,?3,?4,0,'waiting_child')",
        params![from, m.request_id, kind, m.text],
    )?;
    let source = tx.last_insert_rowid();
    tx.execute(
        "INSERT INTO tasks(session,request_id,kind,body,hold_ms,status)
        VALUES(?1,?2,'model',?3,0,'waiting_model')",
        params![to, format!("\u{1f}message:{source}"), m.text],
    )?;
    let task = tx.last_insert_rowid();
    placement::snapshot(&tx, task)?;
    if !placement::confirmed(&tx, task, m.placement.as_ref())? {
        return Ok(Err(CONFLICT));
    }
    tx.execute(
        "INSERT INTO session_messages(sender_task,receiver_task) VALUES(?1,?2)",
        params![source, task],
    )?;
    tx.execute(
        "INSERT INTO events(session,task,at,role,stage,text,progress) VALUES
        (?1,?2,?3,'User',?4,?5,0),
        (?6,?7,?3,'Session','submitted',?5,0),
        (?6,?7,?3,'Host','waiting_model',?8,0)",
        params![
            from,
            source,
            db::now(),
            if create { "delegated" } else { "message_sent" },
            m.text,
            to,
            task,
            m.from
        ],
    )?;
    let d = depth(&tx, &to)?;
    tx.commit()?;
    Ok(Ok(
        json!({"task":task,"session":m.to,"depth":d,"duplicate":false}),
    ))
}

pub(crate) fn return_answer(tx: &Transaction<'_>, owner: &str, id: i64, body: &str) -> Result<()> {
    wake(tx, owner, id, "child_result", body)
}

pub(crate) fn return_failed(tx: &Transaction<'_>, owner: &str, id: i64) -> Result<()> {
    wake(tx, owner, id, "child_failed", "所选节点或模型不可用")
}

pub(crate) fn return_cancelled(tx: &Transaction<'_>, owner: &str, id: i64) -> Result<()> {
    wake(tx, owner, id, "child_cancelled", "已取消该会话任务")
}

fn wake(tx: &Transaction<'_>, owner: &str, id: i64, stage: &str, text: &str) -> Result<()> {
    let Some((source, name)) = tx
        .query_row(
            "SELECT s.id,t.public_name FROM session_messages m
         JOIN owned_tasks s ON m.sender_task=s.id JOIN owned_tasks t ON m.receiver_task=t.id
         WHERE t.id=?1 AND s.owner_id=?2 AND t.owner_id=?2 AND s.status='waiting_child'",
            params![id, owner],
            |r| Ok((r.get::<_, i64>(0)?, r.get::<_, String>(1)?)),
        )
        .optional()?
    else {
        return Ok(());
    };
    tx.execute("UPDATE tasks SET status='returning' WHERE id=?1", [source])?;
    tx.execute(
        "INSERT INTO events(session,task,at,role,stage,text,progress)
        SELECT session,id,?2,'Host','child_wake',?3,100 FROM tasks WHERE id=?1",
        params![source, db::now(), name],
    )?;
    tx.execute(
        "INSERT INTO replies(session,task,stage,body,ready)
        SELECT session,id,?2,?3,?4 FROM tasks WHERE id=?1",
        params![source, stage, text, db::now()],
    )?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn parent_handoff_and_checkpoint_commit_together() -> Result<()> {
        db::Db::open_owned(
            ":memory:",
            &[
                ("alice".into(), "admin".into()),
                ("bob".into(), "user".into()),
            ],
        )?
        .call(|c| {
            let m = Message {
                from: "main".into(),
                to: "Reviewer".into(),
                request_id: "r".into(),
                text: "notes".into(),
                placement: None,
            };
            for uid in ["alice", "bob"] {
                assert_eq!(enqueue(c, uid, &m, true)?.unwrap()["duplicate"], false);
            }
            let job = db::next_model(c, "bob")?.unwrap();
            c.execute_batch(
                "CREATE TEMP TRIGGER fail_parent BEFORE INSERT ON replies
                    WHEN NEW.stage='child_result' BEGIN SELECT RAISE(ABORT,'fail parent'); END;",
            )?;
            assert!(db::model_answer(c, "bob", &job, "reply").is_err());
            assert_eq!(
                crate::checkpoint::latest(c, "bob", "Reviewer")?
                    .unwrap()
                    .revision,
                0
            );
            c.execute_batch("DROP TRIGGER fail_parent;")?;
            db::model_answer(c, "bob", &job, "reply")?;
            db::model_answer(c, "bob", &job, "reply")?;
            let events = |uid| crate::Principal::from_verified(c, uid)?.events(c, "main", 0);
            assert_eq!(events("alice")?.len(), 1);
            let rows = events("bob")?;
            assert_eq!(
                rows.iter().map(|r| r.stage.as_str()).collect::<Vec<_>>(),
                ["delegated", "child_wake", "child_result"]
            );
            assert_eq!(rows[2].text, "reply");
            Ok(())
        })
        .await
    }
}
