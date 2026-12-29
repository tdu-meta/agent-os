//! One Host-configured routing table, private per-session selection, immutable run binding.
use crate::{db, inference::Local, storage_error, Failure, Host, Subject};
use axum::{
    extract::{Query, State},
    http::StatusCode,
    Extension, Json,
};
use rusqlite::{params, Connection, OptionalExtension, Result};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::{env, sync::OnceLock};

#[derive(Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Route {
    node: String,
    model: String,
    #[serde(skip_serializing)]
    port: u16,
}
static ROUTES: OnceLock<Vec<Route>> = OnceLock::new();

pub(crate) fn configure(local: Option<&Local>) -> std::result::Result<(), &'static str> {
    const BAD: &str = "Check AGENT_OS_MODEL_ROUTES and local model owner";
    let extra = match env::var("AGENT_OS_MODEL_ROUTES") {
        Ok(s) => serde_json::from_str::<Vec<Route>>(&s).map_err(|_| BAD)?,
        Err(env::VarError::NotPresent) => Vec::new(),
        _ => return Err(BAD),
    };
    let Some(local) = local else {
        return if extra.is_empty() { Ok(()) } else { Err(BAD) };
    };
    let mut all = vec![Route {
        node: "host".into(),
        model: local.name.clone(),
        port: local.port,
    }];
    for r in extra {
        if !db::valid_name(&r.node)
            || !db::valid_name(&r.model)
            || r.port == 0
            || all.len() >= 32
            || all.iter().any(|a| a.node == r.node && a.model == r.model)
        {
            return Err(BAD);
        }
        all.push(r);
    }
    ROUTES.set(all).map_err(|_| BAD)
}

pub(crate) fn init(c: &Connection) -> Result<()> {
    c.execute_batch("CREATE TABLE IF NOT EXISTS session_placement(
      storage_key TEXT PRIMARY KEY REFERENCES owned_sessions(storage_key), node TEXT NOT NULL,
      model TEXT NOT NULL) STRICT, WITHOUT ROWID;
      CREATE TABLE IF NOT EXISTS turn_placement(
      task INTEGER PRIMARY KEY REFERENCES tasks(id), node TEXT NOT NULL, model TEXT NOT NULL) STRICT;")
}

pub(crate) fn inherit(c: &Connection, parent: &str, child: &str) -> Result<()> {
    c.execute(
        "INSERT INTO session_placement
      SELECT b.storage_key,p.node,p.model FROM session_placement p
      JOIN owned_sessions a USING(storage_key)
      JOIN owned_sessions b ON b.owner_id=a.owner_id
      WHERE a.storage_key=?1 AND b.storage_key=?2
      ON CONFLICT(storage_key) DO NOTHING",
        params![parent, child],
    )?;
    Ok(())
}

