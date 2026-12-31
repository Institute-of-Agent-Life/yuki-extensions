//! `environment-check`: whether this account can use the sandbox through the Manager's Unix
//! socket. It reads one status and starts nothing; `--network` sends one request out.
use serde_json::{Value, json};
use std::{
    io::{self, BufRead, BufReader, Read, Write},
    os::unix::net::UnixStream,
    path::Path,
    sync::mpsc,
    thread,
    time::Duration,
};

const REPLY: u64 = 262_144;
const FAILED: &str = "manager_connection_failed";

fn exchange(socket: &Path, method: &str, args: &Value) -> io::Result<Value> {
    let mut stream = UnixStream::connect(socket)?;
    let request = json!({"method":method,"args":args,"request_id":format!("deployment-{method}")});
    stream.write_all(format!("{request}\n").as_bytes())?;
    let mut line = String::new();
    BufReader::new(stream.take(REPLY)).read_line(&mut line)?;
    Ok(serde_json::from_str(&line)?)
}

/// One request and its reply within `limit` in all, however slowly the Manager answers.
fn ask(socket: &Path, method: &'static str, args: Value, limit: Duration) -> Option<Value> {
    let (sender, receiver) = mpsc::channel();
    let socket = socket.to_owned();
    thread::spawn(move || {
        let _ = sender.send(exchange(&socket, method, &args));
    });
    receiver
        .recv_timeout(limit)
        .ok()?
        .ok()
        .filter(Value::is_object)
}

fn truthy(value: &Value) -> bool {
    match value {
        Value::Null | Value::Bool(false) => false,
        Value::String(text) => !text.is_empty(),
        _ => true,
    }
}

pub(super) fn check(socket: &Path, store: &Path, expected_uid: u32, limit: Duration) -> Value {
    use rustix::fs::{Access, AtFlags, CWD, Mode, OFlags, accessat, open};
    if rustix::process::geteuid().as_raw() != expected_uid {
        return json!({"ok":false,"error":"bot_uid_required","expected_uid":expected_uid});
    }
    let writable = Access::WRITE_OK | Access::EXEC_OK;
    if !store.is_dir() || accessat(CWD, store, writable, AtFlags::EACCESS).is_err() {
        return json!({"ok":false,"error":"artifact_store_not_writable"});
    }
    let lock = OFlags::RDWR | OFlags::NOFOLLOW | OFlags::CLOEXEC;
    if open(store.join(".artifact.lock"), lock, Mode::empty()).is_err() {
        return json!({"ok":false,"error":"artifact_lock_not_writable"});
    }
    // Only these two answers matter; the rest of the status is not for the public.
    match ask(socket, "environment_status", json!({}), limit) {
        Some(status) if !truthy(&status["error"]) => {
            if status["ready"] == true && status["workspace"] == "/workspace" {
                json!({"ok":true,"uid":expected_uid,"manager":"connected","workspace":"/workspace"})
            } else {
                json!({"ok":false,"error":"persistent_environment_not_ready"})
            }
        }
        _ => json!({"ok":false,"error":FAILED}),
    }
}

pub(super) fn network(socket: &Path, url: &str, limit: Duration) -> Value {
    ask(
        socket,
        "environment_network_check",
        json!({"url":url}),
        limit,
    )
    .unwrap_or_else(|| json!({"error":FAILED}))
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::{fs, os::unix::net::UnixListener, time::Instant};

    const LIMIT: Duration = Duration::from_secs(5);

    fn uid() -> u32 {
        rustix::process::geteuid().as_raw()
    }

    /// Answers one connection and gives back what it was sent.
    fn manager(socket: &Path, reply: &'static str) -> thread::JoinHandle<Value> {
        let listener = UnixListener::bind(socket).unwrap();
        thread::spawn(move || {
            let (mut stream, _) = listener.accept().unwrap();
            let mut line = String::new();
            BufReader::new(stream.try_clone().unwrap())
                .read_line(&mut line)
                .unwrap();
            stream.write_all(reply.as_bytes()).unwrap();
            serde_json::from_str(&line).unwrap()
        })
    }

    #[test]
    fn a_ready_manager_is_asked_once_and_only_public_fields_are_shown() {
        for (reply, expected) in [
            (
                "{\"ready\":true,\"workspace\":\"/workspace\",\"private_task\":\"not-public\"}\n",
                json!({"ok":true,"uid":uid(),"manager":"connected","workspace":"/workspace"}),
            ),
            (
                "{\"ready\":false,\"workspace\":\"/workspace\"}\n",
                json!({"ok":false,"error":"persistent_environment_not_ready"}),
            ),
            (
                "{\"ready\":true,\"workspace\":\"/elsewhere\"}\n",
                json!({"ok":false,"error":"persistent_environment_not_ready"}),
            ),
            (
                "{\"error\":\"private\",\"ready\":true,\"workspace\":\"/workspace\"}\n",
                json!({"ok":false,"error":FAILED}),
            ),
            ("not json\n", json!({"ok":false,"error":FAILED})),
        ] {
            let work = tempfile::tempdir().unwrap();
            fs::write(work.path().join(".artifact.lock"), "").unwrap();
            let socket = work.path().join("m.sock");
            let served = manager(&socket, reply);
            assert_eq!(check(&socket, work.path(), uid(), LIMIT), expected);
            assert_eq!(
                served.join().unwrap(),
                json!({"method":"environment_status","args":{},
                    "request_id":"deployment-environment_status"})
            );
        }
    }

    #[test]
    fn each_missing_condition_is_named_before_the_manager_is_asked() {
        let work = tempfile::tempdir().unwrap();
        let socket = work.path().join("m.sock");
        let error = |uid| check(&socket, work.path(), uid, LIMIT)["error"].clone();
        assert_eq!(error(uid() + 1), "bot_uid_required");
        assert_eq!(
            check(&socket, &work.path().join("absent"), uid(), LIMIT)["error"],
            "artifact_store_not_writable"
        );
        assert_eq!(error(uid()), "artifact_lock_not_writable");
        fs::write(work.path().join(".artifact.lock"), "").unwrap();
        drop(UnixListener::bind(&socket).unwrap());
        assert_eq!(error(uid()), FAILED);
    }

    #[test]
    fn a_silent_manager_ends_at_the_limit() {
        let work = tempfile::tempdir().unwrap();
        let socket = work.path().join("m.sock");
        let _silent = UnixListener::bind(&socket).unwrap();
        let begun = Instant::now();
        let result = network(&socket, "", Duration::from_millis(200));
        assert_eq!(result, json!({"error":FAILED}));
        assert!(begun.elapsed() < LIMIT);
    }
}
