mod auth;
mod checkpoint;
mod children;
mod compute;
mod compute_client;
mod db;
mod demo;
mod inference;
mod model;
mod owned;
#[cfg(test)]
mod owned_tests;
mod parallel;
mod placement;
mod resource_api;
mod resources;
#[cfg(test)]
mod tests;
mod worker_guard;

use axum::{
    extract::{
        ws::{Message, WebSocket, WebSocketUpgrade},
        DefaultBodyLimit, Query, Request, State,
    },
    http::{header, StatusCode},
    middleware::{self, Next},
    response::{Html, IntoResponse, Response},
    routing::{get, post},
    Extension, Json, Router,
};
use db::{Db, Event, Input, Job};
use owned::Principal;
use serde::Deserialize;
use serde_json::json;
use std::{net::SocketAddr, sync::Arc, time::Duration};
use tokio::{
    io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader},
    process::Command,
    sync::watch,
    time::{sleep, timeout},
};

#[derive(Clone)]
struct Host {
    db: Db,
    changed: watch::Sender<u64>,
    work: watch::Sender<()>,
    port: u16,
    phone_authority: Option<Arc<str>>,
    accounts: Option<Arc<auth::Accounts>>,
    compute: Option<Arc<compute::Hub>>,
    model_owner: Option<String>,
}
impl Host {
    fn notify(&self) {
        self.changed.send_modify(|v| *v = v.wrapping_add(1));
    }
}

async fn child(
    host: &Host,
    job: Job,
    subject: Subject,
    branch: Option<parallel::Branch>,
) -> std::io::Result<Result<String, String>> {
    // Workers receive their own job via stdin. Do not inherit Host secrets.
    let mut command = Command::new(std::env::current_exe()?);
    worker_guard::prepare(&mut command);
    let late = branch.is_some_and(|b| b.simulate_timeout);
    if late {
        // Fix the gap between the child's progress and result at 600 ms.
        command.env("DEMO_MS", "1200");
    }
    let mut proc = command
        .arg(if host.accounts.is_some() {
            "--guarded-worker"
        } else {
            "--worker"
        })
        .kill_on_drop(true)
        .spawn()?;
    let mut out = BufReader::new(proc.stdout.take().unwrap());
    let mut line = String::new();
    if host.accounts.is_some() {
        out.read_line(&mut line).await?;
        if line != "isolated\n" {
            return Ok(Err(
                "Worker 隔离不可用。多用户派发需要 Linux x86_64 的 seccomp 和 close_range。".into(),
            ));
        }
        line.clear();
    }
    let mut stdin = proc.stdin.take().unwrap();
    stdin.write_all(job.input.as_bytes()).await?;
    drop(stdin);
    out.read_line(&mut line).await?;
    if line.trim() == "progress" {
        let id = job.id;
        if let Err(e) = host
            .db
            .call(move |c| match subject.0 {
                Some(uid) => db::progress_for(c, &uid, id),
                None => match branch {
                    Some(b) => db::branch_progress(c, id, b.label),
                    None => db::progress(c, id),
                },
            })
            .await
        {
            eprintln!("progress: {e}")
        }
        host.notify();
    }
    let mut result = String::new();
    if late {
        // Exercise a real deadline and reap the timed-out process before join.
        match timeout(Duration::from_millis(50), out.read_to_string(&mut result)).await {
            Ok(read) => {
                read?;
            }
            Err(_) => {
                proc.kill().await?;
                return Ok(Err("超时，已停止该进程。".into()));
            }
        }
    } else {
        out.read_to_string(&mut result).await?;
    }
    let status = proc.wait().await?;
    Ok(if status.success() && !result.trim().is_empty() {
        Ok(result.trim().to_owned())
    } else if status.code() == Some(2) {
        Err(result.trim().to_owned())
    } else {
        Err("Worker 进程异常退出。".into())
    })
}

