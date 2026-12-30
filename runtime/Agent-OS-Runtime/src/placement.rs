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
    #[serde(default, skip_serializing_if = "String::is_empty")]
    account: String,
    #[serde(skip_serializing)]
    port: u16,
    #[serde(skip)]
    sdk: bool,
}
impl Route {
    fn matches(&self, node: &str, model: &str, account: &str) -> bool {
        self.node == node && self.model == model && self.account == account
    }

    // Only public account labels are allowed. A plan request must reach
    // the owner's local SDK adapter, never an arbitrary node or legacy port.
    fn permitted(&self) -> bool {
        match self.account.as_str() {
            "" => true,
            "chatgpt" => self.sdk && self.node == "Mac",
            "openai-api" | "meta-api" => self.sdk,
            _ => false,
        }
    }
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
    let sdk_port = local.sdk.as_ref().map(|sdk| sdk.port());
    if sdk_port == Some(local.port) || sdk_port.is_some_and(|p| !extra.iter().any(|r| r.port == p))
    {
        return Err(BAD);
    }
    let mut all = vec![Route {
        node: "host".into(),
        model: local.name.clone(),
        account: String::new(),
        port: local.port,
        sdk: false,
    }];
    for mut r in extra {
        r.sdk = Some(r.port) == sdk_port;
        if !db::valid_name(&r.node)
            || !db::valid_name(&r.model)
            || r.port == 0
            || all.len() >= 32
            || !r.permitted()
            || all.iter().any(|a| {
                a.node == r.node
                    && a.model == r.model
                    && (a.account == r.account || a.account.is_empty() || r.account.is_empty())
            })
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
      task INTEGER PRIMARY KEY REFERENCES tasks(id), node TEXT NOT NULL, model TEXT NOT NULL) STRICT;
      CREATE TABLE IF NOT EXISTS sdk_turn(
      task INTEGER PRIMARY KEY REFERENCES tasks(id),
      dispatched INTEGER NOT NULL DEFAULT 0 CHECK(dispatched IN (0,1))) STRICT;")?;
    // Existing tasks retain the empty legacy account. Never infer a plan or
    // billing account during upgrade, even if node and model match.
    for table in ["session_placement", "turn_placement"] {
        let exists: bool = c.query_row(
            "SELECT EXISTS(SELECT 1 FROM pragma_table_info(?1) WHERE name='account')",
            [table],
            |r| r.get(0),
        )?;
        if !exists {
            c.execute_batch(&format!(
                "ALTER TABLE {table} ADD COLUMN account TEXT NOT NULL DEFAULT ''
                 CHECK(account IN ('','chatgpt','openai-api','meta-api'))"
            ))?;
        }
    }
    Ok(())
}

pub(crate) fn inherit(c: &Connection, parent: &str, child: &str) -> Result<()> {
    c.execute(
        "INSERT INTO session_placement
      SELECT b.storage_key,p.node,p.model,p.account FROM session_placement p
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
    let selected: Option<(String, String, String)> = c
        .query_row(
            "INSERT INTO turn_placement
      SELECT id,COALESCE(p.node,?2),COALESCE(p.model,?3),COALESCE(p.account,'')
      FROM tasks t LEFT JOIN session_placement p ON p.storage_key=t.session
      WHERE t.id=?1 AND t.kind='model' RETURNING node, model, account",
            params![task, default.node, default.model],
            |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
        )
        .optional()?;
    // Freeze the authorization boundary too. Reconfiguring an adapter on
    // restart must never upgrade queued synthetic turns to paid SDK calls.
    if selected.is_some_and(|(n, m, a)| routes.iter().any(|r| r.sdk && r.matches(&n, &m, &a))) {
        c.execute("INSERT INTO sdk_turn(task) VALUES(?1)", [task])?;
    }
    Ok(())
}

// The device confirms the intended billing source in the same request as
// the message. Another device can change session placement between HTTP calls.
// Evaluate against the saved turn for retries, never a later session setting.
#[derive(Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Expected {
    node: String,
    model: String,
    account: String,
}

