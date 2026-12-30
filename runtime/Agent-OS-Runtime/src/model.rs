//! Stateless loopback chat. No DNS, redirects, proxy settings,
//! prompt logging, inherited conversation or tool calls.
use serde_json::{json, Value};
use std::time::Duration;
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    net::TcpStream,
    time::timeout,
};

const MAX_WIRE: usize = 128 * 1024;

// Never include the response body, model identifier, or prompt in a diagnostic.
#[derive(Debug, PartialEq)]
pub(crate) enum Failure {
    Connection,
    Transfer,
    Timeout,
    Http(u16),
    TooLarge,
    InvalidResponse,
}

// The per-launch bridge capability belongs only on its configured loopback
// port. Never derive or serialize it as part of a route, DB row or model input.
pub(crate) struct Bridge {
    port: u16,
    token: String,
}

impl Bridge {
    pub(crate) fn parse(
        port: Option<std::ffi::OsString>,
        token: Option<std::ffi::OsString>,
    ) -> Result<Option<Self>, &'static str> {
        const INVALID: &str = "Check AGENT_OS_SDK_PORT and AGENT_OS_SDK_TOKEN";
        let (port, token) = match (port, token) {
            (None, None) => return Ok(None),
            (Some(p), Some(t)) => (p, t),
            _ => return Err(INVALID),
        };
        let port = port
            .to_str()
            .and_then(|p| p.parse::<u16>().ok())
            .filter(|p| *p != 0)
            .ok_or(INVALID)?;
        let token = token.into_string().map_err(|_| INVALID)?;
        if token.len() != 64 || !token.bytes().all(|b| matches!(b,b'0'..=b'9' | b'a'..=b'f')) {
            return Err(INVALID);
        }
        Ok(Some(Self { port, token }))
    }

    pub(crate) fn port(&self) -> u16 {
        self.port
    }
}

fn headers(
    bridge: Option<&Bridge>,
    port: u16,
    sdk: bool,
    legacy: bool,
    id: i64,
) -> Result<String, Failure> {
    match (bridge.filter(|b| b.port == port), sdk) {
        (None, false) => Ok(String::new()),
        (Some(b), true) if !legacy && id > 0 => Ok(format!(
            "Authorization: Bearer {}\r\nX-Agent-Task: {id}\r\n",
            b.token
        )),
        _ => Err(Failure::Connection),
    }
}

pub(crate) async fn answer(
    req: &crate::placement::Request,
    bridge: Option<&Bridge>,
    limit: Duration,
) -> Result<String, Failure> {
    timeout(limit, async {
        let port = req.port;
        let auth = headers(bridge, port, req.sdk, req.legacy, req.job.id)?;
        let mut body = json!({
            "model": req.model, "stream": false,
            "messages": [{"role": "user", "content": req.prompt}]
        });
        if req.sdk {
            body["node"] = json!(req.node);
            body["session"] = json!(req.session);
            if !req.account.is_empty() {
                body["account"] = json!(req.account);
            }
        }
        let payload = serde_json::to_vec(&body).map_err(|_| Failure::InvalidResponse)?;
        let request = format!(
            "POST /v1/chat/completions HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\
             {auth}Content-Type: application/json\r\nConnection: close\r\nContent-Length: {}\r\n\r\n",
            payload.len()
        );
        let mut socket = TcpStream::connect((std::net::Ipv4Addr::LOCALHOST, port))
            .await
            .map_err(|_| Failure::Connection)?;
        socket
            .write_all(request.as_bytes())
            .await
            .map_err(|_| Failure::Transfer)?;
        socket
            .write_all(&payload)
            .await
            .map_err(|_| Failure::Transfer)?;
        let mut wire = Vec::new();
        socket
            .take(MAX_WIRE as u64 + 1)
            .read_to_end(&mut wire)
            .await
            .map_err(|_| Failure::Transfer)?;
        decode(&wire)
    })
    .await
    .map_err(|_| Failure::Timeout)?
}