// Must be called inside the new task's transaction, after duplicate detection.
pub(crate) fn snapshot(c: &Connection, task: i64) -> Result<()> {
    let Some(routes) = ROUTES.get() else {
        return Ok(());
    };
    let default = &routes[0];
    c.execute(
        "INSERT INTO turn_placement
      SELECT id,COALESCE(p.node,?2),COALESCE(p.model,?3)
      FROM tasks t LEFT JOIN session_placement p ON p.storage_key=t.session
      WHERE t.id=?1 AND t.kind='model'",
        params![task, default.node, default.model],
    )?;
    Ok(())
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Session {
    session: String,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Selection {
    session: String,
    node: String,
    model: String,
}

pub(crate) async fn get(
    State(h): State<Host>,
    Extension(s): Extension<Subject>,
    Query(q): Query<Session>,
) -> std::result::Result<Json<Value>, Failure> {
    access(h, s, q.session, None).await
}
pub(crate) async fn put(
    State(h): State<Host>,
    Extension(s): Extension<Subject>,
    Json(q): Json<Selection>,
) -> std::result::Result<Json<Value>, Failure> {
    access(h, s, q.session, Some((q.node, q.model))).await
}
async fn access(
    host: Host,
    actor: Subject,
    name: String,
    change: Option<(String, String)>,
) -> std::result::Result<Json<Value>, Failure> {
    let owner = actor
        .0
        .filter(|uid| Some(uid) == host.model_owner.as_ref())
        .ok_or((StatusCode::FORBIDDEN, "当前账号未配置模型"))?;
    let routes = ROUTES
        .get()
        .ok_or((StatusCode::SERVICE_UNAVAILABLE, "节点未配置"))?;
    if !db::valid_name(&name) {
        return Err((StatusCode::BAD_REQUEST, "无效会话名"));
    }
    let known = |node: &str, model: &str| routes.iter().any(|r| r.node == node && r.model == model);
    if change
        .as_ref()
        .is_some_and(|(node, model)| !known(node, model))
    {
        return Err((StatusCode::CONFLICT, "节点或模型未配置，未更改设置"));
    }
    host.db
        .call(move |c| {
            let tx = c.unchecked_transaction()?;
            if let Some((node, model)) = change {
                tx.query_row(
                    include_str!("owned_sql/create.sql"),
                    params![owner, name],
                    |_| Ok(()),
                )
                .optional()?;
                tx.execute(
                    "INSERT INTO session_placement
                 SELECT storage_key,?3,?4 FROM owned_sessions WHERE owner_id=?1 AND public_name=?2
                 ON CONFLICT(storage_key) DO UPDATE SET node=excluded.node,model=excluded.model",
                    params![owner, name, node, model],
                )?;
            }
            let (node, model) = tx
                .query_row(
                    "SELECT p.node,p.model FROM session_placement p
             JOIN owned_sessions USING(storage_key) WHERE owner_id=?1 AND public_name=?2",
                    params![owner, name],
                    |r| Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?)),
                )
                .optional()?
                .unwrap_or_else(|| (routes[0].node.clone(), routes[0].model.clone()));
            let runs = tx
                .prepare(
                    "SELECT p.task,p.node,p.model,t.status FROM turn_placement p
             JOIN owned_tasks t ON p.task=t.id WHERE t.owner_id=?1 AND t.public_name=?2
             ORDER BY p.task DESC LIMIT 128",
                )?
                .query_map(params![owner, name], |r| {
                    Ok(json!({
                        "task": r.get::<_, i64>(0)?, "node": r.get::<_, String>(1)?,
                        "model": r.get::<_, String>(2)?, "status": r.get::<_, String>(3)?
                    }))
                })?
                .collect::<Result<Vec<_>>>()?;
            tx.commit()?;
            let available = routes.iter().any(|r| r.node == node && r.model == model);
            Ok(Json(json!({
                "session": name, "node": node, "model": model,
                "available": available, "options": routes, "runs": runs
            })))
        })
        .await
        .map_err(storage_error)
}

pub(crate) struct Request {
    pub job: db::ModelTurn,
    pub port: u16,
    pub model: String,
    pub prompt: String,
    pub legacy: bool,
}

pub(crate) fn next(c: &Connection, owner: &str) -> Result<Option<Request>> {
    let routes = ROUTES.get().ok_or(rusqlite::Error::InvalidQuery)?;
    let Some(job) = db::next_model(c, owner)? else {
        return Ok(None);
    };
    let (session, node, model) = c.query_row(
        "SELECT public_name,p.node,p.model
        FROM owned_tasks t LEFT JOIN turn_placement p ON p.task=t.id
        WHERE owner_id=?1 AND t.id=?2",
        params![owner, job.id],
        |r| {
            Ok((
                r.get::<_, String>(0)?,
                r.get::<_, Option<String>>(1)?,
                r.get::<_, Option<String>>(2)?,
            ))
        },
    )?;
    // Legacy, pre-M11 tasks have no route. A removed explicit route must never be substituted.
    let route = match (node, model) {
        (Some(n), Some(m)) => routes.iter().find(|r| r.node == n && r.model == m),
        (None, None) => routes.first(),
        _ => None,
    };
    let legacy = route.is_some_and(|r| std::ptr::eq(r, &routes[0]));
    let prompt = if legacy || route.is_none() {
        job.input.clone()
    } else {
        let latest =
            crate::checkpoint::latest(c, owner, &session)?.ok_or(rusqlite::Error::InvalidQuery)?;
        let note = crate::resources::get(c, owner, &session, "memory", "session.md")?
            .or(latest.session_note);
        let file = crate::resources::get(c, owner, &session, "artifact", "review.md")?
            .or(latest.review_md);
        json!({"prompt":job.input,"session_note":note,"review_md":file}).to_string()
    };
    Ok(Some(Request {
        job,
        prompt,
        port: route.map_or(0, |r| r.port),
        model: route.map_or_else(String::new, |r| r.model.clone()),
        legacy,
    }))
}

pub(crate) fn fail(c: &Connection, owner: &str, id: i64) -> Result<()> {
    let tx = c.unchecked_transaction()?;
    if tx.execute(
        "UPDATE tasks SET status='replying' WHERE id=?1 AND kind='model'
        AND status='waiting_model' AND id IN (SELECT id FROM owned_tasks WHERE owner_id=?2)",
        params![id, owner],
    )? == 1
    {
        tx.execute("INSERT INTO replies(session,task,stage,body,ready)
          SELECT session,id,'failed','所选节点或模型不可用，未切换到其他节点。',?2 FROM tasks WHERE id=?1",
          params![id,db::now()])?;
        crate::children::return_failed(&tx, owner, id)?;
    }
    tx.commit()
}
