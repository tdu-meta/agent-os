use rusqlite::{params, Connection, OptionalExtension, Result};
use serde::{Deserialize, Serialize};
use std::{
    sync::{Arc, Mutex},
    time::{Duration, SystemTime, UNIX_EPOCH},
};

#[derive(Clone)]
pub struct Db(Arc<Mutex<Connection>>);

#[derive(Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Input {
    pub session: String,
    pub request_id: String,
    pub kind: String,
    pub text: String,
    #[serde(default)]
    pub hold_ms: i64,
    pub placement: Option<crate::placement::Expected>,
}
impl Input {
    pub fn valid(&self) -> bool {
        (self.placement.is_none() || self.kind == "model")
            && valid_name(&self.session)
            && valid_name(&self.request_id)
            && !self.text.trim().is_empty()
            && self.text.len() <= 16384
            && match self.kind.as_str() {
                "dispatch" | "model" => self.hold_ms == 0,
                "ask" => (0..=15000).contains(&self.hold_ms),
                "remind" => (1..=86_400_000).contains(&self.hold_ms),
                _ => false,
            }
    }
}
pub fn valid_name(x: &str) -> bool {
    !x.is_empty() && x.trim() == x && x.len() <= 128 && !x.chars().any(char::is_control)
}
#[derive(Serialize, Debug)]
pub struct Event {
    pub seq: i64,
    pub session: String,
    pub task: i64,
    pub at: i64,
    pub role: String,
    pub stage: String,
    pub text: String,
    pub progress: i64,
}
#[derive(Debug, Serialize)]
pub struct Receipt {
    pub task: i64,
    pub duplicate: bool,
}

#[derive(Debug)]
pub struct Job {
    pub id: i64,
    pub input: String,
}

pub fn now() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_millis() as i64
}
impl Db {
    pub fn open(path: &str) -> Result<Self> {
        let conn = Connection::open(path)?;
        conn.busy_timeout(Duration::from_secs(3))?;
        // Check before running schema setup or recovery. Anonymous 0.1 routes
        // have no authenticated subject and cannot serve a migrated file.
        if conn.query_row(include_str!("owned_sql/detect.sql"), [], |r| {
            r.get::<_, bool>(0)
        })? {
            return Err(rusqlite::Error::InvalidQuery);
        }
        conn.execute_batch(include_str!("schema.sql"))?;
        recover(&conn)?;
        Ok(Self(Arc::new(Mutex::new(conn))))
    }
    /// The caller holds the Host lock. Never upgrade or adopt an existing
    /// single-user store, even when the supplied account list looks valid.
    pub fn open_owned(path: &str, users: &[(String, String)]) -> Result<Self> {
        const OWNED_ID: i32 = 0x414f5301; // AOS, owned schema v1
        let mut expected = users.to_vec();
        expected.sort();
        if expected.iter().filter(|(_, role)| role == "admin").count() != 1
            || expected
                .iter()
                .any(|(id, role)| !valid_name(id) || !matches!(role.as_str(), "admin" | "user"))
            || expected.windows(2).any(|pair| pair[0].0 == pair[1].0)
        {
            return Err(rusqlite::Error::InvalidQuery);
        }

        let conn = Connection::open_with_flags(
            path,
            rusqlite::OpenFlags::SQLITE_OPEN_READ_WRITE | rusqlite::OpenFlags::SQLITE_OPEN_CREATE,
        )?;
        conn.busy_timeout(Duration::from_secs(3))?;
        conn.execute_batch("PRAGMA foreign_keys=ON; PRAGMA synchronous=FULL;")?;
        let marker: i32 = conn.query_row("PRAGMA application_id", [], |row| row.get(0))?;
        let empty: bool = conn.query_row(
            "SELECT NOT EXISTS(SELECT 1 FROM sqlite_master)",
            [],
            |row| row.get(0),
        )?;
        if empty && marker == 0 {
            conn.execute_batch(include_str!("schema.sql"))?;
            conn.execute_batch(include_str!("../migrations/001_ownership.sql"))?;
            let tx = conn.unchecked_transaction()?;
            for (id, role) in &expected {
                tx.execute(
                    "INSERT INTO users(user_id,role) VALUES(?1,?2)",
                    params![id, role],
                )?;
            }
            tx.pragma_update(None, "application_id", OWNED_ID)?;
            tx.commit()?;
        } else if marker != OWNED_ID {
            return Err(rusqlite::Error::InvalidQuery);
        }

        let tx = conn.unchecked_transaction()?;
        let actual = tx
            .prepare("SELECT user_id,role FROM users ORDER BY user_id")?
            .query_map([], |r| Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?)))?
            .collect::<Result<Vec<_>>>()?;
        if expected != actual {
            return Err(rusqlite::Error::InvalidQuery);
        }
        crate::resources::init(&tx)?;
        tx.execute_batch(include_str!("checkpoint_sql/schema.sql"))?;
        crate::children::init(&tx)?;
        crate::placement::init(&tx)?;
        tx.execute_batch(
            "CREATE TABLE IF NOT EXISTS scheduled_jobs (
            task INTEGER PRIMARY KEY REFERENCES tasks(id), due INTEGER NOT NULL
        ); CREATE INDEX IF NOT EXISTS jobs_due ON scheduled_jobs(due);",
        )?;
        for (owner, _) in &expected {
            let ids = tx
                .prepare(include_str!("queue_sql/recover.sql"))?
                .query_map([owner], |r| r.get::<_, i64>(0))?
                .collect::<Result<Vec<_>>>()?;
            for id in ids {
                log(
                    &tx,
                    id,
                    "Host",
                    "recovered",
                    "Host 重启，重新排入只读示例任务",
                    0,
                )?;
            }
            flush_for(&tx, now(), Some(owner))?;
        }
        tx.commit()?;
        Ok(Self(Arc::new(Mutex::new(conn))))
    }

    // One local writer. SQLite and filesystem waits stay off async executor threads.
    pub async fn call<T, F>(&self, f: F) -> Result<T>
    where
        F: FnOnce(&Connection) -> Result<T> + Send + 'static,
        T: Send + 'static,
    {
        let db = self.0.clone();
        tokio::task::spawn_blocking(move || {
            let conn = db.lock().unwrap_or_else(|err| err.into_inner());
            f(&conn)
        })
        .await
        .map_err(|_| rusqlite::Error::InvalidQuery)?
    }
}

