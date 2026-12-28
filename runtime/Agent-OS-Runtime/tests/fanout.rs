//! M5. Real Host, offline child processes, loopback HTTP and WebSocket replay.
use serde_json::{json, Value};
use std::{
    fs,
    io::{BufRead, BufReader, Read, Write},
    net::{SocketAddr, TcpStream},
    path::PathBuf,
    process::{Child, Command, Stdio},
    time::{Duration, SystemTime, UNIX_EPOCH},
};

struct Host {
    dir: PathBuf,
    child: Child,
    addr: SocketAddr,
}
impl Drop for Host {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
        let _ = fs::remove_dir_all(&self.dir);
    }
}
impl Host {
    fn launch() -> Self {
        let stamp = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let dir = std::env::temp_dir().join(format!("aos-pair-{}-{stamp}", std::process::id()));
        fs::create_dir(&dir).unwrap();
        let mut child = Command::new(env!("CARGO_BIN_EXE_agent-os-runtime"))
            .current_dir(&dir)
            .env_clear()
            .env("AGENT_OS_DB", "pair.db")
            .env("PORT", "0")
            .env("DEMO_MS", "1200")
            .stdout(Stdio::piped())
            .spawn()
            .unwrap();
        let mut line = String::new();
        BufReader::new(child.stdout.take().unwrap())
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
        Self { dir, child, addr }
    }
    fn connect(&self) -> TcpStream {
        let socket = TcpStream::connect(self.addr).unwrap();
        socket
            .set_read_timeout(Some(Duration::from_secs(6)))
            .unwrap();
        socket
    }
    fn request(&self, route: &str, body: &str, expected: u16) -> Value {
        let mut socket = self.connect();
        write!(socket, "{route} HTTP/1.1\r\nHost: {}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}", self.addr, body.len()).unwrap();
        let mut reply = String::new();
        socket.read_to_string(&mut reply).unwrap();
        assert!(
            reply.starts_with(&format!("HTTP/1.1 {expected} ")),
            "{reply}"
        );
        serde_json::from_str(reply.split_once("\r\n\r\n").unwrap().1).unwrap()
    }
}

fn exercise(command: &str) -> String {
    let host = Host::launch();
    let (mut ws, _) = tungstenite::client(
        format!("ws://{}/ws?session=pair", host.addr),
        host.connect(),
    )
    .unwrap();
    let request = json!({
        "session":"pair", "request_id":"once", "kind":"dispatch",
        "text":format!("{command}\nTODO: alpha\nTODO: beta"),
    })
    .to_string();
    let submit = || host.request("POST /api/messages", &request, 202);
    let receipt = submit();
    assert_eq!(receipt["duplicate"], false);
    let retry = json!({"task":receipt["task"],"duplicate":true});
    let mut events = Vec::new();
    for _ in 0..20 {
        let e: Value = serde_json::from_str(ws.read().unwrap().to_text().unwrap()).unwrap();
        assert_eq!(e["task"], receipt["task"]);
        assert_eq!(e["session"], "pair");
        assert_ne!(e["stage"], "failed", "{e}");
        if e["stage"] == "running" {
            assert_eq!(submit(), retry);
        }
        let done = e["stage"] == "delivered";
        events.push(e);
        if done {
            break;
        }
    }
    assert_eq!(submit(), retry);
    // Persisted history must have neither extra events nor another callback.
    let history = host.request("GET /api/events?session=pair", "", 200);
    assert_eq!(history.as_array().unwrap(), &events);
    for stage in [
        "submitted",
        "running",
        "returned",
        "callback_queued",
        "delivered",
    ] {
        assert_eq!(
            events.iter().filter(|e| e["stage"] == stage).count(),
            1,
            "{stage}: {events:?}"
        );
    }
    let progress: Vec<_> = events.iter().filter(|e| e["stage"] == "progress").collect();
    assert_eq!(progress.len(), 2, "{events:?}");
    for label in ["Worker A", "Worker B"] {
        assert!(
            progress
                .iter()
                .any(|e| e["role"] == "Worker" && e["text"].as_str().unwrap().starts_with(label)),
            "{progress:?}"
        );
    }
    // Each worker sleeps 600 ms before progress and 600 ms after it.
    // Serial execution of two successful jobs would put these at least 1200 ms apart.
    let gap = progress[1]["at"].as_i64().unwrap() - progress[0]["at"].as_i64().unwrap();
    assert!((0..1000).contains(&gap), "progress gap {gap} ms");
    let result = events.last().unwrap()["text"].as_str().unwrap();
    println!("{command}: progress gap {gap} ms, one delivery: {result}");
    result.to_owned()
}

#[test]
fn both_workers_report_progress_and_deliver_once() {
    let result = exercise("/parallel");
    assert!(result.find("alpha").unwrap() < result.find("beta").unwrap());
    assert!(!result.contains("缺项"));
}

#[test]
fn timeout_keeps_successful_branch_and_names_missing_result() {
    let result = exercise("/parallel timeout=B");
    assert!(result.contains("alpha") && !result.contains("beta"));
    for expected in ["Worker B", "超时", "缺项"] {
        assert!(result.contains(expected), "{result}");
    }
}