pub(crate) fn confirmed(c: &Connection, task: i64, expected: Option<&Expected>) -> Result<bool> {
    let binding = c
        .query_row(
            "SELECT node,model,account FROM turn_placement WHERE task=?1",
            [task],
            |r| {
                Ok((
                    r.get::<_, String>(0)?,
                    r.get::<_, String>(1)?,
                    r.get::<_, String>(2)?,
                ))
            },
        )
        .optional()?;
    Ok(match (binding, expected) {
        (None, None) => true,
        (Some((_, _, account)), None) => account.is_empty(),
        (Some((node, model, account)), Some(e)) => {
            e.node == node && e.model == model && e.account == account
        }
        (None, Some(_)) => false,
    })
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
    #[serde(default)]
    account: String,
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
    access(h, s, q.session, Some((q.node, q.model, q.account))).await
}
async fn access(
    host: Host,
    actor: Subject,
    name: String,
    change: Option<(String, String, String)>,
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
    if change.as_ref().is_some_and(|(node, model, account)| {
        !routes.iter().any(|r| r.matches(node, model, account))
    }) {
        return Err((StatusCode::CONFLICT, "节点、账号或模型未配置，未更改设置"));
    }
    host.db
        .call(move |c| {
            let tx = c.unchecked_transaction()?;
            if let Some((node, model, account)) = change {
                tx.query_row(
                    include_str!("owned_sql/create.sql"),
                    params![owner, name],
                    |_| Ok(()),
                )
                .optional()?;
                tx.execute(
                    "INSERT INTO session_placement
                 SELECT storage_key,?3,?4,?5 FROM owned_sessions WHERE owner_id=?1 AND public_name=?2
                 ON CONFLICT(storage_key) DO UPDATE SET node=excluded.node,model=excluded.model,account=excluded.account",
                    params![owner, name, node, model, account],
                )?;
            }
            let (node, model, account) = tx
                .query_row(
                    "SELECT p.node,p.model,p.account FROM session_placement p
             JOIN owned_sessions USING(storage_key) WHERE owner_id=?1 AND public_name=?2",
                    params![owner, name],
                    |r| Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?, r.get::<_, String>(2)?)),
                )
                .optional()?
                .unwrap_or_else(|| (routes[0].node.clone(), routes[0].model.clone(), String::new()));
            let runs = tx
                .prepare(
                    "SELECT p.task,p.node,p.model,t.status,p.account FROM turn_placement p
             JOIN owned_tasks t ON p.task=t.id WHERE t.owner_id=?1 AND t.public_name=?2
             ORDER BY p.task DESC LIMIT 128",
                )?
                .query_map(params![owner, name], |r| {
                    let mut run = json!({
                        "task": r.get::<_, i64>(0)?, "node": r.get::<_, String>(1)?,
                        "model": r.get::<_, String>(2)?, "status": r.get::<_, String>(3)?
                    });
                    let alias: String = r.get(4)?;
                    if !alias.is_empty() { run["account"] = json!(alias); }
                    Ok(run)
                })?
                .collect::<Result<Vec<_>>>()?;
            tx.commit()?;
            let available = routes.iter().any(|r| r.matches(&node, &model, &account));
            let mut view = json!({
                "session": name, "node": node, "model": model,
                "available": available, "options": routes, "runs": runs
            });
            if !account.is_empty() { view["account"] = json!(account); }
            Ok(Json(view))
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
    pub sdk: bool,
    pub node: String,
    pub account: String,
    pub session: String,
}

// Commit before touching the socket, outside any caller transaction. If the
// Host crashes or the outcome is unknown, fail the turn instead of replaying it.
fn reserve(c: &Connection, id: i64, sdk: bool) -> Result<bool> {
    if sdk {
        return Ok(c.execute(
            "UPDATE sdk_turn SET dispatched=1 WHERE task=?1 AND dispatched=0",
            [id],
        )? == 1);
    }
    c.query_row(
        "SELECT NOT EXISTS(SELECT 1 FROM sdk_turn WHERE task=?1)",
        [id],
        |r| r.get(0),
    )
}