// The origin is always looked up from the committed request, never supplied by a worker.
fn log(c: &Connection, id: i64, role: &str, stage: &str, text: &str, progress: i64) -> Result<()> {
    c.execute(
        "INSERT INTO events(session,task,at,role,stage,text,progress)
       SELECT session,id,?2,?3,?4,?5,?6 FROM tasks WHERE id=?1",
        params![id, now(), role, stage, text, progress],
    )?;
    Ok(())
}
fn queue(c: &Connection, id: i64, stage: &str, body: &str, ready: i64) -> Result<()> {
    c.execute(
        "INSERT INTO replies(session,task,stage,body,ready)
       SELECT session,id,?2,?3,?4 FROM tasks WHERE id=?1",
        params![id, stage, body, ready],
    )?;
    Ok(())
}

// None means a conflicting reuse of an idempotency key.
pub fn submit(c: &Connection, input: Input) -> Result<Option<Receipt>> {
    submit_inner(c, input, None)
}

pub(super) fn submit_inner(
    c: &Connection,
    input: Input,
    owner: Option<&str>,
) -> Result<Option<Receipt>> {
    let tx = c.unchecked_transaction()?;
    // Validate the binding in the same transaction, before even the retry lookup.
    if let Some(uid) = owner {
        let bound: bool = tx.query_row(
            include_str!("owned_sql/owns.sql"),
            params![uid, input.session],
            |row| row.get(0),
        )?;
        if !bound {
            return Err(rusqlite::Error::InvalidQuery);
        }
    }
    let old = tx
        .query_row(
            "SELECT id,kind,body,hold_ms FROM tasks WHERE session=?1 AND request_id=?2",
            params![input.session, input.request_id],
            |r| {
                Ok((
                    r.get::<_, i64>(0)?,
                    r.get::<_, String>(1)?,
                    r.get::<_, String>(2)?,
                    r.get::<_, i64>(3)?,
                ))
            },
        )
        .optional()?;
    if let Some((id, k, body, ms)) = old {
        if owner.is_some()
            && input.kind == "model"
            && !crate::placement::confirmed(&tx, id, input.placement.as_ref())?
        {
            return Ok(None);
        }
        return Ok(
            (k == input.kind && body == input.text && ms == input.hold_ms).then_some(Receipt {
                task: id,
                duplicate: true,
            }),
        );
    }
    let answer = if input.kind == "ask" {
        crate::demo::answer(&input.text)
    } else {
        None
    };
    let status = if input.kind == "remind" {
        "scheduled"
    } else if input.kind == "dispatch" {
        "pending"
    } else if answer.is_some() {
        "replying"
    } else {
        "waiting_model"
    };
    tx.execute(
        "INSERT INTO tasks(session,request_id,kind,body,hold_ms,status) VALUES(?1,?2,?3,?4,?5,?6)",
        params![
            input.session,
            input.request_id,
            input.kind,
            input.text,
            input.hold_ms,
            status
        ],
    )?;
    let id = tx.last_insert_rowid();
    if owner.is_some() && input.kind == "model" {
        crate::placement::snapshot(&tx, id)?;
        if !crate::placement::confirmed(&tx, id, input.placement.as_ref())? {
            return Ok(None);
        }
    }
    log(&tx, id, "User", "submitted", &input.text, 0)?;
    if input.kind == "dispatch" {
        log(&tx, id, "Host", "registered", "已登记任务和原会话", 0)?;
        log(
            &tx,
            id,
            "Host",
            "dispatched",
            "已进入 Worker 队列，主会话可继续接收消息",
            0,
        )?;
        queue(
            &tx,
            id,
            "ack",
            "已接手，后台整理中。你可以继续提问。",
            now(),
        )?;
    } else if input.kind == "remind" {
        tx.execute(
            "INSERT INTO scheduled_jobs(task,due) VALUES(?1,?2)",
            params![id, now() + input.hold_ms],
        )?;
        log(&tx, id, "Host", "scheduled", "提醒已登记", 0)?;
    } else if input.kind == "model" {
        log(
            &tx,
            id,
            "Host",
            "waiting_model",
            "问题已保存，等待本地模型直答",
            0,
        )?;
    } else if let Some(text) = answer {
        log(
            &tx,
            id,
            "Talker",
            "answer_queued",
            "本地直答已排入当前会话",
            0,
        )?;
        queue(&tx, id, "answer", text, now() + input.hold_ms)?;
    } else {
        log(
            &tx,
            id,
            "Host",
            "waiting_model",
            "已保存问题，等待模型。当前原型未连接模型，可用「MVP 是什么意思？」测试本地直答。",
            0,
        )?;
    }
    flush_for(&tx, now(), owner)?;
    tx.commit()?;
    Ok(Some(Receipt {
        task: id,
        duplicate: false,
    }))
}

