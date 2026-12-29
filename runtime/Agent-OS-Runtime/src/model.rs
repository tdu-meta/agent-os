//! Stateless, unauthenticated local chat only. No DNS, redirects, proxy settings,
//! prompt logging, inherited conversation or tool calls.
use serde_json::{json, Value};
use std::time::Duration;
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    net::TcpStream,
    time::timeout,
};

const MAX_WIRE: usize = 128 * 1024;

pub(crate) async fn answer(port: u16, name: &str, prompt: &str) -> Option<String> {
    timeout(Duration::from_secs(60), async {
        let payload = serde_json::to_vec(&json!({
            "model": name, "stream": false,
            "messages": [{"role": "user", "content": prompt}]
        }))
        .ok()?;
        let request = format!(
            "POST /v1/chat/completions HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\
             Content-Type: application/json\r\nConnection: close\r\nContent-Length: {}\r\n\r\n",
            payload.len()
        );
        let mut socket = TcpStream::connect((std::net::Ipv4Addr::LOCALHOST, port))
            .await
            .ok()?;
        socket.write_all(request.as_bytes()).await.ok()?;
        socket.write_all(&payload).await.ok()?;
        let mut wire = Vec::new();
        socket
            .take(MAX_WIRE as u64 + 1)
            .read_to_end(&mut wire)
            .await
            .ok()?;
        parse(&wire)
    })
    .await
    .ok()?
}

// A single close-delimited exchange. Never allocate based on advertised sizes.
fn parse(wire: &[u8]) -> Option<String> {
    if wire.len() > MAX_WIRE {
        return None;
    }
    let mut headers = [httparse::EMPTY_HEADER; 48];
    let mut response = httparse::Response::new(&mut headers);
    let httparse::Status::Complete(n) = response.parse(wire).ok()? else {
        return None;
    };
    if response.code != Some(200) {
        return None;
    }
    let body = &wire[n..];
    let mut framed = false;
    let mut chunked = false;
    for h in response.headers.iter() {
        if h.name.eq_ignore_ascii_case("content-length") {
            if framed || std::str::from_utf8(h.value).ok()?.parse::<usize>().ok()? != body.len() {
                return None;
            }
            framed = true;
        } else if h.name.eq_ignore_ascii_case("transfer-encoding") {
            if framed || !h.value.eq_ignore_ascii_case(b"chunked") {
                return None;
            }
            framed = true;
            chunked = true;
        }
    }
    let mut decoded = Vec::new();
    let body = if chunked {
        let mut rest = body;
        loop {
            if !rest.first()?.is_ascii_hexdigit() {
                return None;
            }
            let httparse::Status::Complete((start, size)) =
                httparse::parse_chunk_size(rest).ok()?
            else {
                return None;
            };
            let end = start.checked_add(usize::try_from(size).ok()?)?;
            decoded.extend_from_slice(rest.get(start..end)?);
            rest = rest.get(end..)?.strip_prefix(b"\r\n")?;
            if size == 0 {
                if !rest.is_empty() {
                    return None;
                }
                break;
            }
        }
        decoded.as_slice()
    } else {
        body
    };
    let data: Value = serde_json::from_slice(body).ok()?;
    let message = &data["choices"][0]["message"];
    let text = message["content"].as_str()?.trim();
    (!text.is_empty()
        && text.len() <= 16384
        && message["tool_calls"].is_null()
        && (message["role"].is_null() || message["role"] == "assistant"))
        .then(|| text.to_owned())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn model_response_is_bounded_and_complete() {
        let json = r#"{"choices":[{"message":{"role":"assistant","content":"hello"}}]}"#;
        let raw = |status, header: &str, body: &str| {
            parse(format!("HTTP/1.1 {status} Test\r\n{header}\r\n\r\n{body}").as_bytes())
        };
        let length = format!("Content-Length: {}", json.len());
        let te = "Transfer-Encoding: chunked";
        let chunk = format!("{:x}\r\n{json}\r\n", json.len());
        assert_eq!(raw(200, &length, json).as_deref(), Some("hello"));
        assert_eq!(
            raw(200, te, &format!("{chunk}0\r\n\r\n")).as_deref(),
            Some("hello")
        );
        assert_eq!(raw(200, te, &chunk), None);
        assert_eq!(raw(200, &format!("{length}\r\n{te}"), json), None);
        assert_eq!(raw(302, &length, json), None);
        assert_eq!(raw(200, "Content-Length: 1", json), None);
        assert_eq!(raw(200, "Content-Length: 2", "{}"), None);
        assert_eq!(
            raw(200, "X: y", &format!("{json}{}", " ".repeat(MAX_WIRE))),
            None
        );
    }
}
