use serde_json::{json, Value};
use std::{
    io::{BufRead, BufReader, Read, Write},
    net::{SocketAddr, TcpListener, TcpStream},
    process::{Child, Command, Stdio},
    thread::sleep,
    time::{Duration, Instant},
};
use tungstenite::{client::IntoClientRequest, Message};
fn token() -> String {
    "ba".repeat(32)
}
struct Process(Child);
impl Drop for Process {
    fn drop(&mut self) {
        let _ = self.0.kill();
        let _ = self.0.wait();
    }
}
fn client(port: u16, ms: u64) -> Process {
    Process(
        Command::new(env!("CARGO_BIN_EXE_agent-os-runtime"))
            .arg("--compute")
            .env_clear()
            .env("PORT", port.to_string())
            .env("DEMO_MS", ms.to_string())
            .env("AGENT_OS_COMPUTE_TOKEN", token())
            .spawn()
            .unwrap(),
    )
}
fn bounded(t: TcpStream) -> TcpStream {
    t.set_read_timeout(Some(Duration::from_secs(6))).unwrap();
    t
}
fn wait(mut ok: impl FnMut() -> bool) {
    let start = Instant::now();
    while !ok() {
        assert!(start.elapsed() < Duration::from_secs(6));
        sleep(Duration::from_millis(20));
    }
}
#[test]
fn compute_reconnects_and_checks_payload_before_cache_reuse() {
    let l = TcpListener::bind("127.0.0.1:0").unwrap();
    l.set_nonblocking(true).unwrap();
    let _worker = client(l.local_addr().unwrap().port(), 20);
    for note in ["one", "one", "two"] {
        let mut conn = None;
        wait(|| {
            conn = l.accept().ok();
            conn.is_some()
        });
        let s = bounded(conn.unwrap().0);
        s.set_nonblocking(false).unwrap();
        let mut ws = tungstenite::accept(s).unwrap();
        ws.send(Message::text(
            json!({"id":8,"input":format!("TODO: {note}")}).to_string(),
        ))
        .unwrap();
        let mut read =
            || serde_json::from_str::<Value>(ws.read().unwrap().to_text().unwrap()).unwrap();
        assert_eq!(read(), json!({"id":8,"progress":true}));
        let reply = read();
        assert_eq!(reply["id"], 8);
        assert!(reply["result"].as_str().unwrap().contains(note));
    }
}