fn recover(c: &Connection) -> Result<()> {
    let tx = c.unchecked_transaction()?;
    let mut stmt = tx.prepare("SELECT id FROM tasks WHERE status='running' ORDER BY id")?;
    let ids = stmt
        .query_map([], |r| r.get::<_, i64>(0))?
        .collect::<Result<Vec<_>>>()?;
    drop(stmt);
    for id in ids {
        tx.execute("UPDATE tasks SET status='pending' WHERE id=?1", [id])?;
        log(
            &tx,
            id,
            "Host",
            "recovered",
            "Host 重启，重新排入只读示例任务",
            0,
        )?;
    }
    flush_inner(&tx, now())?;
    tx.commit()
}
fn log_running(c: &Connection, job: &Job) -> Result<()> {
    let text = if crate::compute::input(&job.input).is_some() {
        "等待 Compute node 回传"
    } else {
        "同机 Worker 已接手"
    };
    log(c, job.id, "Worker", "running", text, 10)
}

pub fn claim(c: &Connection) -> Result<Option<Job>> {
    let tx = c.unchecked_transaction()?;
    let job = tx
        .query_row(
            "SELECT id,body FROM tasks WHERE status='pending' ORDER BY id LIMIT 1",
            [],
            |r| {
                Ok(Job {
                    id: r.get(0)?,
                    input: r.get(1)?,
                })
            },
        )
        .optional()?;
    if let Some(ref j) = job {
        tx.execute("UPDATE tasks SET status='running' WHERE id=?1", [j.id])?;
        log_running(&tx, j)?;
    }
    tx.commit()?;
    Ok(job)
}

