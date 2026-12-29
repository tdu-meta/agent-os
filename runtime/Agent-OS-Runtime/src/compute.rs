//! Explicit /compute jobs only. One optional, single-owner worker connection.
//! SQLite retains the origin. The peer cannot select a user or a session.
use super::*;
use axum::http::HeaderMap;
use std::sync::atomic::{AtomicUsize, Ordering};
use tokio::sync::{mpsc, Semaphore};

pub(super) struct Hub {
    token: String,
    owner: Option<String>,
    socket: Arc<Semaphore>,
    connections: AtomicUsize,
    current: watch::Sender<Option<Arc<Pending>>>,
}

struct Pending {
    id: i64,
    input: String,
    tx: mpsc::Sender<Report>,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Report {
    id: i64,
    progress: Option<bool>,
    result: Option<String>,
    error: Option<String>,
}

pub(super) fn input(text: &str) -> Option<&str> {
    let (head, rest) = text.trim_start().split_once('\n')?;
    (head.trim() == "/compute").then_some(rest)
}
impl Hub {
    pub(super) fn load(
        accounts: Option<&auth::Accounts>,
    ) -> Result<Option<Arc<Self>>, &'static str> {
        let Some(token) = compute_token()? else {
            return Ok(None);
        };
        let owner = if let Some(a) = accounts {
            let uid = std::env::var("AGENT_OS_COMPUTE_OWNER")
                .map_err(|_| "Compute requires one registered owner")?;
            let mut headers = HeaderMap::new();
            headers.insert(
                header::AUTHORIZATION,
                format!("Bearer {token}").parse().unwrap(),
            );
            if !a.users().iter().any(|(id, _)| id == &uid) || a.authenticate(&headers).is_some() {
                return Err("Compute requires a registered owner and distinct token");
            }
            Some(uid)
        } else {
            None
        };
        Ok(Some(Arc::new(Self {
            token,
            owner,
            socket: Arc::new(Semaphore::new(1)),
            connections: AtomicUsize::new(0),
            current: watch::channel(None).0,
        })))
    }
    fn authorize(&self, headers: &HeaderMap) -> bool {
        let mut values = headers.get_all(header::AUTHORIZATION).iter();
        let Some(raw) = values
            .next()
            .and_then(|v| v.to_str().ok())
            .and_then(|t| t.strip_prefix("Bearer "))
        else {
            return false;
        };
        values.next().is_none()
            && raw.len() == self.token.len()
            && raw
                .bytes()
                .zip(self.token.bytes())
                .fold(0u8, |n, (a, b)| n | (a ^ b))
                == 0
    }
    async fn session(&self, mut socket: WebSocket) {
        self.connections.fetch_add(1, Ordering::Relaxed);
        let mut jobs = self.current.subscribe();
        jobs.mark_changed();
        let mut active: Option<Arc<Pending>> = None;
        let mut ping = tokio::time::interval(Duration::from_secs(15));
        ping.tick().await;
        let mut waiting = false;
        loop {
            tokio::select! {
                _=jobs.changed()=>{
                    active=jobs.borrow_and_update().clone();
                    if let Some(job)=&active{
                        let body=json!({"id":job.id,"input":job.input}).to_string();
                        if !matches!(timeout(Duration::from_secs(5),socket.send(Message::Text(body.into()))).await,Ok(Ok(()))){return}
                    }
                },
                _=ping.tick()=>{
                    if waiting || socket.send(Message::Ping(vec![].into())).await.is_err(){return}
                    waiting=true;
                },
                frame=socket.recv()=>match frame{
                    Some(Ok(Message::Text(text)))=>{
                        waiting=false;
                        let Ok(report)=serde_json::from_str::<Report>(&text) else{return};
                        if let Some(job)=&active{
                            if job.id==report.id && job.tx.try_send(report).is_err(){return}
                        }
                    },
                    Some(Ok(Message::Pong(_)))=>waiting=false,
                    Some(Ok(Message::Ping(_)))=>(),
                    _=>return,
                }
            }
        }
    }
}

pub(super) async fn connect(
    State(host): State<Host>,
    headers: HeaderMap,
    ws: WebSocketUpgrade,
) -> Response {
    let Some(hub) = host.compute else {
        return StatusCode::FORBIDDEN.into_response();
    };
    if headers.contains_key(header::ORIGIN) || !hub.authorize(&headers) {
        return StatusCode::UNAUTHORIZED.into_response();
    }
    let Ok(permit) = hub.socket.clone().try_acquire_owned() else {
        return StatusCode::CONFLICT.into_response();
    };
    ws.max_message_size(131072)
        .max_frame_size(131072)
        .on_upgrade(move |socket| async move {
            hub.session(socket).await;
            drop(permit);
        })
}
pub(super) fn for_actor<'a>(host: &'a Host, actor: &Subject) -> Option<&'a Hub> {
    host.compute.as_deref().filter(|hub| hub.owner == actor.0)
}

pub(super) async fn health(
    State(host): State<Host>,
    Extension(actor): Extension<Subject>,
) -> Json<serde_json::Value> {
    let mut value = json!({"ok":true,"model":false,"worker":"local-demo"});
    if let Some(hub) = for_actor(&host, &actor) {
        value["compute"] = json!({"online":hub.socket.available_permits()==0,"connections":hub.connections.load(Ordering::Relaxed)});
    }
    Json(value)
}

// One worker_loop per subject. Clear the offer on completion AND cancellation.
struct Offer<'a>(&'a Hub);
impl Drop for Offer<'_> {
    fn drop(&mut self) {
        self.0.current.send_replace(None);
    }
}
pub(super) async fn execute(
    host: &Host,
    actor: &Subject,
    id: i64,
    input: &str,
) -> Result<String, String> {
    let hub = for_actor(host, actor).ok_or("未配置当前用户的 Compute node")?;
    let (tx, mut reports) = mpsc::channel(8);
    let _offer = Offer(hub);
    hub.current.send_replace(Some(Arc::new(Pending {
        id,
        input: input.to_owned(),
        tx,
    })));
    while let Some(reply) = reports.recv().await {
        match (reply.progress, reply.result, reply.error) {
            (Some(true), None, None) => {
                let owner = actor.0.clone();
                host.db
                    .call(move |c| db::compute_progress(c, owner.as_deref(), id))
                    .await
                    .map_err(|_| "无法写入进度")?;
                host.notify();
            }
            (None, Some(s), None) if !s.trim().is_empty() && s.len() <= 32768 => return Ok(s),
            (None, None, Some(s)) if !s.trim().is_empty() && s.len() <= 32768 => return Err(s),
            _ => return Err("Compute 回传格式错误".into()),
        }
    }
    Err("Compute 连接异常".into())
}
