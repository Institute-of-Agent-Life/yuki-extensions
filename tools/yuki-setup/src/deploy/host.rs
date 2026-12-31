//! yuki-core, which stands beside this program in the image. It has the TLS, the model client and
//! the database this one goes without. What it is asked goes in on standard input.
use super::environment::Values;
use crate::Error;
use serde_json::Value;
use std::{
    env,
    ffi::{OsStr, OsString},
    io::{self, Write},
    process::{Command, Output, Stdio},
};

/// The command line it is started with.
pub(super) struct Core(Vec<OsString>);

impl Core {
    pub(super) fn installed() -> Self {
        let named = env::var_os("YUKI_CORE_BIN").filter(|name| !name.is_empty());
        Self(vec![named.unwrap_or_else(|| "yuki-core".into())])
    }

    /// A shell script in its place.
    #[cfg(all(test, unix))]
    pub(super) fn script(directory: &std::path::Path, body: &str) -> Self {
        let path = directory.join("core.sh");
        std::fs::write(&path, body).unwrap();
        Self(vec!["sh".into(), path.into()])
    }

    /// `settings` fill in what this process's own environment does not have.
    fn run(&self, arguments: &[&OsStr], input: &str, settings: &Values) -> io::Result<Output> {
        let mut command = Command::new(&self.0[0]);
        command.args(&self.0[1..]).args(arguments);
        for (name, value) in settings.iter() {
            if env::var_os(name).is_none_or(|own| own.is_empty()) {
                command.env(name, value);
            }
        }
        let mut child = command
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()?;
        if let Some(mut stdin) = child.stdin.take()
            && let Err(error) = stdin.write_all(input.as_bytes())
            && error.kind() != io::ErrorKind::BrokenPipe
        {
            // It is gone or broken either way; do not leave it behind.
            let _ = child.kill();
            let _ = child.wait();
            return Err(error);
        }
        child.wait_with_output()
    }

    /// The JSON it answers one request on standard input with.
    pub(super) fn ask(&self, command: &str, input: &str) -> io::Result<Value> {
        let done = self.run(&[command.as_ref()], input, &Values::default())?;
        if !done.status.success() {
            return Err(io::Error::other("yuki-core could not send the request"));
        }
        serde_json::from_slice(&done.stdout)
            .map_err(|_| io::Error::other("yuki-core gave no readable answer"))
    }

    /// The JSON report of a command, or the reason yuki-core gives for refusing it.
    pub(super) fn act(&self, arguments: &[&OsStr], settings: &Values) -> Result<Value, Error> {
        let done = self
            .run(arguments, "", settings)
            .map_err(|_| "找不到 yuki-core；用 YUKI_CORE_BIN 指定它")?;
        if done.status.success() {
            return serde_json::from_slice(&done.stdout)
                .map_err(|_| "yuki-core 没有给出可读的结果".into());
        }
        let reason = String::from_utf8_lossy(&done.stderr)
            .lines()
            .rev()
            .find_map(|line| {
                let line: Value = serde_json::from_str(line).ok()?;
                line["error"].as_str().map(str::to_owned)
            });
        Err(reason
            .unwrap_or_else(|| "yuki-core 失败，没有给出原因".into())
            .into())
    }
}
