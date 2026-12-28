//! Black-box lifecycle tests against the real binary and its local subprocess.
use serde_json::{json, Value};
use std::{
    fs,
    io::{BufRead, BufReader, Read, Write},
    net::TcpStream,
    path::PathBuf,
    process::{Child, Command, Stdio},
    time::Duration,
};
use tungstenite::{client, WebSocket};

struct Temp(PathBuf);
impl Temp {
    fn new(label: &str) -> Self {
        let dir = std::env::temp_dir().join(format!(
            "aos-{}-{}-{}",
            std::process::id(),
            label,
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        fs::create_dir(&dir).unwrap();
        Self(dir)
    }
}
impl Drop for Temp {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}
struct Host {
    proc: Child,
    addr: String,
}
impl Drop for Host {
    fn drop(&mut self) {
        let _ = self.proc.kill();
        let _ = self.proc.wait();
    }
}
impl Host {
    fn launch(data: &Temp, delay: u32) -> Self {
        let mut proc = Command::new(env!("CARGO_BIN_EXE_agent-os-runtime"))
            .current_dir(&data.0)
            .env("PORT", "0")
            .env("DEMO_MS", delay.to_string())
            .env("AGENT_OS_DB", data.0.join("test.db"))
            .stdout(Stdio::piped())
            .spawn()
            .unwrap();
        let mut line = String::new();
        BufReader::new(proc.stdout.take().unwrap())
            .read_line(&mut line)
            .unwrap();
        let addr = line
            .split("http://")
            .nth(1)
            .unwrap()
            .split_whitespace()
            .next()
            .unwrap()
            .to_owned();
        Self { addr, proc }
    }
    fn tcp(&self) -> TcpStream {
        let s = TcpStream::connect(&self.addr).unwrap();
        s.set_read_timeout(Some(Duration::from_secs(6))).unwrap();
        s
    }
    fn post(
        &self,
        session: &str,
        key: &str,
        kind: &str,
        body: &str,
        hold: i64,
        expected: u16,
    ) -> String {
        let data =
            json!({"session":session,"request_id":key,"kind":kind,"text":body,"hold_ms":hold})
                .to_string();
        let mut stream = self.tcp();
        write!(stream,"POST /api/messages HTTP/1.1\r\nHost: {}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",self.addr,data.len(),data).unwrap();
        let mut reply = String::new();
        stream.read_to_string(&mut reply).unwrap();
        assert!(
            reply.starts_with(&format!("HTTP/1.1 {expected} ")),
            "{reply}"
        );
        reply.split_once("\r\n\r\n").unwrap().1.into()
    }
    fn listen(&self, session: &str, after: i64) -> WebSocket<TcpStream> {
        client(
            format!("ws://{}/ws?session={session}&after={after}", self.addr),
            self.tcp(),
        )
        .unwrap()
        .0
    }
}
fn until(ws: &mut WebSocket<TcpStream>, target: &str) -> Vec<Value> {
    let mut rows = vec![];
    for _ in 0..40 {
        let row: Value = serde_json::from_str(ws.read().unwrap().to_text().unwrap()).unwrap();
        let finished = row["stage"] == target;
        rows.push(row);
        if finished {
            return rows;
        }
    }
    panic!("stage not seen: {target}")
}
#[test]
fn dispatch_chat_reconnect() {
    let data = Temp::new("dispatch");
    let host = Host::launch(&data, 1200);
    let mut ws = host.listen("a", 0);
    let notes = "待办：确认需求\n待办：做一次试跑\nTODO: 记录结果";
    host.post("a", "1", "dispatch", notes, 0, 202);
    let trace = until(&mut ws, "running");
    assert!(trace.iter().any(|e| e["stage"] == "ack"));
    let t = std::time::Instant::now();
    host.post("a", "2", "ask", "MVP 是什么意思？", 0, 202);
    let instant = until(&mut ws, "answer");
    assert!(!instant.iter().any(|e| e["stage"] == "delivered"));
    assert!(instant.last().unwrap()["text"]
        .as_str()
        .unwrap()
        .contains("最小可行产品"));
    println!(
        "HTTP submit to WebSocket direct answer, loopback: {:?}",
        t.elapsed()
    );
    let cursor = instant.last().unwrap()["seq"].as_i64().unwrap();
    drop(ws);
    assert!(host
        .post("a", "1", "dispatch", notes, 0, 202)
        .contains("\"duplicate\":true"));
    host.post("a", "1", "dispatch", "changed", 0, 409);
    let mut second = host.listen("b", 0);
    host.post("b", "1", "ask", "ping", 0, 202);
    assert!(until(&mut second, "answer")
        .iter()
        .all(|e| e["session"] == "b"));
    let mut ws = host.listen("a", cursor);
    let tail = until(&mut ws, "delivered");
    assert!(tail
        .iter()
        .all(|e| e["seq"].as_i64().unwrap() > cursor && e["session"] == "a"));
    assert!(tail.last().unwrap()["text"]
        .as_str()
        .unwrap()
        .contains("3. 记录结果"));
}
#[test]
fn restart_running_and_queued() {
    let data = Temp::new("resume");
    let host = Host::launch(&data, 2000);
    let mut ws = host.listen("s", 0);
    host.post("s", "task", "dispatch", "TODO: verify", 0, 202);
    until(&mut ws, "running");
    drop(ws);
    drop(host);
    let host = Host::launch(&data, 500);
    let mut ws = host.listen("s", 0);
    until(&mut ws, "recovered");
    host.post("s", "busy", "ask", "ping", 1800, 202);
    until(&mut ws, "callback_queued");
    drop(ws);
    drop(host);
    let host = Host::launch(&data, 100);
    let trace = until(&mut host.listen("s", 0), "delivered");
    let stages = trace
        .iter()
        .map(|e| e["stage"].as_str().unwrap())
        .collect::<Vec<_>>();
    assert!(
        stages.ends_with(&["callback_queued", "answer", "delivered"]),
        "{stages:?}"
    );
    assert_eq!(stages.iter().filter(|s| **s == "returned").count(), 1);
}
#[test]
fn no_model_and_explicit_failure() {
    let data = Temp::new("offline");
    let host = Host::launch(&data, 10);
    let mut ws = host.listen("s", 0);
    host.post("s", "q", "ask", "open question", 0, 202);
    until(&mut ws, "waiting_model");
    host.post("s", "bad", "dispatch", "Not a marked action", 0, 202);
    let trace = until(&mut ws, "failed");
    assert!(trace.last().unwrap()["text"]
        .as_str()
        .unwrap()
        .contains("TODO"));
    host.post("s", "next", "ask", "ping", 0, 202);
    until(&mut ws, "answer");
}

#[test]
fn local_host_entry_and_health() {
    let data = Temp::new("local");
    let host = Host::launch(&data, 100);
    for (path, want) in [
        ("/api/health", "local-demo"),
        ("/api/sessions", "[]"),
        ("/api/events?session=main", "[]"),
        ("/", "载入会议记录"),
    ] {
        let mut stream = host.tcp();
        write!(
            stream,
            "GET {path} HTTP/1.1\r\nHost: {}\r\nOrigin: http://{}\r\nConnection: close\r\n\r\n",
            host.addr, host.addr
        )
        .unwrap();
        let mut reply = String::new();
        stream.read_to_string(&mut reply).unwrap();
        assert!(
            reply.starts_with("HTTP/1.1 200 ") && reply.contains(want),
            "local request failed for {path}"
        );
    }
}