async fn worker_loop(host: Host, subject: Subject) {
    let mut wake = host.work.subscribe();
    loop {
        let owner = subject.clone();
        let job = match host
            .db
            .call(move |c| match owner.0 {
                Some(uid) => db::claim_for(c, &uid),
                None => db::claim(c),
            })
            .await
        {
            Ok(Some(j)) => j,
            Ok(None) => {
                let _ = timeout(Duration::from_secs(3), wake.changed()).await;
                continue;
            }
            Err(e) => {
                eprintln!("claim: {e}");
                sleep(Duration::from_secs(1)).await;
                continue;
            }
        };
        let id = job.id;
        host.notify();
        let remote = compute::input(&job.input).is_some();
        let result = match timeout(Duration::from_secs(40), async {
            match compute::input(&job.input) {
                Some(text) => compute::execute(&host, &subject, id, text).await,
                None => parallel::execute(&host, job, subject.clone()).await,
            }
        })
        .await
        {
            Ok(r) => r,
            Err(_) if remote => Err("Compute 等待超时，已停止接收该任务的回传。".into()),
            Err(_) => Err("Worker 超时，已停止该进程。".into()),
        };
        loop {
            let r = result.clone();
            let owner = subject.clone();
            match host
                .db
                .call(move |c| match owner.0 {
                    Some(uid) => db::finish_for(c, &uid, id, r),
                    None => db::finish(c, id, r),
                })
                .await
            {
                Ok(_) => {
                    host.notify();
                    break;
                }
                Err(e) => {
                    eprintln!("commit: {e}");
                    sleep(Duration::from_secs(1)).await
                }
            }
        }
    }
}

async fn speaker_loop(host: Host, subject: Subject) {
    let mut changes = host.changed.subscribe();
    loop {
        let owner = subject.clone();
        let next=host.db.call(move |c|{
            if let Some(uid)=owner.0 {return db::speaker_for(c,&uid);}
            let n=db::flush(c)?;
            let at:Option<i64>=c.query_row("SELECT min(ready) FROM replies r WHERE NOT EXISTS(SELECT 1 FROM replies p WHERE p.session=r.session AND p.n<r.n)",[],|row|row.get(0))?;
            Ok((n,at))
        }).await;
        let wait = match next {
            Ok((n, at)) => {
                if n > 0 {
                    host.notify()
                }
                at.map(|t| Duration::from_millis((t - db::now()).clamp(1, 30000) as u64))
                    .unwrap_or(Duration::from_secs(30))
            }
            Err(e) => {
                eprintln!("delivery: {e}");
                Duration::from_secs(1)
            }
        };
        let _ = timeout(wait, changes.changed()).await;
    }
}