pub(crate) fn next(c: &Connection, owner: &str) -> Result<Option<Request>> {
    let routes = ROUTES.get().ok_or(rusqlite::Error::InvalidQuery)?;
    let Some(job) = db::next_model(c, owner)? else {
        return Ok(None);
    };
    let (session, node, model, account) = c.query_row(
        "SELECT public_name,p.node,p.model,p.account
        FROM owned_tasks t LEFT JOIN turn_placement p ON p.task=t.id
        WHERE owner_id=?1 AND t.id=?2",
        params![owner, job.id],
        |r| {
            Ok((
                r.get::<_, String>(0)?,
                r.get::<_, Option<String>>(1)?,
                r.get::<_, Option<String>>(2)?,
                r.get::<_, Option<String>>(3)?,
            ))
        },
    )?;
    // Legacy, pre-M11 tasks have no route. A removed explicit route must never be substituted.
    let route = match (node, model, account) {
        (Some(n), Some(m), Some(a)) => routes.iter().find(|r| r.matches(&n, &m, &a)),
        (None, None, None) => routes.first(),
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
    let sdk = route.is_some_and(|r| r.sdk);
    let permitted = reserve(c, job.id, sdk)?;
    Ok(Some(Request {
        job,
        prompt,
        node: route.map_or_else(String::new, |r| r.node.clone()),
        account: route.map_or_else(String::new, |r| r.account.clone()),
        session,
        sdk,
        port: route.filter(|_| permitted).map_or(0, |r| r.port),
        model: route.map_or_else(String::new, |r| r.model.clone()),
        legacy: legacy && permitted,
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
        tx.execute(
            "INSERT INTO replies(session,task,stage,body,ready)
          SELECT session,id,'failed',
          CASE WHEN EXISTS(SELECT 1 FROM sdk_turn WHERE task=?1 AND dispatched=1)
          THEN '模型调用结果未确认，未自动重试。请先核对服务商用量。'
          ELSE '所选节点或模型不可用，未切换到其他节点。' END,?2 FROM tasks WHERE id=?1",
            params![id, db::now()],
        )?;
        crate::children::return_failed(&tx, owner, id)?;
    }
    tx.commit()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn sdk_dispatch_reserved_once_and_never_downgraded() -> Result<()> {
        db::Db::open_owned(
            ":memory:",
            &[
                ("alice".into(), "admin".into()),
                ("bob".into(), "user".into()),
            ],
        )?
        .call(|c| {
            let p = crate::Principal::from_verified(c, "bob")?;
            let input = db::Input {
                session: "Reviewer".into(),
                request_id: "a".into(),
                kind: "model".into(),
                text: "fixture".into(),
                hold_ms: 0,
                placement: None,
            };
            let id = p.submit(c, input.clone())?.unwrap().task;
            // Ordinary pending work must never turn into a metered request.
            assert!(reserve(c, id, false)?);
            assert!(!reserve(c, id, true)?);
            c.execute("INSERT INTO sdk_turn(task) VALUES(?1)", [id])?;
            assert!(!reserve(c, id, false)?);
            assert!(reserve(c, id, true)?);
            assert!(p.submit(c, input)?.unwrap().duplicate);
            // The previous call's result is unknown. Do not reissue.
            assert!(!reserve(c, id, true)?);
            assert!(!reserve(c, id, false)?);
            fail(c, "bob", id)?;
            db::flush(c)?;
            let rows = p.events(c, "Reviewer", 0)?;
            let failure = rows.iter().find(|e| e.stage == "failed").unwrap();
            assert!(failure.text.contains("未自动重试"));
            assert!(db::next_model(c, "bob")?.is_none());
            Ok(())
        })
        .await
    }

    #[test]
    fn sdk_route_metadata_is_private_and_not_operator_supplied() {
        let mut raw = json!({"node":"Mac", "model":"gpt", "port":50111});
        let mut route: Route = serde_json::from_value(raw.clone()).unwrap();
        assert!(!route.sdk);
        route.sdk = true;
        assert_eq!(json!(route), json!({"node":"Mac", "model":"gpt"}));
        raw["sdk"] = json!(true);
        assert!(serde_json::from_value::<Route>(raw).is_err());
    }

    #[test]
    fn accounts_are_public_labels_and_plan_requires_local_sdk() {
        let mut r: Route = serde_json::from_value(json!(
            {"node":"Mac","model":"same","port":50111,"account":"chatgpt"}))
        .unwrap();
        assert!(!r.permitted());
        r.sdk = true;
        assert!(r.permitted());
        assert!(!r.matches("Mac", "same", "openai-api"));
        r.node = "Docker".into();
        assert!(!r.permitted());
        r.account = "openai-api".into();
        assert!(r.permitted());
        r.account = "unknown".into();
        assert!(!r.permitted());
    }

    #[test]
    fn old_placements_upgrade_without_inventing_an_account() -> Result<()> {
        let c = Connection::open_in_memory()?;
        c.execute_batch(
            "CREATE TABLE session_placement(storage_key TEXT PRIMARY KEY,node TEXT,model TEXT);
            CREATE TABLE turn_placement(task INTEGER PRIMARY KEY,node TEXT,model TEXT);
            INSERT INTO session_placement VALUES('test','Mac','same');
            INSERT INTO turn_placement VALUES(1,'Mac','same');",
        )?;
        init(&c)?;
        init(&c)?;
        assert!(confirmed(&c, 1, None)?);
        let expected = Expected {
            node: "Mac".into(),
            model: "same".into(),
            account: "chatgpt".into(),
        };
        assert!(!confirmed(&c, 1, Some(&expected))?);
        let alias: String =
            c.query_row("SELECT account FROM session_placement", [], |r| r.get(0))?;
        assert!(alias.is_empty());
        Ok(())
    }
}