struct Host {
    proc: Process,
    addr: SocketAddr,
    dir: std::path::PathBuf,
}
impl Drop for Host {
    fn drop(&mut self) {
        let _ = self.proc.0.kill();
        let _ = self.proc.0.wait();
        let _ = std::fs::remove_dir_all(&self.dir);
    }
}
impl Host {
    fn start(owned: bool) -> Self {
        let dir = std::env::temp_dir().join(format!("aos-compute-{}-{owned}", std::process::id()));
        std::fs::create_dir(&dir).unwrap();
        let mut cmd = Command::new(env!("CARGO_BIN_EXE_agent-os-runtime"));
        cmd.current_dir(&dir)
            .env_clear()
            .env("PORT", "0")
            .env("AGENT_OS_DB", "test.db")
            .env("AGENT_OS_COMPUTE_TOKEN", token())
            .stdout(Stdio::piped());
        if owned {
            let accounts = json!([{"user_id":"alice","role":"admin","token":"a".repeat(64)},{"user_id":"bob","role":"user","token":"b".repeat(64)}]);
            cmd.env("AGENT_OS_ACCOUNTS", accounts.to_string())
                .env("AGENT_OS_COMPUTE_OWNER", "bob");
        }
        let mut proc = Process(cmd.spawn().unwrap());
        let mut line = String::new();
        BufReader::new(proc.0.stdout.take().unwrap())
            .read_line(&mut line)
            .unwrap();
        let addr: SocketAddr = line
            .split_once("http://")
            .unwrap()
            .1
            .split_whitespace()
            .next()
            .unwrap()
            .parse()
            .unwrap();
        assert!(addr.ip().is_loopback());
        Self { proc, addr, dir }
    }
    fn request(&self, who: &str, path: &str, body: &str, status: u16) -> Value {
        let mut s = bounded(TcpStream::connect(self.addr).unwrap());
        let method = if body.is_empty() { "GET" } else { "POST" };
        let auth = who.repeat(64);
        write!(s,"{method} /api/{path} HTTP/1.1\r\nHost: {}\r\nAuthorization: Bearer {auth}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",self.addr,body.len()).unwrap();
        let mut reply = String::new();
        s.read_to_string(&mut reply).unwrap();
        assert!(reply.starts_with(&format!("HTTP/1.1 {status} ")));
        if status >= 400 {
            return Value::Null;
        }
        serde_json::from_str(reply.split_once("\r\n\r\n").unwrap().1).unwrap()
    }
    fn health(&self) -> Value {
        self.request("b", "health", "", 200)["compute"].clone()
    }
    fn history(&self) -> Vec<Value> {
        self.request("b", "events?session=main", "", 200)
            .as_array()
            .unwrap()
            .clone()
    }
}
fn order() -> String {
    json!({"session":"main","kind":"dispatch","text":"/compute\nTODO: loopback","request_id":"test"}).to_string()
}
#[test]
fn lost_link_after_progress_returns_once_to_owner() {
    let h = Host::start(true);
    assert!(h.request("a", "health", "", 200).get("compute").is_none());
    h.request("a", "messages", &order(), 403);
    let id = h.request("b", "messages", &order(), 202)["task"].clone();
    assert_eq!(h.health()["online"], false);
    let first = client(h.addr.port(), 1600);
    wait(|| h.history().iter().any(|r| r["stage"] == "progress"));
    assert_eq!(h.health(), json!({"online":true,"connections":1}));
    drop(first);
    wait(|| h.health()["online"] == false);
    assert!(!h.history().iter().any(|r| r["stage"] == "delivered"));
    let _second = client(h.addr.port(), 100);
    wait(|| h.history().iter().any(|r| r["stage"] == "delivered"));
    assert_eq!(h.health(), json!({"online":true,"connections":2}));
    assert_eq!(
        h.request("b", "messages", &order(), 202),
        json!({"task":id,"duplicate":true})
    );
    let rows = h.history();
    assert!(rows
        .iter()
        .all(|r| r["session"] == "main" && r["task"] == id));
    for stage in ["progress", "returned", "delivered"] {
        assert_eq!(rows.iter().filter(|r| r["stage"] == stage).count(), 1);
    }
    assert!(rows.last().unwrap()["text"]
        .as_str()
        .unwrap()
        .contains("loopback"));
    assert_eq!(h.request("a", "events?session=main", "", 200), json!([]));
}
#[test]
fn single_user_worker_is_exclusive_and_cannot_redirect_reply() {
    let h = Host::start(false);
    let connect = |key: &str| {
        let mut req = format!("ws://{}/compute", h.addr)
            .into_client_request()
            .unwrap();
        req.headers_mut()
            .insert("Authorization", format!("Bearer {key}").parse().unwrap());
        tungstenite::client(req, bounded(TcpStream::connect(h.addr).unwrap()))
    };
    assert!(
        matches!(connect("invalid"), Err(tungstenite::HandshakeError::Failure(tungstenite::Error::Http(r))) if r.status()==401)
    );
    let (mut ws, _) = connect(&token()).unwrap();
    assert!(
        matches!(connect(&token()), Err(tungstenite::HandshakeError::Failure(tungstenite::Error::Http(r))) if r.status()==409)
    );
    let id = h.request("b", "messages", &order(), 202)["task"].clone();
    let task: Value = serde_json::from_str(ws.read().unwrap().to_text().unwrap()).unwrap();
    assert_eq!(task, json!({"id":id,"input":"TODO: loopback"}));
    ws.send(Message::text(
        json!({"id":-1,"result":"ignored"}).to_string(),
    ))
    .unwrap();
    ws.send(Message::text(
        json!({"id":id,"session":"other","result":"redirected"}).to_string(),
    ))
    .unwrap();
    wait(|| h.health()["online"] == false);
    let _worker = client(h.addr.port(), 20);
    wait(|| h.history().iter().any(|r| r["stage"] == "delivered"));
    assert!(h.history().last().unwrap()["text"]
        .as_str()
        .unwrap()
        .contains("loopback"));
    assert_eq!(h.request("b", "events?session=other", "", 200), json!([]));
}
