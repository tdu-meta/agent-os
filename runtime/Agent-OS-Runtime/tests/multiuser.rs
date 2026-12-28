//! Exercise the loopback API, including the real worker subprocess and SQLite store.
use rusqlite::{Connection, OpenFlags};
use serde_json::{json, Value};
use std::{
    fs,
    io::{BufRead, BufReader, Read, Write},
    net::{SocketAddr, TcpStream},
    path::PathBuf,
    process::{Child, Command, Stdio},
    sync::mpsc,
    thread,
    time::{Duration, SystemTime, UNIX_EPOCH},
};
use tungstenite::{client, client::IntoClientRequest, Error, HandshakeError, WebSocket};

const LIMIT: Duration = Duration::from_secs(6);
// Synthetic credentials, never inherited from the caller.
const ALICE: &str = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
const BOB: &str = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb";

struct Host {
    dir: PathBuf,
    proc: Child,
    addr: SocketAddr,
}
impl Drop for Host {
    fn drop(&mut self) {
        let _ = self.proc.kill();
        let _ = self.proc.wait();
        let _ = fs::remove_dir_all(&self.dir);
    }
}
impl Host {
    fn new() -> Self {
        Self::start(false)
    }
    fn start(third: bool) -> Self {
        let dir = std::env::temp_dir().join(format!(
            "aos-multi-{}-{}",
            std::process::id(),
            SystemTime::now()
                .duration_since(UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        fs::create_dir(&dir).unwrap();
        let mut accounts = json!([
            {"user_id":"alice","role":"admin","token":ALICE},
            {"user_id":"bob","role":"user","token":BOB}
        ]);
        if third {
            accounts
                .as_array_mut()
                .unwrap()
                .push(json!({"user_id":"carol","role":"user","token":"c".repeat(64)}));
        }
        let proc = Command::new(env!("CARGO_BIN_EXE_agent-os-runtime"))
            .current_dir(&dir)
            .env("PORT", "0")
            .env("DEMO_MS", "200")
            .env("AGENT_OS_DB", dir.join("test.db"))
            .env("AGENT_OS_ACCOUNTS", accounts.to_string())
            .stdout(Stdio::piped())
            .spawn()
            .unwrap();
        let mut host = Host {
            dir,
            proc,
            addr: ([127, 0, 0, 1], 0).into(),
        };
        let stdout = host.proc.stdout.take().unwrap();
        let (tx, rx) = mpsc::channel();
        thread::spawn(move || {
            let line = BufReader::new(stdout).lines().next().unwrap().unwrap();
            let _ = tx.send(line);
        });
        let line = rx.recv_timeout(LIMIT).expect("Host did not start");
        host.addr = line
            .split_once("http://")
            .unwrap()
            .1
            .split_whitespace()
            .next()
            .unwrap()
            .parse()
            .unwrap();
        assert!(host.addr.ip().is_loopback());
        host
    }
    fn tcp(&self) -> TcpStream {
        let s = TcpStream::connect_timeout(&self.addr, LIMIT).unwrap();
        s.set_read_timeout(Some(LIMIT)).unwrap();
        s.set_write_timeout(Some(LIMIT)).unwrap();
        s
    }
    fn request(&self, token: &str, path: &str, body: Option<Value>, expected: u16) -> Value {
        let mut stream = self.tcp();
        let method = if body.is_some() { "POST" } else { "GET" };
        let data = body.map(|v| v.to_string()).unwrap_or_default();
        let auth = if token.is_empty() {
            String::new()
        } else {
            format!("Authorization: Bearer {token}\r\n")
        };
        write!(stream,"{method} {path} HTTP/1.1\r\nHost: {}\r\n{auth}Content-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{data}",self.addr,data.len()).unwrap();
        let mut raw = String::new();
        stream.read_to_string(&mut raw).unwrap();
        let (head, body) = raw.split_once("\r\n\r\n").unwrap();
        assert!(
            head.starts_with(&format!("HTTP/1.1 {expected} ")),
            "{path}: {head}"
        );
        assert!(!body.contains(ALICE) && !body.contains(BOB));
        if expected < 300 {
            serde_json::from_str(body).unwrap()
        } else {
            Value::Null
        }
    }
    fn ws(&self, token: &str, after: i64) -> Result<WebSocket<TcpStream>, u16> {
        let mut req = format!("ws://{}/ws?session=main&after={after}", self.addr)
            .into_client_request()
            .unwrap();
        if !token.is_empty() {
            req.headers_mut()
                .insert("Authorization", format!("Bearer {token}").parse().unwrap());
        }
        match client(req, self.tcp()) {
            Ok((ws, _)) => Ok(ws),
            Err(HandshakeError::Failure(Error::Http(resp))) => Err(resp.status().as_u16()),
            Err(e) => panic!("WS handshake: {e}"),
        }
    }
}

#[test]
fn offline_authentication_roles_and_forged_identity() {
    let h = Host::new();
    assert_eq!(h.request(ALICE, "/api/health", None, 200)["model"], false);
    for invalid in ["", &"c".repeat(64)] {
        h.request(invalid, "/api/sessions", None, 401);
        assert!(matches!(h.ws(invalid, 0), Err(401)));
    }
    for (token, name, role) in [(ALICE, "alice", "admin"), (BOB, "bob", "user")] {
        let me = h.request(token, "/api/me", None, 200);
        assert_eq!(me["user_id"], name);
        assert_eq!(me["role"], role);
    }
    h.request(BOB, "/api/admin/users", None, 403);
    h.request(ALICE, "/api/admin/users", None, 200);
    for (field, spoof) in [
        ("owner_id", "alice"),
        ("user_id", "alice"),
        ("role", "admin"),
    ] {
        let mut msg = json!({"session":"main","request_id":"q","kind":"ask","text":"ping"});
        msg[field] = json!(spoof);
        h.request(BOB, "/api/messages", Some(msg), 422);
    }
    for token in [ALICE, BOB] {
        assert_eq!(h.request(token, "/api/sessions", None, 200), json!([]));
    }
}

fn dispatch(h: &Host, token: &str, note: &str) -> Value {
    h.request(
        token,
        "/api/messages",
        Some(json!({
            "session":"main","request_id":"same","kind":"dispatch","text":format!("TODO: {note}")
        })),
        202,
    )
}
fn read_event(socket: &mut WebSocket<TcpStream>) -> Value {
    serde_json::from_str(socket.read().unwrap().to_text().unwrap()).unwrap()
}

#[test]
fn overlapping_same_session_dispatch_live_and_replay() {
    let h = Host::new();
    let a = h.ws(ALICE, 0).unwrap();
    let b = h.ws(BOB, 0).unwrap();
    let (ra, rb) = thread::scope(|s| {
        let first = s.spawn(|| dispatch(&h, ALICE, "a-only"));
        let second = dispatch(&h, BOB, "b-only");
        (first.join().unwrap(), second)
    });
    assert_ne!(ra["task"], rb["task"]);
    let db = Connection::open_with_flags(h.dir.join("test.db"), OpenFlags::SQLITE_OPEN_READ_ONLY)
        .unwrap();
    for (token, owner, mut ws, receipt, note, other) in [
        (ALICE, "alice", a, ra, "a-only", "b-only"),
        (BOB, "bob", b, rb, "b-only", "a-only"),
    ] {
        let id = receipt["task"].as_i64().unwrap();
        let saved: String = db
            .query_row(
                "SELECT owner_id FROM owned_tasks WHERE id=?1 AND public_name='main'",
                [id],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(saved, owner);
        assert_eq!(receipt["duplicate"], false);
        let retry = dispatch(&h, token, note);
        assert_eq!(retry["task"], id);
        assert_eq!(retry["duplicate"], true);
        let mut live = vec![];
        for _ in 0..24 {
            let row = read_event(&mut ws);
            assert_eq!(row["task"], id);
            assert_eq!(row["session"], "main");
            assert!(!row["text"].as_str().unwrap().contains(other));
            let done = row["stage"] == "delivered";
            live.push(row);
            if done {
                break;
            }
        }
        let last = live.last().unwrap();
        assert_eq!(last["stage"], "delivered");
        assert!(last["text"].as_str().unwrap().contains(note));
        assert!(live.iter().any(|row| row["stage"] == "progress"));
        assert_eq!(
            h.request(token, "/api/events?session=main", None, 200),
            json!(live)
        );
        let mut replay = h.ws(token, live[0]["seq"].as_i64().unwrap()).unwrap();
        for expected in &live[1..] {
            assert_eq!(&read_event(&mut replay), expected);
        }
    }
}

#[test]
fn admin_role_does_not_grant_read_access_to_another_users_session() {
    let h = Host::new();
    let message = json!({"session":"private","request_id":"one","kind":"ask","text":"ping"});
    h.request(BOB, "/api/messages", Some(message), 202);
    assert_eq!(
        h.request(BOB, "/api/sessions", None, 200),
        json!(["private"])
    );
    assert_eq!(h.request(ALICE, "/api/sessions", None, 200), json!([]));
    let db = Connection::open_with_flags(h.dir.join("test.db"), OpenFlags::SQLITE_OPEN_READ_ONLY)
        .unwrap();
    let internal: String = db
        .query_row(
            "SELECT storage_key FROM owned_sessions WHERE owner_id='bob' AND public_name='private'",
            [],
            |r| r.get(0),
        )
        .unwrap();
    for name in ["private", &internal] {
        assert_eq!(
            h.request(ALICE, &format!("/api/events?session={name}"), None, 200),
            json!([])
        );
    }
}

#[test]
fn three_users_have_distinct_inboxes_and_only_one_admin() {
    let h = Host::start(true);
    let carol = "c".repeat(64);
    let users = h.request(ALICE, "/api/admin/users", None, 200);
    assert_eq!(users.as_array().unwrap().len(), 3);
    for (token, name) in [(ALICE, "alice"), (BOB, "bob"), (carol.as_str(), "carol")] {
        let me = h.request(token, "/api/me", None, 200);
        assert_eq!(me["user_id"], name);
        if token != ALICE {
            h.request(token, "/api/admin/users", None, 403);
        }
        assert_eq!(h.request(token, "/api/sessions", None, 200), json!([]));
        let msg = json!({"session":"main","request_id":"shared","kind":"ask","text":"ping"});
        let receipt = h.request(token, "/api/messages", Some(msg), 202);
        let rows = h.request(token, "/api/events?session=main", None, 200);
        let rows = rows.as_array().unwrap();
        assert_eq!(rows.len(), 3);
        assert!(rows.iter().all(|row| row["task"] == receipt["task"]));
    }
}
