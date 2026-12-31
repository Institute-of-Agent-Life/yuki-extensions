//! yuki-core, which stands beside this program in the image. It has the TLS, the model client and
//! the database this one goes without. What it is asked goes in on standard input.
use super::environment::Values;
use crate::Error;
use serde_json::Value;
use std::{
    env,
    ffi::{OsStr, OsString},
    io::{self, Write},
    path::Path,
    process::{Command, Output, Stdio},
};

/// The settings an environment can hold. Any other would fail the start of the program.
fn passable(settings: &Values) -> impl Iterator<Item = (&str, &str)> {
    settings.iter().filter(|(name, value)| {
        !name.is_empty() && !name.contains(['=', '\0']) && !value.contains('\0')
    })
}

/// The command line it is started with.
pub(super) struct Core(Vec<OsString>);

impl Core {
    pub(super) fn installed() -> Self {
        let named = env::var_os("YUKI_CORE_BIN").filter(|name| !name.is_empty());
        let named = named.unwrap_or_else(|| "yuki-core".into());
        // A relative path is this directory's, wherever the program is started. A bare name is PATH's.
        let bare = Path::new(&named).components().count() == 1;
        let whole = (!bare).then(|| std::path::absolute(&named).ok()).flatten();
        Self(vec![whole.map_or(named, Into::into)])
    }

    /// A shell script in its place.
    #[cfg(all(test, unix))]
    pub(super) fn script(directory: &Path, body: &str) -> Self {
        let path = directory.join("core.sh");
        std::fs::write(&path, body).unwrap();
        Self(vec!["sh".into(), path.into()])
    }

    /// `settings` fill in what this process's own environment does not have.
    fn run(&self, arguments: &[&OsStr], input: &str, settings: &Values) -> io::Result<Output> {
        let mut command = Command::new(&self.0[0]);
        command.args(&self.0[1..]).args(arguments);
        for (name, value) in passable(settings) {
            if env::var_os(name).is_none_or(|own| own.is_empty()) {
                command.env(name, value);
            }
        }
        Self::finish(command, input)
    }

    /// Whether the Host can start with the files in `stage`, a deployment directory in small, and
    /// with these settings alone, as Compose gives them to it. `answers` is the model connection
    /// they must amount to. The report names a file and a field at most.
    pub(super) fn examine(
        &self,
        stage: &Path,
        settings: &Values,
        answers: &Value,
    ) -> io::Result<Value> {
        let mut command = Command::new(&self.0[0]);
        command
            .args(&self.0[1..])
            .args(["--data", "data", "check-install"])
            .current_dir(stage)
            .env_clear();
        for name in ["PATH", "SystemRoot"] {
            if let Some(value) = env::var_os(name) {
                command.env(name, value);
            }
        }
        command.envs(passable(settings));
        let done = Self::finish(command, &answers.to_string())?;
        if !done.status.success() {
            return Err(io::Error::other("yuki-core could not check the files"));
        }
        serde_json::from_slice(&done.stdout)
            .map_err(|_| io::Error::other("yuki-core gave no readable answer"))
    }

    fn finish(mut command: Command, input: &str) -> io::Result<Output> {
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

    /// Hand a stopped Host of this deployment what was decided about its plugins. None where the Host runs, or where
    /// there is no yuki-core to look at its data.
    pub(super) fn decide(
        &self,
        root: &Path,
        settings: &Values,
        decisions: &Value,
    ) -> Result<Option<Value>, Error> {
        let mut command = Command::new(&self.0[0]);
        command
            .args(&self.0[1..])
            .args(["--data", "data", "apply-plugins"])
            .current_dir(root);
        for (name, value) in passable(settings) {
            if env::var_os(name).is_none_or(|own| own.is_empty()) {
                command.env(name, value);
            }
        }
        let done = match Self::finish(command, &decisions.to_string()) {
            Ok(done) => done,
            Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(None),
            Err(_) => return Err("无法运行 yuki-core".into()),
        };
        Self::report(done).map(|report| (report["running"] != true).then_some(report))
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
        Self::report(done)
    }

    /// Only a reason that yuki-core marks as public is repeated: another one may quote a file or what somebody typed.
    fn report(done: Output) -> Result<Value, Error> {
        if done.status.success() {
            return serde_json::from_slice(&done.stdout)
                .map_err(|_| "yuki-core 没有给出可读的结果".into());
        }
        let reason = String::from_utf8_lossy(&done.stderr)
            .lines()
            .rev()
            .find_map(|line| {
                let line: Value = serde_json::from_str(line).ok()?;
                let reason = line["error"].as_str()?;
                Some((line["public"] == true).then(|| reason.to_owned()))
            })
            .flatten();
        Err(reason
            .unwrap_or_else(|| "yuki-core 失败，没有给出可以显示的原因".into())
            .into())
    }
}
