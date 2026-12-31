//! The little HTTP that setup needs to reach its own Bot: one plain request to one address. An
//! https address goes through yuki-core. A credential never leaves this machine in clear text.
use super::host::Core;
use serde_json::json;
use std::{
    io::{self, Read, Write},
    net::{SocketAddr, TcpStream, ToSocketAddrs},
    time::{Duration, Instant},
};

const LIMIT: usize = 1 << 20;
const ELSEWHERE: &str = "the operator credential is sent only over https or to this machine";

pub(super) struct Request<'a> {
    pub(super) method: &'a str,
    pub(super) url: &'a str,
    pub(super) bearer: Option<&'a str>,
    pub(super) body: Option<String>,
}

fn invalid(message: &str) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, message)
}

/// `host:port` and the path of an http URL without account, query or fragment.
fn target(url: &str) -> io::Result<(String, &str)> {
    let rest = url
        .strip_prefix("http://")
        .ok_or_else(|| invalid("only a plain http address of the local Bot is supported"))?;
    let (authority, path) = match rest.find('/') {
        Some(at) => rest.split_at(at),
        None => (rest, "/"),
    };
    if authority.is_empty()
        || rest.contains(['@', '?', '#'])
        || !rest.bytes().all(|b| b.is_ascii_graphic())
    {
        return Err(invalid("invalid Bot address"));
    }
    let named = authority
        .rsplit_once(':')
        .is_some_and(|(_, port)| port.bytes().all(|b| b.is_ascii_digit()));
    let address = if named {
        authority.to_owned()
    } else {
        format!("{authority}:80")
    };
    Ok((address, path))
}

/// Whether an `host:port` authority names this machine. Where it leads is checked on connecting.
fn local(address: &str) -> bool {
    let host = address.rsplit_once(':').map_or(address, |(host, _)| host);
    let host = host.trim_start_matches('[').trim_end_matches(']');
    host.eq_ignore_ascii_case("localhost")
        || host
            .parse::<std::net::IpAddr>()
            .is_ok_and(|address| address.is_loopback())
}

/// Whether requests to this address stay on this machine.
pub(super) fn here(url: &str) -> bool {
    target(url).is_ok_and(|(address, _)| local(&address))
}

fn through(core: &Core, request: &Request, limit: Duration) -> io::Result<(u16, Vec<u8>)> {
    let wanted = json!({"method":request.method,"url":request.url,"bearer":request.bearer,
        "body":request.body,"timeout_seconds":limit.as_secs_f64()});
    let reply = core.ask("https-request", &wanted.to_string())?;
    let status = reply["status"]
        .as_u64()
        .and_then(|status| u16::try_from(status).ok())
        .ok_or_else(|| invalid("invalid reply"))?;
    let body = reply["body"]
        .as_str()
        .ok_or_else(|| invalid("invalid reply"))?;
    Ok((status, body.as_bytes().to_vec()))
}

fn chunked(mut rest: &[u8]) -> io::Result<Option<Vec<u8>>> {
    let mut body = Vec::new();
    loop {
        let Some(end) = rest.windows(2).position(|pair| pair == b"\r\n") else {
            return Ok(None);
        };
        let size = std::str::from_utf8(&rest[..end])
            .ok()
            .and_then(|line| usize::from_str_radix(line.split(';').next()?.trim(), 16).ok())
            .filter(|size| *size <= LIMIT)
            .ok_or_else(|| invalid("invalid chunk"))?;
        if size == 0 {
            return Ok(Some(body));
        }
        rest = &rest[end + 2..];
        if rest.len() < size + 2 {
            return Ok(None);
        }
        body.extend_from_slice(&rest[..size]);
        rest = &rest[size + 2..];
    }
}

/// The status and body once `raw` holds the whole reply. `closed` says no more will come.
fn reply(raw: &[u8], closed: bool) -> io::Result<Option<(u16, Vec<u8>)>> {
    let Some(end) = raw.windows(4).position(|bytes| bytes == b"\r\n\r\n") else {
        return Ok(None);
    };
    let head = std::str::from_utf8(&raw[..end]).map_err(|_| invalid("invalid reply"))?;
    let mut lines = head.split("\r\n");
    let status = lines
        .next()
        .filter(|line| line.starts_with("HTTP/1."))
        .and_then(|line| line.split(' ').nth(1)?.parse().ok())
        .ok_or_else(|| invalid("invalid reply"))?;
    let header = |name: &str| {
        lines
            .clone()
            .filter_map(|line| line.split_once(':'))
            .find(|(key, _)| key.eq_ignore_ascii_case(name))
            .map(|(_, value)| value.trim())
    };
    let body = &raw[end + 4..];
    if header("transfer-encoding").is_some_and(|value| value.eq_ignore_ascii_case("chunked")) {
        return Ok(chunked(body)?.map(|body| (status, body)));
    }
    if let Some(length) = header("content-length") {
        let length: usize = length.parse().map_err(|_| invalid("invalid reply"))?;
        return Ok(body.get(..length).map(|body| (status, body.to_vec())));
    }
    Ok(closed.then(|| (status, body.to_vec())))
}