type Failure = (StatusCode, &'static str);
fn storage_error(err: rusqlite::Error) -> Failure {
    eprintln!("storage: {err}");
    (
        StatusCode::SERVICE_UNAVAILABLE,
        "存储暂时不可用，请用相同 request_id 重试。",
    )
}
// Only local_only can put a request identity into extensions. None is
// reserved for the original single-user listener, on a separate database.
#[derive(Clone)]
struct Subject(Option<String>);
impl Subject {
    fn events(
        &self,
        c: &rusqlite::Connection,
        name: &str,
        after: i64,
    ) -> rusqlite::Result<Vec<Event>> {
        match &self.0 {
            Some(uid) => Principal::from_verified(c, uid)?.events(c, name, after),
            None => db::events(c, name, after),
        }
    }
}
async fn me(
    State(host): State<Host>,
    Extension(actor): Extension<Subject>,
) -> Result<impl IntoResponse, Failure> {
    let uid = actor.0.ok_or((StatusCode::NOT_FOUND, "未启用多用户模式"))?;
    host.db
        .call(move |c| {
            let admin = Principal::from_verified(c, &uid)?.is_admin();
            Ok(Json(
                json!({"user_id":uid,"role":if admin {"admin"} else {"user"}}),
            ))
        })
        .await
        .map_err(storage_error)
}
async fn list_users(
    State(host): State<Host>,
    Extension(actor): Extension<Subject>,
) -> Result<impl IntoResponse, Failure> {
    let uid = actor.0.ok_or((StatusCode::NOT_FOUND, "未启用多用户模式"))?;
    host.db
        .call(move |c| {
            if !Principal::from_verified(c, &uid)?.is_admin() {
                return Ok(None);
            }
            let mut query = c.prepare("SELECT user_id,role FROM users ORDER BY user_id")?;
            let rows = query.query_map([], |r| {
                Ok(json!({"user_id":r.get::<_,String>(0)?,"role":r.get::<_,String>(1)?}))
            })?;
            Ok(Some(Json(rows.collect::<rusqlite::Result<Vec<_>>>()?)))
        })
        .await
        .map_err(storage_error)?
        .ok_or((StatusCode::FORBIDDEN, "仅限管理员"))
}
async fn send(
    State(host): State<Host>,
    Extension(actor): Extension<Subject>,
    Json(input): Json<Input>,
) -> Result<impl IntoResponse, Failure> {
    if !input.valid() {
        return Err((
            StatusCode::BAD_REQUEST,
            "请检查会话、消息、发送类型和 request_id。",
        ));
    }
    if input.kind == "remind" && actor.0.is_none() {
        return Err((StatusCode::FORBIDDEN, "提醒需要登录"));
    }
    if input.kind == "model" && (actor.0.is_none() || actor.0 != host.model_owner) {
        return Err((StatusCode::FORBIDDEN, "当前账号未启用本地模型"));
    }
    if input.kind == "dispatch"
        && compute::input(&input.text).is_some()
        && compute::for_actor(&host, &actor).is_none()
    {
        return Err((StatusCode::FORBIDDEN, "未配置当前用户的 Compute node"));
    }
    if input.kind == "dispatch"
        && parallel::parse(&input.text)
            .map_err(|e| (StatusCode::BAD_REQUEST, e))?
            .is_some()
        && actor.0.is_some()
    {
        return Err((StatusCode::FORBIDDEN, "并行演示仅限单用户模式。"));
    }
    let receipt = host
        .db
        .call(move |c| match actor.0 {
            Some(uid) => Principal::from_verified(c, &uid)?.submit(c, input),
            None => db::submit(c, input),
        })
        .await
        .map_err(storage_error)?
        .ok_or((
            StatusCode::CONFLICT,
            "该 request_id 已用于不同内容或执行设置已变更。",
        ))?;
    host.notify();
    host.work.send_replace(());
    Ok((StatusCode::ACCEPTED, Json(receipt)))
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Cancel {
    session: String,
    task: i64,
}

async fn cancel_model(
    State(host): State<Host>,
    Extension(actor): Extension<Subject>,
    Json(input): Json<Cancel>,
) -> Result<Json<serde_json::Value>, Failure> {
    let owner = actor.0.ok_or((StatusCode::FORBIDDEN, "需要登录"))?;
    if !db::valid_name(&input.session) || input.task <= 0 {
        return Err((StatusCode::BAD_REQUEST, "请检查会话和任务编号"));
    }
    let cancelled = host
        .db
        .call(move |c| db::cancel_model(c, &owner, &input.session, input.task))
        .await
        .map_err(storage_error)?;
    if !cancelled {
        return Err((StatusCode::CONFLICT, "当前任务不可取消"));
    }
    host.notify();
    host.work.send_replace(());
    Ok(Json(json!({"cancelled":true})))
}

async fn sessions(
    State(host): State<Host>,
    Extension(actor): Extension<Subject>,
) -> Result<Json<Vec<String>>, Failure> {
    Ok(Json(
        host.db
            .call(move |c| match actor.0 {
                Some(uid) => Principal::from_verified(c, &uid)?.sessions(c),
                None => db::sessions(c),
            })
            .await
            .map_err(storage_error)?,
    ))
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Cursor {
    session: String,
    #[serde(default)]
    after: i64,
    #[serde(default)]
    wait_ms: u64,
}
impl Cursor {
    fn check(&self) -> Result<(), Failure> {
        if db::valid_name(&self.session) && self.after >= 0 && self.wait_ms <= 25000 {
            Ok(())
        } else {
            Err((StatusCode::BAD_REQUEST, "会话名或事件游标无效。"))
        }
    }
}
async fn history(
    State(host): State<Host>,
    Extension(actor): Extension<Subject>,
    Query(q): Query<Cursor>,
) -> Result<Json<Vec<Event>>, Failure> {
    q.check()?;
    // Subscribe before reading, and use a fixed deadline even when unrelated
    // sessions are busy. Never hold the SQLite connection during the wait.
    let mut changes = host.changed.subscribe();
    let deadline = tokio::time::Instant::now() + Duration::from_millis(q.wait_ms);
    loop {
        let session = q.session.clone();
        let after = q.after;
        let subject = actor.clone();
        let batch = host
            .db
            .call(move |c| subject.events(c, &session, after))
            .await
            .map_err(storage_error)?;
        if !batch.is_empty() || tokio::time::Instant::now() >= deadline {
            return Ok(Json(batch));
        }
        if !matches!(
            tokio::time::timeout_at(deadline, changes.changed()).await,
            Ok(Ok(()))
        ) {
            return Ok(Json(vec![]));
        }
    }
}
async fn websocket(
    State(h): State<Host>,
    Extension(actor): Extension<Subject>,
    Query(q): Query<Cursor>,
    upgrade: WebSocketUpgrade,
) -> Result<Response, Failure> {
    q.check()?;
    Ok(upgrade
        .max_message_size(4096)
        .on_upgrade(move |socket| stream(h, actor, q, socket)))
}
async fn stream(host: Host, actor: Subject, mut q: Cursor, mut ws: WebSocket) {
    // Subscribe before reading, so a concurrent commit cannot fall between replay and live delivery.
    let mut changes = host.changed.subscribe();
    loop {
        let session = q.session.clone();
        let after = q.after;
        let owner = actor.clone();
        let Ok(batch) = host
            .db
            .call(move |c| owner.events(c, &session, after))
            .await
        else {
            return;
        };
        if !batch.is_empty() {
            for row in batch {
                q.after = row.seq;
                let Ok(body) = serde_json::to_string(&row) else {
                    return;
                };
                if !matches!(
                    timeout(Duration::from_secs(5), ws.send(Message::Text(body.into()))).await,
                    Ok(Ok(()))
                ) {
                    return;
                }
            }
            continue;
        }
        tokio::select! {
            r=changes.changed()=>if r.is_err(){return},
            msg=ws.recv()=>match msg{
                Some(Ok(Message::Close(_)))|None|Some(Err(_))=>return,
                _=>()
            },
            _=sleep(Duration::from_secs(20))=>if ws.send(Message::Ping(vec![].into())).await.is_err(){return}
        }
    }
}
// Only the disposable multi-account launcher opts in. Serve preserves Host.
// Accept a single device name, never a suffix wildcard or a forwarded identity.
fn phone_authority(port: u16, multi_user: bool) -> Result<Option<Arc<str>>, &'static str> {
    use std::env::{var, VarError};
    let dns = match var("AGENT_OS_M12_TAILSCALE_DNS") {
        Err(VarError::NotPresent) => return Ok(None),
        Ok(name) => name,
        _ => return Err("Invalid Tailscale DNS name"),
    };
    let valid_label = |s: &str| {
        (1..=63).contains(&s.len())
            && !s.starts_with('-')
            && !s.ends_with('-')
            && s.bytes()
                .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'-')
    };
    let valid = dns
        .strip_suffix(".ts.net")
        .and_then(|name| name.split_once('.'))
        .is_some_and(|(device, tailnet)| valid_label(device) && valid_label(tailnet));
    if !multi_user || !valid {
        return Err("M12 requires accounts and the exact Tailscale device name");
    }
    Ok(Some(format!("{dns}:{port}").into()))
}

async fn local_only(State(host): State<Host>, mut req: Request, next: Next) -> Response {
    let headers = req.headers();
    let authority = headers
        .get(header::HOST)
        .and_then(|h| h.to_str().ok())
        .unwrap_or("");
    let phone = host.phone_authority.as_deref() == Some(authority);
    let local = authority == format!("127.0.0.1:{}", host.port)
        || authority == format!("localhost:{}", host.port);
    let scheme = if phone { "https" } else { "http" };
    if !(local || phone)
        || headers.get_all(header::HOST).iter().count() != 1
        || headers.get_all(header::ORIGIN).iter().count() > 1
        || (phone
            && req.method() == axum::http::Method::POST
            && !headers.contains_key(header::ORIGIN))
        || headers
            .get(header::ORIGIN)
            .is_some_and(|origin| origin.to_str().ok() != Some(&format!("{scheme}://{authority}")))
    {
        return StatusCode::FORBIDDEN.into_response();
    }
    // While sharing this rehearsal, restrict both paths to the UI's surface.
    // A client-supplied Host must never select a worker or administration endpoint.
    let path = req.uri().path();
    if host.phone_authority.is_some()
        && !matches!(
            path,
            "/" | "/harness"
                | "/api/me"
                | "/api/sessions"
                | "/api/children"
                | "/api/placement"
                | "/api/checkpoint"
                | "/api/resources"
                | "/api/messages"
                | "/api/events"
                | "/api/cancel"
        )
    {
        return StatusCode::FORBIDDEN.into_response();
    }
    // Only the empty UI shell is public. All data requires account authentication.
    if (path == "/harness" || (phone && path == "/"))
        && req.method() == axum::http::Method::GET
        && host.accounts.is_some()
    {
        return ([
            (header::CACHE_CONTROL, "no-store"),
            (header::X_FRAME_OPTIONS, "DENY"),
            (header::REFERRER_POLICY,"same-origin"),
            (header::CONTENT_SECURITY_POLICY,"default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; img-src data:; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
        ], Html(include_str!("../web/harness.html"))).into_response();
    }
    // The worker endpoint has its own credential. It never gets a Subject.
    if req.uri().path() == "/compute" {
        return next.run(req).await;
    }
    let subject = match &host.accounts {
        Some(accounts) => match accounts.authenticate(headers) {
            Some(uid) => Subject(Some(uid)),
            None => return StatusCode::UNAUTHORIZED.into_response(),
        },
        None => Subject(None),
    };
    req.extensions_mut().insert(subject);
    let mut response = next.run(req).await;
    response
        .headers_mut()
        .insert(header::CACHE_CONTROL, "no-store".parse().unwrap());
    response
        .headers_mut()
        .insert(header::X_FRAME_OPTIONS, "DENY".parse().unwrap());
    response
}
async fn serve() -> Result<(), Box<dyn std::error::Error>> {
    let port = std::env::var("PORT")
        .unwrap_or("8787".into())
        .parse::<u16>()?;
    let addr = SocketAddr::from(([127, 0, 0, 1], port));
    let listener = tokio::net::TcpListener::bind(addr).await?;
    let port = listener.local_addr()?.port();
    let accounts = auth::Accounts::load()?.map(Arc::new);
    let compute = compute::Hub::load(accounts.as_deref())?;
    let local = inference::Local::load(accounts.as_deref())?;
    placement::configure(local.as_ref())?;
    let path = match accounts {
        Some(_) => std::env::var("AGENT_OS_DB")
            .ok()
            .filter(|p| !p.trim().is_empty())
            .ok_or("多用户模式需要独立的 AGENT_OS_DB")?,
        None => std::env::var("AGENT_OS_DB").unwrap_or("agent-os.db".into()),
    };
    let lock = std::fs::OpenOptions::new()
        .create(true)
        .truncate(false)
        .write(true)
        .open(format!("{path}.lock"))?;
    lock.try_lock()
        .map_err(|_| "已有 Host 正在使用这个数据库")?;
    let (db, subjects) = match &accounts {
        Some(a) => {
            let users = a.users();
            let db = Db::open_owned(&path, &users)?;
            (
                db,
                users
                    .into_iter()
                    .map(|(uid, _)| Subject(Some(uid)))
                    .collect::<Vec<_>>(),
            )
        }
        None => (Db::open(&path)?, vec![Subject(None)]),
    };
    let host = Host {
        phone_authority: phone_authority(port, accounts.is_some())?,
        model_owner: local.as_ref().map(|m| m.owner.clone()),
        db,
        changed: watch::channel(0).0,
        work: watch::channel(()).0,
        accounts,
        compute,
        port,
    };
    if let Some(local) = local {
        tokio::spawn(local.run(host.clone()));
    }
    for subject in subjects {
        tokio::spawn(worker_loop(host.clone(), subject.clone()));
        tokio::spawn(speaker_loop(host.clone(), subject));
    }
    let app = Router::new()
        .route(
            "/",
            get(|| async { Html(include_str!("../web/index.html")) }),
        )
        .route("/api/health", get(compute::health))
        .route(
            "/api/resources",
            get(resource_api::get).post(resource_api::put),
        )
        .route("/api/children", get(children::list).post(children::create))
        .route("/api/session-messages", post(children::send))
        .route("/api/placement", get(placement::get).post(placement::put))
        .route("/api/cancel", post(cancel_model))
        .route("/api/checkpoint", get(checkpoint::get))
        .route("/api/personal-memory", post(checkpoint::update_memory))
        .route("/api/me", get(me))
        .route("/api/admin/users", get(list_users))
        .route("/api/sessions", get(sessions))
        .route("/api/messages", post(send))
        .route("/api/events", get(history))
        .route("/compute", get(compute::connect))
        .route("/ws", get(websocket))
        .layer(DefaultBodyLimit::max(65536))
        .layer(middleware::from_fn_with_state(host.clone(), local_only))
        .with_state(host);
    println!("Agent OS · http://127.0.0.1:{port} · {path}");
    axum::serve(listener, app).await?;
    Ok(())
}
fn compute_token() -> Result<Option<String>, &'static str> {
    match std::env::var("AGENT_OS_COMPUTE_TOKEN") {
        Ok(t) if t.len() == 64 && t.bytes().all(|b| b.is_ascii_hexdigit()) => Ok(Some(t)),
        Err(std::env::VarError::NotPresent) => Ok(None),
        _ => Err("Invalid AGENT_OS_COMPUTE_TOKEN"),
    }
}

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let arg = std::env::args().nth(1);
    if arg.as_deref() == Some("--compute") {
        let port = std::env::var("PORT")?.parse::<u16>()?;
        let token = compute_token()?.ok_or("Compute requires AGENT_OS_COMPUTE_TOKEN")?;
        return compute_client::run(port, &token);
    }
    if matches!(arg.as_deref(), Some("--worker" | "--guarded-worker")) {
        if arg.as_deref() == Some("--guarded-worker") {
            worker_guard::restrict()?;
            use std::io::Write;
            let mut stdout = std::io::stdout().lock();
            writeln!(stdout, "isolated")?;
            stdout.flush()?;
        }
        if let Err(e) = demo::worker() {
            if e.kind() != std::io::ErrorKind::BrokenPipe {
                return Err(e.into());
            }
        }
        return Ok(());
    }
    tokio::runtime::Builder::new_multi_thread()
        .worker_threads(2)
        .enable_all()
        .build()?
        .block_on(serve())
}