pub fn claim_for(c: &Connection, owner: &str) -> Result<Option<Job>> {
    let tx = c.unchecked_transaction()?;
    let job = tx
        .query_row(include_str!("queue_sql/claim.sql"), [owner], |r| {
            Ok(Job {
                id: r.get(0)?,
                input: r.get(1)?,
            })
        })
        .optional()?;
    if let Some(ref j) = job {
        log_running(&tx, j)?;
    }
    tx.commit()?;
    Ok(job)
}

// Check and apply in one transaction. The Host retains the authenticated
// owner alongside each job; no destination comes from the child process.
fn running_for(c: &Connection, owner: &str, id: i64) -> Result<bool> {
    c.query_row(
        "SELECT EXISTS(SELECT 1 FROM owned_tasks t JOIN users u ON u.user_id=t.owner_id
        WHERE t.owner_id=?1 AND t.id=?2 AND t.kind='dispatch' AND t.status='running')",
        params![owner, id],
        |r| r.get(0),
    )
}

pub fn progress_for(c: &Connection, owner: &str, id: i64) -> Result<()> {
    let tx = c.unchecked_transaction()?;
    if !running_for(&tx, owner, id)? {
        return Err(rusqlite::Error::InvalidQuery);
    }
    progress(&tx, id)?;
    tx.commit()
}

pub fn branch_progress(c: &Connection, id: i64, label: &str) -> Result<()> {
    let text = format!("Worker {label} 正在整理子任务");
    c.execute(
        "INSERT INTO events(session,task,at,role,stage,text,progress)
         SELECT session,id,?2,'Worker','progress',?3,50 FROM tasks
         WHERE id=?1 AND kind='dispatch' AND status='running'",
        params![id, now(), text],
    )?;
    Ok(())
}

pub fn compute_progress(c: &Connection, owner: Option<&str>, id: i64) -> Result<()> {
    let tx = c.unchecked_transaction()?;
    if let Some(uid) = owner {
        if !running_for(&tx, uid, id)? {
            return Err(rusqlite::Error::InvalidQuery);
        }
    }
    tx.execute(
        "INSERT INTO events(session,task,at,role,stage,text,progress)
      SELECT session,id,?2,'Worker','progress','Compute node 正在整理待办',50 FROM tasks
      WHERE id=?1 AND kind='dispatch' AND status='running'
      AND NOT EXISTS(SELECT 1 FROM events WHERE task=?1 AND stage='progress')",
        params![id, now()],
    )?;
    tx.commit()
}

pub fn progress(c: &Connection, id: i64) -> Result<()> {
    log(
        c,
        id,
        "Worker",
        "progress",
        "正在整理标记为「待办」或 TODO 的条目",
        50,
    )
}
pub fn finish(
    c: &Connection,
    id: i64,
    result: std::result::Result<String, String>,
) -> Result<bool> {
    finish_inner(c, None, id, result)
}

pub fn finish_for(
    c: &Connection,
    owner: &str,
    id: i64,
    result: std::result::Result<String, String>,
) -> Result<bool> {
    finish_inner(c, Some(owner), id, result)
}

fn finish_inner(
    c: &Connection,
    owner: Option<&str>,
    id: i64,
    result: std::result::Result<String, String>,
) -> Result<bool> {
    let tx = c.unchecked_transaction()?;
    if let Some(uid) = owner {
        if !running_for(&tx, uid, id)? {
            return Ok(false);
        }
    }
    if tx.execute(
        "UPDATE tasks SET status='returning' WHERE id=?1 AND status='running'",
        [id],
    )? == 0
    {
        return Ok(false);
    }
    let (stage, body, progress) = match result {
        Ok(v) => ("delivered", v, 100),
        Err(e) => ("failed", format!("任务未完成。{e}"), 0),
    };
    log(
        &tx,
        id,
        "Worker",
        "returned",
        "已向 Host 交还执行结果",
        progress,
    )?;
    log(
        &tx,
        id,
        "Host",
        "callback_queued",
        "回调排入原会话，等待发言",
        progress,
    )?;
    queue(&tx, id, stage, &body, now())?;
    flush_for(&tx, now(), owner)?;
    tx.commit()?;
    Ok(true)
}
// Only the first pending reply in each session is eligible. One busy speaker cannot
// block another session. Delivery means committed to the event log, not network ACK.
fn flush_inner(c: &Connection, at: i64) -> Result<usize> {
    flush_for(c, at, None)
}

