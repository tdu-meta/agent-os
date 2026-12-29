//! One in-flight, side-effect-free demo job over a loopback SSH forward.
use serde::Deserialize;
use serde_json::json;
use std::{net::TcpStream, thread::sleep, time::Duration};
use tungstenite::{
    client::{client_with_config, IntoClientRequest},
    http::{header::AUTHORIZATION, HeaderValue},
    protocol::WebSocketConfig,
    Error, HandshakeError, Message, WebSocket,
};

#[derive(Deserialize, PartialEq)]
struct Task {
    id: i64,
    input: String,
}

fn serve(
    ws: &mut WebSocket<TcpStream>,
    cache: &mut Option<(Task, Message)>,
    ms: u64,
) -> tungstenite::Result<()> {
    loop {
        let text = match ws.read()? {
            Message::Text(t) => t,
            Message::Ping(_) => {
                ws.flush()?;
                continue;
            } // automatic pong
            Message::Close(_) => return ws.flush(),
            _ => continue,
        };
        let Ok(task) = serde_json::from_str::<Task>(&text) else {
            continue;
        };
        let id = task.id;
        let cached = cache.as_ref().filter(|(key, _)| key == &task);
        if cached.is_none() {
            sleep(Duration::from_millis(ms / 2));
        }
        ws.send(Message::text(json!({"id":id, "progress":true}).to_string()))?;
        if let Some((_, reply)) = cached {
            ws.send(reply.clone())?;
            continue;
        }
        let items = super::demo::items(&task.input);
        let result = if items.is_empty() {
            json!({"id":id, "error":"请用「待办：」或「TODO:」标记会议记录中的行动项。"})
        } else {
            json!({"id":id, "result":format!("已整理 {} 条待办\n{}",items.len(),items.join("\n"))})
        };
        sleep(Duration::from_millis(ms - ms / 2));
        // Keep the reply even if the connection dies before Host commits it.
        let reply = Message::text(result.to_string());
        *cache = Some((task, reply.clone()));
        ws.send(reply)?;
    }
}

pub(super) fn run(port: u16, token: &str) -> Result<(), Box<dyn std::error::Error>> {
    let mut auth = HeaderValue::from_str(&format!("Bearer {token}"))?;
    auth.set_sensitive(true);
    let ms = std::env::var("DEMO_MS")
        .ok()
        .and_then(|s| s.parse::<u64>().ok())
        .unwrap_or(10000)
        .min(30000);
    let mut cache = None;
    let mut backoff = 200;
    loop {
        if let Ok(stream) = TcpStream::connect(("127.0.0.1", port)) {
            stream.set_read_timeout(Some(Duration::from_secs(10)))?;
            stream.set_write_timeout(Some(Duration::from_secs(10)))?;
            let mut req = format!("ws://127.0.0.1:{port}/compute").into_client_request()?;
            req.headers_mut().insert(AUTHORIZATION, auth.clone());
            let config = WebSocketConfig::default()
                .max_message_size(Some(131072))
                .max_frame_size(Some(131072));
            // Do not follow redirects with this credential.
            match client_with_config(req, stream, Some(config)) {
                Ok((mut ws, _)) => {
                    // Host sends a heartbeat every 15s. Recover from a silent tunnel.
                    ws.get_mut()
                        .set_read_timeout(Some(Duration::from_secs(35)))?;
                    backoff = 200;
                    let _ = serve(&mut ws, &mut cache, ms);
                }
                Err(HandshakeError::Failure(Error::Http(r)))
                    if matches!(r.status().as_u16(), 401 | 403) =>
                {
                    return Err("Compute 身份验证失败".into());
                }
                _ => {}
            }
        }
        sleep(Duration::from_millis(backoff));
        backoff = (backoff * 2).min(5000);
    }
}