/// The addresses a request may go to. With a credential every one of them must be this machine: a
/// hosts file or a resolver may send `localhost` elsewhere.
fn allowed(found: Vec<SocketAddr>, private: bool) -> io::Result<Vec<SocketAddr>> {
    if private && !found.iter().all(|address| address.ip().is_loopback()) {
        return Err(invalid(ELSEWHERE));
    }
    Ok(found)
}

fn connect(address: &str, private: bool, end: Instant) -> io::Result<TcpStream> {
    let mut last = io::Error::from(io::ErrorKind::NotFound);
    for address in allowed(address.to_socket_addrs()?.collect(), private)? {
        match TcpStream::connect_timeout(&address, left(end)?) {
            Ok(stream) => return Ok(stream),
            Err(error) => last = error,
        }
    }
    Err(last)
}

fn left(end: Instant) -> io::Result<Duration> {
    Some(end.saturating_duration_since(Instant::now()))
        .filter(|left| !left.is_zero())
        .ok_or_else(|| io::ErrorKind::TimedOut.into())
}

/// Send one request and read its whole reply within `limit`. Any error means that the reply is
/// unknown, never that the request had no effect.
pub(super) fn send(request: &Request, limit: Duration) -> io::Result<(u16, Vec<u8>)> {
    if request.url.starts_with("https://") {
        return through(&Core::installed(), request, limit);
    }
    let end = Instant::now() + limit;
    let (address, path) = target(request.url)?;
    if request.bearer.is_some() && !local(&address) {
        return Err(invalid(ELSEWHERE));
    }
    let mut head = format!(
        "{} {path} HTTP/1.1\r\nHost: {address}\r\nAccept: application/json\r\nConnection: close\r\n",
        request.method
    );
    if let Some(credential) = request.bearer {
        if !credential.bytes().all(|b| b.is_ascii_graphic()) {
            return Err(invalid("invalid operator credential"));
        }
        head += &format!("Authorization: Bearer {credential}\r\n");
    }
    let body = request.body.as_deref().unwrap_or_default();
    if request.body.is_some() {
        head += &format!(
            "Content-Type: application/json\r\nContent-Length: {}\r\n",
            body.len()
        );
    }
    let mut stream = connect(&address, request.bearer.is_some(), end)?;
    stream.set_write_timeout(Some(left(end)?))?;
    stream.write_all(format!("{head}\r\n{body}").as_bytes())?;
    let mut raw = Vec::new();
    let mut part = [0; 8192];
    loop {
        stream.set_read_timeout(Some(left(end)?))?;
        let count = stream.read(&mut part)?;
        raw.extend_from_slice(&part[..count]);
        if raw.len() > LIMIT {
            return Err(invalid("reply too large"));
        }
        if let Some(reply) = reply(&raw, count == 0)? {
            return Ok(reply);
        }
        if count == 0 {
            return Err(io::ErrorKind::UnexpectedEof.into());
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::{net::TcpListener, thread};

    #[test]
    fn a_reply_is_complete_by_length_chunks_or_the_end_of_the_connection() {
        let known = b"HTTP/1.1 200 OK\r\ncontent-length: 2\r\n\r\n{}";
        assert_eq!(reply(known, false).unwrap(), Some((200, b"{}".to_vec())));
        assert_eq!(reply(&known[..known.len() - 1], true).unwrap(), None);
        let parts = b"HTTP/1.1 404 Not Found\r\nTransfer-Encoding: chunked\r\n\r\n1\r\n{\r\n1\r\n}\r\n0\r\n\r\n";
        assert_eq!(reply(parts, false).unwrap(), Some((404, b"{}".to_vec())));
        assert_eq!(reply(&parts[..parts.len() - 7], true).unwrap(), None);
        let open = b"HTTP/1.0 200 OK\r\n\r\n{}";
        assert_eq!(reply(open, false).unwrap(), None);
        assert_eq!(reply(open, true).unwrap(), Some((200, b"{}".to_vec())));
        assert!(reply(b"SSH-2.0\r\n\r\n", true).is_err());
    }

    #[test]
    fn addresses_are_plain_http_without_an_account_or_query() {
        for (url, expected) in [
            (
                "http://127.0.0.1:8080/healthz",
                ("127.0.0.1:8080", "/healthz"),
            ),
            ("http://bot", ("bot:80", "/")),
            ("http://[::1]:8080/", ("[::1]:8080", "/")),
            ("http://[::1]/", ("[::1]:80", "/")),
        ] {
            let (address, path) = target(url).unwrap();
            assert_eq!((address.as_str(), path), expected);
        }
        for url in [
            "https://bot/",
            "http://",
            "http://a@bot/",
            "http://bot/\r\nX: 1",
        ] {
            assert!(target(url).is_err(), "{url:?}");
        }
    }

    #[test]
    fn a_credential_goes_in_clear_text_only_to_this_machine() {
        for (address, expected) in [
            ("127.0.0.1:8080", true),
            ("[::1]:80", true),
            ("LocalHost:80", true),
            ("bot:8080", false),
            ("192.168.1.2:80", false),
            ("localhost.example:80", false),
            ("127.0.0.1.example:80", false),
        ] {
            assert_eq!(local(address), expected, "{address}");
        }
        let request = Request {
            method: "GET",
            url: "http://192.0.2.1/admin/v1/health",
            bearer: Some("private-word"),
            body: None,
        };
        let error = send(&request, Duration::from_secs(1)).unwrap_err();
        assert_eq!(error.kind(), io::ErrorKind::InvalidData);
        assert!(!error.to_string().contains("private-word"));
    }

    #[test]
    fn a_local_name_that_leads_elsewhere_gets_no_credential() {
        let found = |addresses: &[&str]| -> Vec<SocketAddr> {
            addresses.iter().map(|a| a.parse().unwrap()).collect()
        };
        let mixed = found(&["127.0.0.1:80", "192.0.2.1:80"]);
        assert!(allowed(mixed.clone(), true).is_err());
        assert_eq!(allowed(mixed.clone(), false).unwrap(), mixed);
        let here = found(&["127.0.0.1:80", "[::1]:80"]);
        assert_eq!(allowed(here.clone(), true).unwrap(), here);
    }

    #[test]
    fn a_redirect_is_a_reply_and_the_credential_follows_it_nowhere() {
        let other = TcpListener::bind("127.0.0.1:0").unwrap();
        other.set_nonblocking(true).unwrap();
        let to = format!("http://{}/taken", other.local_addr().unwrap());
        let server = TcpListener::bind("127.0.0.1:0").unwrap();
        let url = format!("http://{}/x", server.local_addr().unwrap());
        let worker = thread::spawn(move || {
            let (mut stream, _) = server.accept().unwrap();
            let count = stream.read(&mut [0; 4096]).unwrap();
            let reply =
                format!("HTTP/1.1 307 Moved\r\nLocation: {to}\r\nContent-Length: 0\r\n\r\n");
            stream.write_all(reply.as_bytes()).unwrap();
            count
        });
        let request = Request {
            method: "GET",
            url: &url,
            bearer: Some("token"),
            body: None,
        };
        let (status, _) = send(&request, Duration::from_secs(5)).unwrap();
        assert!(worker.join().unwrap() > 0);
        assert_eq!(status, 307);
        assert_eq!(
            other.accept().unwrap_err().kind(),
            io::ErrorKind::WouldBlock
        );
    }

    #[cfg(unix)]
    #[test]
    fn an_https_address_is_reached_through_the_core_and_nothing_shows_in_its_arguments() {
        let work = tempfile::tempdir().unwrap();
        let seen = work.path().join("seen");
        let request = Request {
            method: "POST",
            url: "https://bot.example/admin/v1/persons",
            bearer: Some("private-word"),
            body: Some("{}".into()),
        };
        let core = Core::script(
            work.path(),
            &format!(
                "echo \"$*\" > '{0}.args'\ncat > '{0}'\necho '{{\"status\":409,\"body\":\"{{}}\"}}'\n",
                seen.display()
            ),
        );
        let limit = Duration::from_secs(5);
        assert_eq!(
            through(&core, &request, limit).unwrap(),
            (409, b"{}".to_vec())
        );
        let arguments = std::fs::read_to_string(work.path().join("seen.args")).unwrap();
        assert_eq!(arguments.trim(), "https-request");
        let asked: serde_json::Value =
            serde_json::from_slice(&std::fs::read(&seen).unwrap()).unwrap();
        assert_eq!(
            asked,
            json!({"method":"POST","url":request.url,"bearer":"private-word","body":"{}",
                "timeout_seconds":5.0})
        );
        let core = Core::script(work.path(), "cat > /dev/null\nexit 1\n");
        assert!(through(&core, &request, limit).is_err());
    }

    #[test]
    fn a_connection_closed_before_the_reply_is_an_error() {
        let server = TcpListener::bind("127.0.0.1:0").unwrap();
        let url = format!("http://{}/x", server.local_addr().unwrap());
        let worker = thread::spawn(move || {
            let (mut stream, _) = server.accept().unwrap();
            let mut seen = [0; 4096];
            let count = stream.read(&mut seen).unwrap();
            String::from_utf8(seen[..count].to_vec()).unwrap()
        });
        let request = Request {
            method: "POST",
            url: &url,
            bearer: Some("token"),
            body: Some("{}".into()),
        };
        assert!(send(&request, Duration::from_secs(5)).is_err());
        let seen = worker.join().unwrap();
        assert!(seen.starts_with("POST /x HTTP/1.1\r\n"));
        assert!(seen.contains("Authorization: Bearer token\r\n"));
    }
}