fn flush_for(c: &Connection, at: i64, owner: Option<&str>) -> Result<usize> {
    let mut delivered = 0;
    let read = |r: &rusqlite::Row<'_>| {
        Ok((
            r.get::<_, i64>(0)?,
            r.get::<_, i64>(1)?,
            r.get::<_, String>(2)?,
            r.get::<_, String>(3)?,
        ))
    };
    loop {
        let next = match owner {
            Some(uid) => c.query_row(include_str!("queue_sql/ready.sql"), params![uid, at], read),
            None => c.query_row(
                "SELECT n,task,stage,body FROM replies r WHERE ready<=?1
          AND NOT EXISTS(SELECT 1 FROM replies p WHERE p.session=r.session AND p.n<r.n)
          ORDER BY n LIMIT 1",
                [at],
                read,
            ),
        }
        .optional()?;
        let Some((n, id, stage, body)) = next else {
            break;
        };
        let pct = if stage == "failed" || stage == "ack" {
            0
        } else {
            100
        };
        log(c, id, "Talker", &stage, &body, pct)?;
        if stage != "ack" {
            c.execute(
                "UPDATE tasks SET status=?2 WHERE id=?1",
                params![id, if stage == "failed" { "failed" } else { "done" }],
            )?;
        }
        c.execute("DELETE FROM replies WHERE n=?1", [n])?;
        delivered += 1;
    }
    Ok(delivered)
}
pub fn flush(c: &Connection) -> Result<usize> {
    let tx = c.unchecked_transaction()?;
    let n = flush_inner(&tx, now())?;
    tx.commit()?;
    Ok(n)
}
pub fn speaker_for(c: &Connection, owner: &str) -> Result<(usize, Option<i64>)> {
    let tx = c.unchecked_transaction()?;
    // A future reminder must not occupy a turn in the session FIFO.
    // Move it into the callback queue atomically, only once its deadline arrives.
    let at = now();
    let due = tx
        .prepare(
            "SELECT j.task,t.body FROM scheduled_jobs j JOIN owned_tasks t ON t.id=j.task
        WHERE t.owner_id=?1 AND t.kind='remind' AND t.status='scheduled' AND j.due<=?2
        ORDER BY j.due,j.task",
        )?
        .query_map(params![owner, at], |r| {
            Ok((r.get::<_, i64>(0)?, r.get::<_, String>(1)?))
        })?
        .collect::<Result<Vec<_>>>()?;
    let fired = !due.is_empty();
    for (id, body) in due {
        tx.execute("DELETE FROM scheduled_jobs WHERE task=?1", [id])?;
        tx.execute("UPDATE tasks SET status='returning' WHERE id=?1", [id])?;
        log(
            &tx,
            id,
            "Host",
            "callback_queued",
            "提醒到期，已排入原会话",
            100,
        )?;
        queue(&tx, id, "delivered", &body, at)?;
    }
    let n = flush_for(&tx, at, Some(owner))?;
    let next: Option<i64> =
        tx.query_row(include_str!("queue_sql/wakeup.sql"), [owner], |r| r.get(0))?;
    let timer: Option<i64> = tx.query_row(
        "SELECT min(j.due) FROM scheduled_jobs j JOIN owned_tasks t ON t.id=j.task
         WHERE t.owner_id=?1 AND t.kind='remind' AND t.status='scheduled'",
        [owner],
        |r| r.get(0),
    )?;
    tx.commit()?;
    Ok((
        n.max(usize::from(fired)),
        next.into_iter().chain(timer).min(),
    ))
}

pub fn events(c: &Connection, session: &str, after: i64) -> Result<Vec<Event>> {
    let mut stmt=c.prepare("SELECT seq,session,task,at,role,stage,text,progress FROM events WHERE session=?1 AND seq>?2 ORDER BY seq LIMIT 128")?;
    let rows = stmt.query_map(params![session, after], |r| {
        Ok(Event {
            seq: r.get(0)?,
            session: r.get(1)?,
            task: r.get(2)?,
            at: r.get(3)?,
            role: r.get(4)?,
            stage: r.get(5)?,
            text: r.get(6)?,
            progress: r.get(7)?,
        })
    })?;
    rows.collect()
}
pub fn sessions(c: &Connection) -> Result<Vec<String>> {
    let mut stmt =
        c.prepare("SELECT session FROM events GROUP BY session ORDER BY MAX(seq) DESC")?;
    let rows = stmt.query_map([], |r| r.get(0))?;
    rows.collect()
}