// A single close-delimited exchange. Never allocate based on advertised sizes.
fn decode(wire: &[u8]) -> Result<String, Failure> {
    if wire.len() > MAX_WIRE {
        return Err(Failure::TooLarge);
    }
    let mut headers = [httparse::EMPTY_HEADER; 48];
    let mut response = httparse::Response::new(&mut headers);
    let Ok(httparse::Status::Complete(n)) = response.parse(wire) else {
        return Err(Failure::InvalidResponse);
    };
    let code = response.code.ok_or(Failure::InvalidResponse)?;
    if code != 200 {
        return Err(Failure::Http(code));
    }
    parse_body(response.headers, &wire[n..]).ok_or(Failure::InvalidResponse)
}

fn parse_body(headers: &[httparse::Header<'_>], body: &[u8]) -> Option<String> {
    let mut framed = false;
    let mut chunked = false;
    for h in headers {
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
        && (message["tool_calls"].is_null()
            || message["tool_calls"].as_array().is_some_and(Vec::is_empty))
        && (message["role"].is_null() || message["role"] == "assistant"))
        .then(|| text.to_owned())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn sdk_settings_require_a_pair_and_a_safe_capability() {
        let token = "b".repeat(64);
        let port = "50111";
        assert!(Bridge::parse(None, None).unwrap().is_none());
        assert!(Bridge::parse(Some(port.into()), None).is_err());
        assert!(Bridge::parse(None, Some(token.clone().into())).is_err());
        for invalid in ["", "0", "65536", "127.0.0.1:82"] {
            assert!(Bridge::parse(Some(invalid.into()), Some(token.clone().into())).is_err());
        }
        for invalid in [
            "a".repeat(63),
            "f".repeat(65),
            "A".repeat(64),
            "z".repeat(64),
            format!("{}\r\n", "f".repeat(62)),
        ] {
            assert!(Bridge::parse(Some(port.into()), Some(invalid.into())).is_err());
        }
    }

    #[test]
    fn only_the_reserved_port_gets_headers_on_positive_nonlegacy_tasks() {
        let token = "c".repeat(64);
        let sdk = Bridge::parse(Some("50111".into()), Some(token.clone().into())).unwrap();
        let bridge = sdk.as_ref();
        assert_eq!(
            headers(bridge, 50111, true, false, 18).unwrap(),
            format!("Authorization: Bearer {token}\r\nX-Agent-Task: 18\r\n")
        );
        for legacy in [false, true] {
            assert!(headers(bridge, 50112, false, legacy, 18)
                .unwrap()
                .is_empty());
            assert!(headers(None, 50111, false, legacy, 18).unwrap().is_empty());
        }
        assert!(headers(bridge, 50111, true, true, 18).is_err());
        assert!(headers(bridge, 50111, false, false, 18).is_err());
        assert!(headers(bridge, 50112, true, false, 18).is_err());
        assert!(headers(None, 50111, true, false, 18).is_err());
        for id in [0, -1] {
            assert!(headers(bridge, 50111, true, false, id).is_err());
        }
    }

    #[test]
    fn reply_diagnostics_and_empty_tools() {
        assert_eq!(
            decode(b"HTTP/1.1 503 Test\r\n\r\n"),
            Err(Failure::Http(503))
        );
        assert_eq!(decode(b""), Err(Failure::InvalidResponse));
        assert_eq!(decode(&vec![0; MAX_WIRE + 1]), Err(Failure::TooLarge));
        let reply = |tools: Value| {
            let data = json!({"choices":[{"message":{"role":"assistant","content":"42","tool_calls":tools}}]});
            decode(format!("HTTP/1.1 200 OK\r\n\r\n{data}").as_bytes())
        };
        assert_eq!(reply(json!([])), Ok("42".into()));
        for tools in [json!([{}]), json!({}), json!("")] {
            assert_eq!(reply(tools), Err(Failure::InvalidResponse));
        }
    }

    #[test]
    fn model_response_is_bounded_and_complete() {
        let json = r#"{"choices":[{"message":{"role":"assistant","content":"hello"}}]}"#;
        let raw = |status, header: &str, body: &str| {
            decode(format!("HTTP/1.1 {status} Test\r\n{header}\r\n\r\n{body}").as_bytes()).ok()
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
