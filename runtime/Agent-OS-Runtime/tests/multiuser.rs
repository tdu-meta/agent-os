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
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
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
        if !self.dir.as_os_str().is_empty() {
            let _ = fs::remove_dir_all(&self.dir);
        }
    }
}
impl Host {
    fn new() -> Self {
        Self::start(false)
    }
    fn start(third: bool) -> Self {
        Self::with_delay(third, 200)
    }
    fn with_delay(third: bool, ms: u64) -> Self {
        let dir = std::env::temp_dir().join(format!(
            "aos-multi-{}-{}",
            std::process::id(),
            SystemTime::now()
                .duration_since(UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        fs::create_dir(&dir).unwrap();
        Self::launch(dir, third, ms)
    }
    fn restart_two_users(mut self) -> Self {
        self.proc.kill().unwrap();
        self.proc.wait().unwrap();
        Self::launch(std::mem::take(&mut self.dir), false, 200)
    }
    fn launch(dir: PathBuf, third: bool, ms: u64) -> Self {
        Self::launch_with(dir, third, ms, &[])
    }
    fn launch_with(dir: PathBuf, third: bool, ms: u64, extra: &[(&str, String)]) -> Self {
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
            .env("DEMO_MS", ms.to_string())
            .env("AGENT_OS_DB", dir.join("test.db"))
            .env("AGENT_OS_ACCOUNTS", accounts.to_string())
            .envs(extra.iter().map(|(k, v)| (*k, v)))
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

#[test]
fn worker_slots_serialize_per_account_and_overlap_between_accounts() {
    // Judge ordering by durable, global event sequence, not elapsed time.
    let h = Host::with_delay(false, 800);
    let send =
        |token: &str, name: &str, text: &str| {
            h.request(token, "/api/messages", Some(json!({
            "session":name,"request_id":"same","kind":"dispatch","text":format!("TODO: {text}")
        })), 202)["task"].as_i64().unwrap()
        };
    let (a, b) = thread::scope(|s| {
        let first = s.spawn(|| send(ALICE, "main", "a-only"));
        let second = send(BOB, "main", "b-only");
        (first.join().unwrap(), second)
    });
    let queued = send(ALICE, "other", "a-next");
    let deadline = Instant::now() + LIMIT;
    let verify = |token: &str, session: &str, id: i64, marker: &str| {
        let rows = loop {
            let events = h.request(token, &format!("/api/events?session={session}"), None, 200);
            let rows = events.as_array().unwrap();
            assert!(rows
                .iter()
                .all(|e| e["task"] == id && e["session"] == session));
            if rows.iter().any(|e| e["stage"] == "delivered") {
                break events;
            }
            assert!(Instant::now() < deadline, "no callback for {id}");
            thread::sleep(Duration::from_millis(20));
        };
        let once = |stage: &str| {
            let mut matches = rows
                .as_array()
                .unwrap()
                .iter()
                .filter(|r| r["stage"] == stage);
            let row = matches.next().expect(stage);
            assert!(matches.next().is_none(), "duplicate {stage} for {id}");
            row["seq"].as_i64().unwrap()
        };
        let (submitted, start, progress, end, delivered) = (
            once("submitted"),
            once("running"),
            once("progress"),
            once("returned"),
            once("delivered"),
        );
        assert!(submitted < start && start < progress && progress < end && end < delivered);
        assert!(rows.as_array().unwrap().last().unwrap()["text"]
            .as_str()
            .unwrap()
            .contains(marker));
        (submitted, start, end)
    };
    let (_, start_a, end_a) = verify(ALICE, "main", a, "a-only");
    let (_, start_b, end_b) = verify(BOB, "main", b, "b-only");
    let (queued_at, next_start, _) = verify(ALICE, "other", queued, "a-next");
    assert!(
        start_a.max(start_b) < end_a.min(end_b),
        "independent users did not overlap"
    );
    assert!(
        queued_at < end_a && end_a < next_start,
        "same account must queue across sessions"
    );
}

#[test]
fn resource_metadata_is_private_across_users_kinds_and_restart() {
    let h = Host::new();
    let register = |token| {
        h.request(
            token,
            "/api/messages",
            Some(json!({
                "session":"main","kind":"ask","request_id":"one","text":"ping"
            })),
            202,
        );
    };
    let url = |kind: &str| format!("/api/resources?session=main&kind={kind}&name=note");
    let payload = |kind: &str, owner: &str| {
        json!({
            "session":"main","kind":kind,"name":"note","value":format!("{owner}-{kind}")
        })
    };
    let kinds = ["memory", "artifact", "job"];
    register(BOB);
    for kind in kinds {
        h.request("", &url(kind), None, 401);
        h.request("", "/api/resources", Some(payload(kind, "guest")), 401);
        assert_eq!(
            h.request(BOB, "/api/resources", Some(payload(kind, "bob")), 200),
            json!({"ok":true})
        );
        // Admin has no matching session. Neither read nor write may adopt Bob's binding.
        h.request(ALICE, &url(kind), None, 404);
        h.request(ALICE, "/api/resources", Some(payload(kind, "alice")), 404);
    }
    register(ALICE);
    for kind in kinds {
        h.request(ALICE, &url(kind), None, 404);
        let mut forged = payload(kind, "forged");
        forged["owner_id"] = json!("bob");
        h.request(ALICE, "/api/resources", Some(forged), 422);
        assert_eq!(
            h.request(ALICE, "/api/resources", Some(payload(kind, "alice")), 200),
            json!({"ok":true})
        );
    }
    let h = h.restart_two_users();
    for (token, owner) in [(ALICE, "alice"), (BOB, "bob")] {
        for kind in kinds {
            assert_eq!(
                h.request(token, &url(kind), None, 200),
                json!({"value":format!("{owner}-{kind}")})
            );
        }
    }
}

#[test]
fn parallel_demo_cannot_bypass_multiuser_slots() {
    let h = Host::new();
    for token in [ALICE, BOB] {
        let msg = json!({
            "session":"main", "request_id":"fork", "kind":"dispatch",
            "text":"/parallel timeout=B\nTODO: a\nTODO: b"
        });
        h.request(token, "/api/messages", Some(msg), 403);
        assert_eq!(h.request(token, "/api/sessions", None, 200), json!([]));
    }
}

#[test]
fn restart_preserves_each_delivery_and_its_session_resources() {
    let h = Host::new();
    let kinds = ["memory", "artifact", "job"];
    let mut snapshots = Vec::new();
    for (token, note) in [(ALICE, "alpha-only"), (BOB, "beta-only")] {
        let task = dispatch(&h, token, note)["task"].as_i64().unwrap();
        let mut ws = h.ws(token, 0).unwrap();
        let mut history = Vec::new();
        for _ in 0..24 {
            let row = read_event(&mut ws);
            assert_eq!(row["task"], task);
            assert_eq!(row["session"], "main");
            let delivered = row["stage"] == "delivered";
            history.push(row);
            if delivered {
                break;
            }
        }
        let result = history.last().unwrap();
        assert_eq!(result["stage"], "delivered");
        assert!(result["text"].as_str().unwrap().contains(note));
        // Same keys and request ID for both users. Tie metadata to the
        // actual delivery, so a swapped history or binding cannot pass.
        for kind in kinds {
            let value = format!("{kind}:{task}:{}", result["seq"]);
            let body = json!({"session":"main","kind":kind,"name":"latest","value":value});
            h.request(token, "/api/resources", Some(body), 200);
        }
        snapshots.push((token, note, task, history));
    }
    let h = h.restart_two_users();
    for (token, note, task, history) in snapshots {
        let retry = dispatch(&h, token, note);
        assert_eq!(retry["task"], task);
        assert_eq!(retry["duplicate"], true);
        let mut ws = h.ws(token, 0).unwrap();
        for expected in &history {
            assert_eq!(&read_event(&mut ws), expected);
        }
        let rows = h.request(token, "/api/events?session=main", None, 200);
        assert_eq!(rows, json!(history));
        let seq = &history.last().unwrap()["seq"];
        for kind in kinds {
            let url = format!("/api/resources?session=main&kind={kind}&name=latest");
            assert_eq!(
                h.request(token, &url, None, 200)["value"],
                format!("{kind}:{task}:{seq}")
            );
        }
    }
}

fn reminder(text: &str, delay: i64) -> Value {
    json!({"session":"main","request_id":"alarm","kind":"remind","text":text,"hold_ms":delay})
}

#[test]
fn reminder_bounds_and_retry_conflicts() {
    let h = Host::new();
    for delay in [-1, 0, 86_400_001] {
        h.request(BOB, "/api/messages", Some(reminder("later", delay)), 400);
    }
    assert_eq!(h.request(BOB, "/api/sessions", None, 200), json!([]));
    let original = reminder("later", 86_400_000);
    h.request("", "/api/messages", Some(original.clone()), 401);
    h.request(BOB, "/api/messages", Some(original), 202);
    for changed in [reminder("later", 1), reminder("changed", 86_400_000)] {
        h.request(BOB, "/api/messages", Some(changed), 409);
    }
    h.request(ALICE, "/api/messages", Some(reminder("now", 1)), 202);
    let mut ws = h.ws(ALICE, 0).unwrap();
    for stage in ["submitted", "scheduled", "callback_queued", "delivered"] {
        assert_eq!(read_event(&mut ws)["stage"], stage);
    }
}

#[test]
fn reminders_survive_restart_and_return_to_each_owner_once() {
    const DELAY: i64 = 2000;
    let h = Host::new();
    let mut pending = vec![];
    for (token, text) in [(ALICE, "alpha-only"), (BOB, "beta-only")] {
        let request = reminder(text, DELAY);
        let receipt = h.request(token, "/api/messages", Some(request.clone()), 202);
        assert_eq!(receipt["duplicate"], false);
        let task = receipt["task"].as_i64().unwrap();
        // A future reminder must not occupy the speaker's FIFO before it fires.
        let ping = json!({"session":"main","request_id":"ask","kind":"ask","text":"ping"});
        let answer = h.request(token, "/api/messages", Some(ping), 202);
        let history = h.request(token, "/api/events?session=main", None, 200);
        let rows = history.as_array().unwrap();
        assert_eq!(rows.len(), 5);
        assert_eq!(rows[0]["stage"], "submitted");
        assert_eq!(rows[1]["stage"], "scheduled");
        assert!(rows[..2].iter().all(|e| e["task"] == task));
        assert!(rows[2..].iter().all(|e| e["task"] == answer["task"]));
        assert_eq!(rows[4]["stage"], "answer");
        assert_eq!(rows[4]["text"], "pong");
        for kind in ["memory", "artifact"] {
            let entry = json!({"session":"main","kind":kind,"name":"shared","value":format!("{text}/{kind}")});
            h.request(token, "/api/resources", Some(entry), 200);
        }
        pending.push((token, text, task, request, history));
    }
    assert_ne!(pending[0].2, pending[1].2);
    let h = h.restart_two_users();
    // Subscribe both new clients before waiting. No re-submit or history
    // request wakes the timers after restarting the server.
    let mut clients = pending
        .into_iter()
        .map(|(token, text, task, request, history)| {
            let ws = h.ws(token, history[4]["seq"].as_i64().unwrap()).unwrap();
            (token, text, task, request, history, ws)
        })
        .collect::<Vec<_>>();
    for (_, text, task, _, history, ws) in &mut clients {
        let due = history[0]["at"].as_i64().unwrap() + DELAY;
        for stage in ["callback_queued", "delivered"] {
            let row = read_event(ws);
            assert_eq!(row["task"], *task);
            assert_eq!(row["session"], "main");
            assert_eq!(row["stage"], stage);
            assert!(row["at"].as_i64().unwrap() >= due);
            if stage == "delivered" {
                assert!(row["text"].as_str().unwrap().contains(*text));
            }
            history.as_array_mut().unwrap().push(row);
        }
    }
    let h = h.restart_two_users();
    for (token, text, task, request, history, _) in clients {
        let retry = h.request(token, "/api/messages", Some(request), 202);
        assert_eq!(retry["duplicate"], true);
        assert_eq!(retry["task"], task);
        assert_eq!(
            h.request(token, "/api/events?session=main", None, 200),
            history
        );
        for kind in ["memory", "artifact"] {
            let url = format!("/api/resources?session=main&kind={kind}&name=shared");
            assert_eq!(
                h.request(token, &url, None, 200)["value"],
                format!("{text}/{kind}")
            );
        }
    }
}

// A synthetic loopback listener keeps the first turn pending through a
// configuration change. It can never reach a provider.
#[test]
fn account_consent_is_bound_to_the_owner_and_exact_turn() {
    let bridge = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
    let port = bridge.local_addr().unwrap().port();
    let plan = json!({"node":"Mac","model":"same","account":"chatgpt"});
    let api = json!({"node":"Mac","model":"same","account":"openai-api"});
    let restart = |mut old: Host, bindings: &[&Value]| {
        old.proc.kill().unwrap();
        old.proc.wait().unwrap();
        let options = bindings
            .iter()
            .map(|b| {
                let mut r = (*b).clone();
                r["port"] = json!(port);
                r
            })
            .collect::<Vec<_>>();
        Host::launch_with(
            std::mem::take(&mut old.dir),
            false,
            200,
            &[
                ("AGENT_OS_MODEL_OWNER", "bob".into()),
                ("AGENT_OS_MODEL_NAME", "sample".into()),
                ("AGENT_OS_MODEL_PORT", "1".into()),
                ("AGENT_OS_SDK_PORT", port.to_string()),
                ("AGENT_OS_SDK_TOKEN", "f".repeat(64)),
                ("AGENT_OS_MODEL_ROUTES", json!(options).to_string()),
            ],
        )
    };
    let h = restart(Host::new(), &[&plan, &api]);
    let select = |binding: &Value, code| {
        let mut p = binding.clone();
        p["session"] = json!("main");
        h.request(BOB, "/api/placement", Some(p), code)
    };
    h.request(ALICE, "/api/placement?session=main", None, 403);
    select(&json!({"node":"Mac","model":"same"}), 409);
    let selected = select(&plan, 200);
    assert_eq!(selected["account"], "chatgpt");
    assert_eq!(selected["options"][1], plan);
    assert_eq!(selected["options"][2], api);
    let mut child = json!({"parent":"main","session":"Reviewer","request_id":"id","text":"hello"});
    h.request(BOB, "/api/children", Some(child.clone()), 409);
    child["placement"] = plan.clone();
    select(&api, 200);
    h.request(BOB, "/api/children", Some(child.clone()), 409);
    select(&plan, 200);
    let first = h.request(BOB, "/api/children", Some(child.clone()), 202);
    select(&api, 200);
    let duplicate = h.request(BOB, "/api/children", Some(child.clone()), 202);
    assert_eq!(duplicate["task"], first["task"]);
    assert_eq!(duplicate["duplicate"], true);
    child["placement"] = api.clone();
    h.request(BOB, "/api/children", Some(child), 409);
    let mut msg = json!({"session":"main","kind":"model","text":"hello","request_id":"next"});
    h.request(BOB, "/api/messages", Some(msg.clone()), 409);
    msg["placement"] = plan.clone();
    h.request(BOB, "/api/messages", Some(msg.clone()), 409);
    msg["placement"] = api.clone();
    h.request(BOB, "/api/messages", Some(msg.clone()), 202);
    select(&plan, 200);
    assert_eq!(
        h.request(BOB, "/api/messages", Some(msg.clone()), 202)["duplicate"],
        true
    );
    msg["placement"] = plan.clone();
    h.request(BOB, "/api/messages", Some(msg), 409);
    let h = restart(h, &[&api]);
    let reviewer = h.request(BOB, "/api/placement?session=Reviewer", None, 200);
    assert_eq!(reviewer["account"], "chatgpt");
    assert_eq!(reviewer["available"], false);
    assert_eq!(reviewer["runs"][0]["account"], "chatgpt");
    let main = h.request(BOB, "/api/placement?session=main", None, 200);
    assert_eq!(main["account"], "chatgpt");
    assert_eq!(main["available"], false);
    assert_eq!(main["runs"][0]["account"], "openai-api");
}