// Bind the turn to the authenticated session and its revision before inference.
// Edits made while a request is in flight belong to the next turn.
#[derive(Clone)]
pub struct ModelTurn {
    pub id: i64,
    pub input: String,
    session: String,
    base: i64,
    session_note: Option<String>,
    review_md: Option<String>,
}

pub fn next_model(c: &Connection, owner: &str) -> Result<Option<ModelTurn>> {
    let Some((id, input, session)) = c
        .query_row(
            "SELECT id,body,public_name FROM owned_tasks WHERE owner_id=?1 AND kind='model'
        AND status='waiting_model' ORDER BY id LIMIT 1",
            [owner],
            |r| Ok((r.get(0)?, r.get(1)?, r.get::<_, String>(2)?)),
        )
        .optional()?
    else {
        return Ok(None);
    };
    let previous =
        crate::checkpoint::latest(c, owner, &session)?.ok_or(rusqlite::Error::InvalidQuery)?;
    // Persist only changed text. SQL NULL retains the preceding revision's value.
    let delta = |kind, name, old: Option<String>| {
        let current = crate::resources::get(c, owner, &session, kind, name)?;
        Ok::<_, rusqlite::Error>(current.filter(|value| Some(value) != old.as_ref()))
    };
    Ok(Some(ModelTurn {
        id,
        input,
        base: previous.revision,
        session_note: delta("memory", "session.md", previous.session_note)?,
        review_md: delta("artifact", "review.md", previous.review_md)?,
        session,
    }))
}

// Linearize cancellation with checkpoint commit. An in-flight provider may
// already have received input, but its late reply can no longer be committed.
pub fn cancel_model(c: &Connection, owner: &str, session: &str, id: i64) -> Result<bool> {
    let tx = c.unchecked_transaction()?;
    if tx.execute(
        "UPDATE tasks SET status='cancelled'
      WHERE id=?3 AND kind='model' AND status='waiting_model' AND EXISTS
      (SELECT 1 FROM owned_tasks WHERE owner_id=?1 AND public_name=?2 AND id=?3)",
        params![owner, session, id],
    )? != 1
    {
        return Ok(false);
    }
    log(
        &tx,
        id,
        "Host",
        "cancelled",
        "任务已取消，迟到的结果将被丢弃",
        100,
    )?;
    crate::children::return_cancelled(&tx, owner, id)?;
    flush_for(&tx, now(), Some(owner))?;
    tx.commit()?;
    Ok(true)
}

pub fn model_answer(c: &Connection, owner: &str, turn: &ModelTurn, body: &str) -> Result<()> {
    let tx = c.unchecked_transaction()?;
    let id = turn.id;
    let values = params![
        owner,
        turn.session,
        id,
        turn.base,
        body,
        turn.session_note,
        turn.review_md
    ];
    if tx.execute(include_str!("checkpoint_sql/save.sql"), values)? == 0 {
        // Cancellation won the race. Discard the late result without retrying.
        if tx.query_row(
            "SELECT EXISTS(SELECT 1 FROM owned_tasks WHERE owner_id=?1 AND public_name=?2
             AND id=?3 AND kind='model' AND status='cancelled')",
            params![owner, turn.session, id],
            |row| row.get::<_, bool>(0),
        )? {
            return tx.commit();
        }
        // Only an exact replay succeeds. It must never enqueue a second answer.
        tx.query_row(include_str!("checkpoint_sql/verify.sql"), values, |r| {
            r.get::<_, i64>(0)
        })?;
        return tx.commit();
    }
    if tx.execute(
        "UPDATE tasks SET status='replying' WHERE id=?1 AND kind='model'
        AND status='waiting_model' AND id IN (SELECT id FROM owned_tasks WHERE owner_id=?2)",
        params![id, owner],
    )? != 1
    {
        return Err(rusqlite::Error::InvalidQuery);
    }
    log(&tx, id, "Talker", "answer_queued", "本地模型已返回", 0)?;
    queue(&tx, id, "answer", body, now())?;
    crate::children::return_answer(&tx, owner, id, body)?;
    flush_for(&tx, now(), Some(owner))?;
    tx.commit()
}

#[cfg(test)]
#[path = "db_queue_tests.rs"]
mod db_queue_tests;
