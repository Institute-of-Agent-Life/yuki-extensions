//! `yuki setup <action>` for the Compose deployment that install.sh and install.ps1 create.
//! The files written here are the ones the Rust Host opens: its data directory is `data/`, so
//! yuki.toml and platforms.toml live there, beside the .env that Compose reads. The persona is the
//! one file SOUL_FILE names.
//! No message carries a value from .env, stdin or a secret file.
mod change;
mod desktop;
mod environment;
mod health;
mod host;
mod http;
#[cfg(unix)]
mod manager;
mod pairing;
mod platforms;
mod plugins;
mod terminal;
mod wizard;
use crate::Error;
use serde_json::Value;
use std::{
    collections::{BTreeMap, BTreeSet},
    env, fs,
    io::{self, Read, Write},
    path::{Path, PathBuf},
    time::Duration,
};

/// The release whose deployment bundle this installs.
const RELEASE: &str = "4.2.1";
/// Upstream 4.2.1's `yuki setup provider-presets --json`, one preset to a line.
const PRESETS: &str = include_str!("../inputs/provider-presets.json");
const HEALTH: &str = "http://127.0.0.1:8080/healthz";
const ACTIONS: [&str; 10] = [
    "configure",
    "validate",
    "apply-pending",
    "verify",
    "environment-check",
    "desktop-configure",
    "desktop-pair",
    "provider-presets",
    "platforms-migrate",
    "snowluma",
];
const VALUES: [&str; 5] = [
    "--deployment-root",
    "--health-url",
    "--timeout",
    "--image",
    "--url",
];
const SWITCHES: [&str; 4] = ["--no-color", "--json", "--disable", "--network"];

struct Options {
    action: String,
    root: PathBuf,
    network: bool,
    url: String,
    json: bool,
    no_color: bool,
    health_url: String,
    timeout: Duration,
}

/// Whether these arguments are upstream's `yuki setup` ones. Like upstream, no action means
/// `configure`, and options may stand before the action.
pub(crate) fn claims(args: &[String]) -> bool {
    args.first().is_none_or(|first| {
        let name = first.split('=').next().unwrap_or(first);
        ACTIONS.contains(&name) || VALUES.contains(&name) || SWITCHES.contains(&name)
    })
}

fn parse(args: &[String]) -> Result<Options, Error> {
    let mut action = None;
    let mut values: BTreeMap<&str, String> = BTreeMap::new();
    let mut switches: BTreeSet<&str> = BTreeSet::new();
    let mut rest = args.iter();
    while let Some(arg) = rest.next() {
        let (name, inline) = match arg.split_once('=') {
            Some((name, value)) if name.starts_with("--") => (name, Some(value.to_owned())),
            _ => (arg.as_str(), None),
        };
        if VALUES.contains(&name) {
            let value = match inline {
                Some(value) => value,
                None => rest
                    .next()
                    .cloned()
                    .ok_or_else(|| format!("{name} requires a value"))?,
            };
            values.insert(name, value);
        } else if inline.is_none() && SWITCHES.contains(&name) {
            switches.insert(name);
        } else if action.is_none() && ACTIONS.contains(&arg.as_str()) {
            action = Some(arg.clone());
        } else {
            return Err("unknown yuki setup argument".into());
        }
    }
    let root = match values.remove("--deployment-root") {
        Some(root) => std::path::absolute(root)?,
        None => env::current_dir()?,
    };
    let timeout = match values.remove("--timeout") {
        Some(value) => value
            .parse::<f64>()
            .ok()
            .and_then(|seconds| Duration::try_from_secs_f64(seconds).ok())
            .ok_or("--timeout requires a number of seconds")?,
        None => Duration::from_secs(180),
    };
    Ok(Options {
        action: action.unwrap_or_else(|| "configure".into()),
        root,
        network: switches.contains("--network"),
        url: values.remove("--url").unwrap_or_default(),
        json: switches.contains("--json"),
        no_color: switches.contains("--no-color"),
        health_url: values
            .remove("--health-url")
            .unwrap_or_else(|| HEALTH.into()),
        timeout,
    })
}

fn process(name: &str) -> Option<String> {
    env::var(name).ok()
}

fn stdin() -> Result<String, Error> {
    let mut input = String::new();
    io::stdin()
        .take(1 << 20)
        .read_to_string(&mut input)
        .map_err(|_| "无法读取标准输入")?;
    Ok(input)
}

/// A deployment setting: this process's environment first, then the root's own .env.
fn setting(root: &Path, name: &str, fallback: &str) -> Result<String, Error> {
    let mut value = process(name).unwrap_or_default();
    if value.trim().is_empty() && root.join(".env").is_file() {
        let document = environment::Document::load(root)?;
        // Only Compose reads the account, and only by this spelling.
        let found = if name == "YUKI_RUNTIME_UID" {
            document.values()
        } else {
            document.settings()
        };
        value = found.get(name).to_owned();
    }
    Ok(match value.trim() {
        "" => fallback.to_owned(),
        value => value.to_owned(),
    })
}

#[cfg(unix)]
fn environment_check(options: &Options) -> Result<i32, Error> {
    let root = &options.root;
    let socket = setting(root, "SANDBOX_SOCKET", "/run/yuki-sandbox/manager.sock")?;
    let store = setting(root, "WORKSPACE_DIRECTORY", "workspace")?;
    let uid = setting(root, "YUKI_RUNTIME_UID", "10001")?
        .parse::<u32>()
        .map_err(|_| "YUKI_RUNTIME_UID is not a user id")?;
    // Relative settings are relative to the deployment, as upstream reads them.
    env::set_current_dir(root)?;
    let (result, passed) = if options.network {
        let result = manager::network(Path::new(&socket), &options.url, Duration::from_secs(90));
        let passed = result["stage"] == "ok";
        (result, passed)
    } else {
        let limit = Duration::from_secs(7);
        let result = manager::check(Path::new(&socket), Path::new(&store), uid, limit);
        let passed = result["ok"] == true;
        (result, passed)
    };
    println!("{result}");
    Ok(i32::from(!passed))
}

#[cfg(not(unix))]
fn environment_check(_: &Options) -> Result<i32, Error> {
    println!(r#"{{"ok":false,"error":"linux_host_required"}}"#);
    Ok(1)
}

fn provider_presets(json: bool) -> Result<String, Error> {
    let presets: Value = serde_json::from_str(PRESETS)?;
    if json {
        return Ok(presets.to_string());
    }
    let lines = presets.as_array().into_iter().flatten().map(|preset| {
        ["display_name", "protocol", "default_base_url"]
            .map(|name| preset[name].as_str().unwrap_or_default())
            .join("\t")
    });
    Ok(lines.collect::<Vec<_>>().join("\n"))
}

/// The running Bot's own Admin interface, with one operator credential. Neither the credential nor a reply's
/// content enters an error message.
/// Whose credential a request carries. The operator's own token governs everything here and goes no further
/// than this machine; one that was given for the address goes there.
#[derive(Clone, Copy, PartialEq)]
enum Credential {
    Own,
    Given,
}

fn administrate<T>(
    root: &Path,
    (credential, whose): (&str, Credential),
    work: impl FnOnce(pairing::Admin) -> Result<T, Error>,
) -> Result<T, Error> {
    let base = setting(root, "ADMIN_API_URL", "http://127.0.0.1:8080")?;
    let base = base.trim_end_matches('/');
    if whose == Credential::Own && !http::here(base) {
        return Err("ADMIN_API_URL 不是本机地址，YUKI_CONTROL_OPERATOR_TOKEN 不会发往其他机器；请在运行 Bot 的机器上执行".into());
    }
    work(&|method, path, body| {
        let request = http::Request {
            method,
            url: &format!("{base}/admin/v1/{path}"),
            bearer: Some(credential),
            body: body.map(Value::to_string),
        };
        let (status, reply) = http::send(&request, Duration::from_secs(30))?;
        Ok((status, serde_json::from_slice(&reply).unwrap_or_default()))
    })
}

/// Pair with the operator credential that setup created.
fn desktop_pair(root: &Path) -> Result<Value, Error> {
    let credential = setting(root, "YUKI_CONTROL_OPERATOR_TOKEN", "")?;
    if credential.is_empty() {
        return Err("缺少 YUKI_CONTROL_OPERATOR_TOKEN".into());
    }
    let input = stdin()?;
    let own = (credential.as_str(), Credential::Own);
    administrate(root, own, |admin| pairing::pair(&input, admin))
}

/// The credential the caller of a management command names for it.
fn given_credential() -> Option<String> {
    process("YUKI_CONTROL_CREDENTIAL").filter(|value| !value.trim().is_empty())
}

/// The plugins the running Bot knows, asked with the credential given for it, else with the operator's own.
fn known_plugins(root: &Path) -> Result<plugins::States, Error> {
    let (credential, whose) = match given_credential() {
        Some(given) => (given, Credential::Given),
        None => {
            let own = setting(root, "YUKI_CONTROL_OPERATOR_TOKEN", "")?;
            (own, Credential::Own)
        }
    };
    if credential.is_empty() {
        return Err("缺少 YUKI_CONTROL_CREDENTIAL".into());
    }
    administrate(root, (credential.trim(), whose), plugins::known)
}

/// Carry out the plugin choice of the guided setup: in the data of a stopped Host, else through the running one.
fn apply_pending(root: &Path) -> Result<String, Error> {
    let none = "○ 没有待应用的插件配置";
    if !change::left(root)? && !taken(&root.join(plugins::PENDING))? {
        return Ok(none.into());
    }
    let _held = held(root)?;
    if !taken(&root.join(plugins::PENDING))? {
        return Ok(none.into());
    }
    let told = |changed: usize| match changed {
        0 => none.to_owned(),
        changed => format!("✓ 已应用 {changed} 个插件的批准与启用状态"),
    };
    if root.join("data/yuki.toml").is_file() {
        let settings = if root.join(".env").is_file() {
            environment::Document::load(root)?.settings()
        } else {
            environment::Values::default()
        };
        let core = host::Core::installed();
        let decide = |body: &Value| core.decide(root, &settings, body);
        if let Some(changed) = plugins::apply_stopped(root, &decide)? {
            return Ok(told(changed));
        }
    }
    // As upstream's client: named for this run, never taken from the deployment.
    let credential = given_credential().ok_or("缺少 YUKI_CONTROL_CREDENTIAL")?;
    let given = (credential.trim(), Credential::Given);
    let changed = administrate(root, given, |admin| plugins::apply(root, admin))?;
    Ok(told(changed.unwrap_or_default()))
}

/// The guided setup, on this terminal or on whatever standard input is.
fn guided(options: &Options) -> i32 {
    let core = host::Core::installed();
    let place = wizard::Place {
        root: &options.root,
        check: &|connection| {
            core.ask("check-model", &connection.to_string())
                .unwrap_or_default()
        },
        verify: &|stage, settings, connection| core.examine(stage, settings, connection),
        plugins: &|| known_plugins(&options.root),
    };
    let (mut keyboard, mut output) = (terminal::Console, io::stdout());
    let color = terminal::colored(options.no_color);
    let mut ui = terminal::Terminal::new(color, &mut keyboard, &mut output);
    wizard::run(&place, &mut ui)
}

/// `verify`: upstream's list, once the Bot reports itself well and of this release.
fn verify(options: &Options) -> Result<i32, Error> {
    let report = health::verify(&options.health_url, options.timeout)?;
    let root = &options.root;
    let values = desktop::configured(root)?;
    let standing = desktop::standing(root, &values)?;
    if !standing.found {
        return Err("无法读取 webui-config/model_profiles.toml".into());
    }
    let auxiliary = standing.auxiliary;
    let (mut keyboard, mut output) = (terminal::Console, io::stdout());
    let color = terminal::colored(options.no_color);
    let mut ui = terminal::Terminal::new(color, &mut keyboard, &mut output);
    health::show(&mut ui, &report, auxiliary, &values);
    Ok(0)
}

fn act(options: &Options) -> Result<i32, Error> {
    let done = |value: Value| {
        println!("{value}");
        Ok(0)
    };
    match options.action.as_str() {
        "configure" => Ok(guided(options)),
        "validate" => {
            let _held = lock(&options.root)?;
            if change::left(&options.root)? {
                return Err("上一次 yuki setup 的修改没有写完；先重跑 yuki setup".into());
            }
            let core = host::Core::installed();
            let verify = |stage: &Path, settings: &environment::Values, connection: &Value| {
                core.examine(stage, settings, connection)
            };
            desktop::validate(&options.root, &verify)?;
            println!("✓ 配置通过本地严格验证；未发起任何计费 API 请求");
            Ok(0)
        }
        "apply-pending" => {
            println!("{}", apply_pending(&options.root)?);
            Ok(0)
        }
        "desktop-configure" => {
            let input = stdin()?;
            let _held = held(&options.root)?;
            // One text request to the model just chosen, as upstream's setup sends it.
            let check = |connection: &Value| {
                host::Core::installed()
                    .ask("check-model", &connection.to_string())
                    .unwrap_or_default()
            };
            let core = host::Core::installed();
            let verify = |stage: &Path, settings: &environment::Values, connection: &Value| {
                core.examine(stage, settings, connection)
            };
            done(desktop::configure(&options.root, &input, &check, &verify)?)
        }
        "desktop-pair" => done(desktop_pair(&options.root)?),
        "environment-check" => environment_check(options),
        "platforms-migrate" => done(migrate(&options.root, &host::Core::installed())?),
        "provider-presets" => {
            println!("{}", provider_presets(options.json)?);
            Ok(0)
        }
        "verify" => verify(options),
        "snowluma" => Err("setup snowluma belongs to yuki-core; nothing was changed".into()),
        action => Err(format!(
            "yuki setup {action} is not available in the Rust image; nothing was changed"
        )
        .into()),
    }
}

/// The exit code: 0 done, 1 refused or failed, 2 wrong arguments.
pub(crate) fn run(args: &[String]) -> i32 {
    match parse(args) {
        Ok(options) => act(&options).unwrap_or_else(|error| {
            eprintln!("{error}");
            1
        }),
        Err(error) => {
            eprintln!("{error}");
            2
        }
    }
}

/// The owner of an existing path. Root runs platforms-migrate, and what it writes must stay
/// readable to the account that runs the Host.
#[cfg(unix)]
fn owner(path: &Path) -> io::Result<Option<(u32, u32)>> {
    use std::os::unix::fs::MetadataExt;
    let meta = fs::metadata(path)?;
    Ok(Some((meta.uid(), meta.gid())))
}

#[cfg(not(unix))]
fn owner(path: &Path) -> io::Result<Option<(u32, u32)>> {
    fs::metadata(path).map(|_| None)
}

/// Write a private file on Windows: its access list names this account and no other.
#[cfg(windows)]
fn private(path: &Path) -> io::Result<()> {
    let account = format!(
        "{}\\{}",
        env::var("USERDOMAIN").unwrap_or_default(),
        env::var("USERNAME").unwrap_or_default()
    );
    let done = std::process::Command::new("icacls")
        .arg(path)
        .args(["/inheritance:r", "/grant:r"])
        .arg(format!("{account}:(F)"))
        .stdin(std::process::Stdio::null())
        .output()?;
    if done.status.success() {
        Ok(())
    } else {
        Err(io::Error::other(
            "the file could not be made private to this Windows account",
        ))
    }
}

/// The whole of a file under a temporary name beside its own.
fn stage(
    path: &Path,
    content: &[u8],
    mode: u32,
    owner: Option<(u32, u32)>,
) -> io::Result<tempfile::NamedTempFile> {
    let parent = path
        .parent()
        .ok_or_else(|| io::Error::other("file has no directory"))?;
    fs::create_dir_all(parent)?;
    let mut file = tempfile::Builder::new()
        .prefix(".yuki-setup-")
        .tempfile_in(parent)?;
    // Before the content, which may be a credential.
    #[cfg(windows)]
    if mode & 0o077 == 0 {
        private(file.path())?;
    }
    file.write_all(content)?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::{MetadataExt, PermissionsExt, fchown};
        if let Some((uid, gid)) = owner {
            let made = file.as_file().metadata()?;
            if (made.uid(), made.gid()) != (uid, gid) {
                fchown(file.as_file(), Some(uid), Some(gid))?;
            }
        }
        file.as_file()
            .set_permissions(fs::Permissions::from_mode(mode))?;
    }
    #[cfg(not(unix))]
    let _ = (mode, owner);
    file.as_file().sync_all()?;
    Ok(file)
}

/// The new name is in place; some bind mounts refuse to sync a directory.
fn settle(path: &Path) {
    #[cfg(unix)]
    let _ = path
        .parent()
        .map(|parent| fs::File::open(parent).and_then(|directory| directory.sync_all()));
    #[cfg(not(unix))]
    let _ = path;
}

/// Replace one file whole: a reader sees the previous bytes or all of the new ones. `unchanged` is
/// asked when only the exchange of names is left. False when it says no, and the file stays.
fn replace(
    path: &Path,
    content: &[u8],
    mode: u32,
    owner: Option<(u32, u32)>,
    unchanged: &dyn Fn() -> bool,
) -> io::Result<bool> {
    let staged = stage(path, content, mode, owner)?;
    if !unchanged() {
        return Ok(false);
    }
    staged.persist(path).map_err(|error| error.error)?;
    settle(path);
    Ok(true)
}

/// Publish a file whole where there is none. False when one is there, which stays as it is.
fn add(path: &Path, content: &[u8], mode: u32, owner: Option<(u32, u32)>) -> io::Result<bool> {
    if fs::symlink_metadata(path).is_ok() {
        return Ok(false);
    }
    match stage(path, content, mode, owner)?.persist_noclobber(path) {
        Ok(_) => {
            settle(path);
            Ok(true)
        }
        Err(error) if error.error.kind() == io::ErrorKind::AlreadyExists => Ok(false),
        Err(error) => Err(error.error),
    }
}

#[cfg(windows)]
type DeploymentLock = fs::File;

#[cfg(unix)]
#[derive(Debug)]
struct DeploymentLock(fs::File);

#[cfg(unix)]
impl Drop for DeploymentLock {
    fn drop(&mut self) {
        // A concurrent fork can keep the same open file description until exec.
        // End the lock at the end of this change even if another descriptor survives.
        let _ = self.0.unlock();
    }
}

/// One setup at a time in a deployment directory. The directory itself is locked, so nothing
/// stays behind.
#[cfg(unix)]
fn lock(root: &Path) -> Result<DeploymentLock, Error> {
    let directory = fs::File::open(root).map_err(|_| "部署目录无法打开")?;
    locked(directory.try_lock())?;
    Ok(DeploymentLock(directory))
}

/// The lock, and with it the rest of a change that a stopped setup had confirmed.
fn held(root: &Path) -> Result<DeploymentLock, Error> {
    let held = lock(root)?;
    for name in change::finish(root)?.into_iter().flatten() {
        eprintln!("上一次 yuki setup 被中断后 {name} 又被改动过，已保留现在的内容");
    }
    Ok(held)
}

/// A directory that cannot be locked, as on some shared folders, is not set up: two runs could
/// each write half of an installation.
#[cfg(unix)]
fn locked(outcome: Result<(), fs::TryLockError>) -> Result<(), Error> {
    outcome.map_err(|error| match error {
        fs::TryLockError::WouldBlock => BUSY.into(),
        fs::TryLockError::Error(_) => UNLOCKABLE.into(),
    })
}

/// Windows locks no directory: a file nobody else may open, gone when it is closed.
#[cfg(windows)]
fn lock(root: &Path) -> Result<DeploymentLock, Error> {
    use std::os::windows::fs::OpenOptionsExt;
    const DELETE_ON_CLOSE: u32 = 0x0400_0000;
    fs::OpenOptions::new()
        .write(true)
        .create(true)
        .truncate(false)
        .share_mode(0)
        .custom_flags(DELETE_ON_CLOSE)
        .open(root.join(".yuki-setup.lock"))
        .map_err(|_| BUSY.into())
}

const BUSY: &str = "另一次 yuki setup 正在修改这个部署目录；等它结束后重跑";
#[cfg(unix)]
const UNLOCKABLE: &str =
    "部署目录所在的文件系统不支持加锁；未做任何修改。请把部署目录放到本机磁盘后重跑";

/// Whether a name is taken. Only "not found" says that it is free: a path that cannot be looked at may
/// be the very thing that has to be taken over.
fn taken(path: &Path) -> Result<bool, Error> {
    match fs::symlink_metadata(path) {
        Ok(_) => Ok(true),
        Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(false),
        Err(_) => Err("部署目录里有无法查看的文件；未做任何修改".into()),
    }
}

/// The working directories of upgrades that did not come to their end.
fn unfinished(data: &Path) -> Result<bool, Error> {
    let hidden = "data 目录无法查看；未做任何修改";
    let items = match fs::read_dir(data) {
        Ok(items) => items,
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(false),
        Err(_) => return Err(hidden.into()),
    };
    for item in items {
        let name = item.map_err(|_| hidden)?.file_name();
        if name.to_string_lossy().starts_with(".python-upgrade-") {
            return Ok(true);
        }
    }
    Ok(false)
}

/// Whether yuki-core has to look at this deployment: deploy/start.sh asks it for the same files.
fn concerned(root: &Path) -> Result<bool, Error> {
    let data = root.join("data");
    let models = setting(
        root,
        "MODEL_PROFILES_FILE",
        "webui-config/model_profiles.toml",
    )?;
    for path in [
        data.join("yuki.db"),
        data.join("yuki.db.application.lock"),
        root.join(models),
        data.join(".python-upgrade.json"),
    ] {
        if taken(&path)? {
            return Ok(true);
        }
    }
    unfinished(&data)
}

/// Whether a Host has this data directory and no upgrade is open in it. Whoever keeps it busy then is that
/// Host, which an installer that is run again finds at work.
fn in_use(data: &Path) -> Result<bool, Error> {
    Ok(taken(&data.join("core.sqlite"))?
        && !unfinished(data)?
        && (!taken(&data.join("yuki.db"))? || taken(&data.join(".python-upgrade.json"))?))
}

/// Have yuki-core take over a Python Yuki's data, or name what it cannot carry over. Its answer
/// comes before anything is written here, and any other than a finished takeover ends the setup.
fn take_over(root: &Path, core: &host::Core) -> Result<Option<Value>, Error> {
    let data = root.join("data");
    if !concerned(root)? {
        return Ok(None);
    }
    let settings = if root.join(".env").is_file() {
        environment::Document::load(root)?.settings()
    } else {
        environment::Values::default()
    };
    let arguments: [&std::ffi::OsStr; 5] = [
        "--data".as_ref(),
        data.as_os_str(),
        "upgrade".as_ref(),
        "--deployment-root".as_ref(),
        root.as_os_str(),
    ];
    let report = core.act(&arguments, &settings)?;
    match report["status"].as_str() {
        Some("complete" | "host_present" | "no_python_database") => Ok(Some(report)),
        // The old Bot may still change its settings. A copy made now would be taken for the last one.
        Some("waiting_for_the_python_bot_to_stop") => {
            Err("旧的 Python Bot 还在运行；未做任何修改。停止它后重跑".into())
        }
        Some("data_directory_busy") if in_use(&data)? => Ok(None),
        _ => Err("yuki-core 没有完成升级；未做任何修改".into()),
    }
}

fn migrate(root: &Path, core: &host::Core) -> Result<Value, Error> {
    let _held = held(root)?;
    let upgrade = take_over(root, core)?;
    let mut result = platforms::migrate(root, &process)?;
    if let Some(upgrade) = upgrade {
        result["upgrade"] = upgrade;
    }
    Ok(result)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn args(line: &str) -> Vec<String> {
        line.split_whitespace().map(str::to_owned).collect()
    }

    #[test]
    fn upstream_arguments_are_claimed_and_existing_commands_are_not() {
        for line in [
            "",
            "--deployment-root /deploy",
            "--deployment-root=/deploy",
            "environment-check --network",
            "desktop-pair --deployment-root /app",
        ] {
            assert!(claims(&args(line)), "{line}");
        }
        for line in [
            "init --dir x",
            "doctor",
            "native",
            "verify-release a b",
            "authority",
        ] {
            assert!(!claims(&args(line)), "{line}");
        }
        let options = parse(&args("--deployment-root /deploy")).unwrap();
        assert_eq!(options.action, "configure");
        assert_eq!(options.root, std::path::absolute("/deploy").unwrap());
        assert_eq!(parse(&args("--no-color verify")).unwrap().action, "verify");
        for line in [
            "verify verify",
            "verify --unknown",
            "verify --timeout",
            "verify --timeout soon",
            "verify --timeout -1",
        ] {
            assert!(parse(&args(line)).is_err(), "{line}");
        }
    }

    #[test]
    fn presets_are_listed_as_upstream_prints_them() {
        let listed: Value = serde_json::from_str(&provider_presets(true).unwrap()).unwrap();
        assert_eq!(listed.as_array().unwrap().len(), 25);
        let text = provider_presets(false).unwrap();
        assert_eq!(text.lines().count(), 25);
        assert_eq!(
            text.lines().next(),
            Some("OpenAI\tresponses\thttps://api.openai.com/v1")
        );
    }

    #[test]
    fn an_added_file_never_replaces_one_and_a_directory_has_one_setup_at_a_time() {
        let work = tempfile::tempdir().unwrap();
        let path = work.path().join("new/file");
        assert!(add(&path, b"first", 0o600, None).unwrap());
        assert!(!add(&path, b"second", 0o600, None).unwrap());
        assert_eq!(fs::read(&path).unwrap(), b"first");
        assert_eq!(fs::read_dir(path.parent().unwrap()).unwrap().count(), 1);

        let held = lock(work.path()).unwrap();
        #[cfg(unix)]
        let _inherited = held.0.try_clone().unwrap();
        assert_eq!(lock(work.path()).unwrap_err().to_string(), BUSY);
        drop(held);
        drop(lock(work.path()).unwrap());
        assert_eq!(fs::read_dir(work.path()).unwrap().count(), 1);
    }

    #[test]
    fn the_operators_own_token_stays_on_this_machine() {
        let work = tempfile::tempdir().unwrap();
        for elsewhere in [
            "https://yuki.example",
            "http://192.0.2.7:8080",
            "https://127.0.0.1:8443",
        ] {
            let env = format!("ADMIN_API_URL={elsewhere}\nYUKI_CONTROL_OPERATOR_TOKEN=own-token\n");
            fs::write(work.path().join(".env"), env).unwrap();
            let own = ("own-token", Credential::Own);
            let sent = administrate(work.path(), own, |_| Ok(()));
            assert!(sent.is_err(), "{elsewhere}");
        }
        for (address, here) in [
            ("http://127.0.0.1:8080", true),
            ("http://[::1]:1/x", true),
            ("http://localhost.example", false),
        ] {
            assert_eq!(http::here(address), here, "{address}");
        }
    }

    #[cfg(unix)]
    #[test]
    fn a_directory_without_locks_is_refused() {
        for kind in [
            io::ErrorKind::Unsupported,
            io::ErrorKind::PermissionDenied,
            io::ErrorKind::Other,
        ] {
            let refused = locked(Err(fs::TryLockError::Error(kind.into())));
            assert_eq!(refused.unwrap_err().to_string(), UNLOCKABLE);
        }
        locked(Ok(())).unwrap();
    }

    #[test]
    fn a_change_made_while_the_new_file_is_written_stays() {
        let work = tempfile::tempdir().unwrap();
        let path = work.path().join(".env");
        fs::write(&path, "A=1\n").unwrap();
        let done = replace(&path, b"A=2\n", 0o600, None, &|| {
            // The staged file is complete by now; somebody saves a change before the exchange.
            assert_eq!(fs::read_dir(work.path()).unwrap().count(), 2);
            fs::write(&path, "A=theirs\n").unwrap();
            fs::read(&path).unwrap() == b"A=1\n"
        });
        assert!(!done.unwrap());
        assert_eq!(fs::read_to_string(&path).unwrap(), "A=theirs\n");
        assert_eq!(fs::read_dir(work.path()).unwrap().count(), 1);
    }

    #[cfg(unix)]
    #[test]
    fn a_python_deployment_is_handed_to_the_core_before_anything_is_written() {
        let work = tempfile::tempdir().unwrap();
        let root = work.path().join("root");
        fs::create_dir_all(root.join("data")).unwrap();
        fs::write(
            root.join(".env"),
            "TELEGRAM_BOT_TOKEN=token\nYUKI_UPGRADE_HISTORY_ONLY=yes\n",
        )
        .unwrap();
        let unused = host::Core::script(work.path(), "exit 9\n");
        assert!(take_over(&root, &unused).unwrap().is_none());

        fs::write(root.join("data/yuki.db"), "python").unwrap();
        let refusing = host::Core::script(
            work.path(),
            "echo '{\"error\":\"persons 2\",\"public\":true}' >&2\nexit 1\n",
        );
        let error = migrate(&root, &refusing).unwrap_err().to_string();
        assert_eq!(error, "persons 2");
        let quoting = host::Core::script(
            work.path(),
            "echo '{\"error\":\"invalid type: string \\\"canary\\\"\"}' >&2\nexit 1\n",
        );
        let error = migrate(&root, &quoting).unwrap_err().to_string();
        assert!(
            error.contains("yuki-core") && !error.contains("canary"),
            "{error}"
        );
        assert_eq!(fs::read_dir(root.join("data")).unwrap().count(), 1);

        let before = fs::read(root.join(".env")).unwrap();
        for (answer, word) in [
            (
                "{\"status\":\"waiting_for_the_python_bot_to_stop\"}",
                "停止它",
            ),
            ("{\"status\":\"something_new\"}", "没有完成"),
            ("{}", "没有完成"),
        ] {
            let unfinished = host::Core::script(work.path(), &format!("echo '{answer}'\n"));
            let error = migrate(&root, &unfinished).unwrap_err().to_string();
            assert!(error.contains(word), "{error}");
            assert_eq!(fs::read(root.join(".env")).unwrap(), before);
            assert_eq!(fs::read_dir(root.join("data")).unwrap().count(), 1);
        }

        let taking = host::Core::script(
            work.path(),
            "printf '{\"status\":\"complete\",\"arguments\":\"%s\",\"accepted\":\"%s\"}' \"$*\" \"$YUKI_UPGRADE_HISTORY_ONLY\"\n",
        );
        let result = migrate(&root, &taking).unwrap();
        assert_eq!(result["migrated"], serde_json::json!(["telegram"]));
        let root = root.display();
        assert_eq!(
            result["upgrade"],
            serde_json::json!({"status":"complete","accepted":"yes",
                "arguments":format!("--data {root}/data upgrade --deployment-root {root}")})
        );
    }

    #[cfg(unix)]
    #[test]
    fn the_core_is_asked_about_everything_the_start_script_asks_it_about() {
        use std::os::unix::fs::PermissionsExt;
        let work = tempfile::tempdir().unwrap();
        let refusing = host::Core::script(
            work.path(),
            "echo '{\"error\":\"asked\",\"public\":true}' >&2\nexit 1\n",
        );
        let deployment = |name: &str| {
            let root = work.path().join(name);
            fs::create_dir_all(root.join("data")).unwrap();
            fs::write(
                root.join(".env"),
                "TELEGRAM_BOT_TOKEN=token\nMODEL_PROFILES_FILE=mine/models.toml\n",
            )
            .unwrap();
            root
        };
        for (index, left) in [
            "data/yuki.db",
            "data/yuki.db.application.lock",
            "data/.python-upgrade.json",
            "data/.python-upgrade-abc/operation.json",
            "mine/models.toml",
        ]
        .into_iter()
        .enumerate()
        {
            let root = deployment(&format!("left-{index}"));
            fs::create_dir_all(root.join(left).parent().unwrap()).unwrap();
            fs::write(root.join(left), "{}").unwrap();
            let error = migrate(&root, &refusing).unwrap_err().to_string();
            assert_eq!(error, "asked", "{left}");
            assert!(!root.join("data/platforms.toml").exists(), "{left}");
        }

        // What cannot be looked at is not absent. An account no mode stops has nothing to show here.
        let root = deployment("hidden");
        let data = root.join("data");
        fs::set_permissions(&data, fs::Permissions::from_mode(0o000)).unwrap();
        let stopped = fs::read_dir(&data).is_err();
        let result = migrate(&root, &refusing);
        fs::set_permissions(&data, fs::Permissions::from_mode(0o700)).unwrap();
        if stopped {
            assert!(result.unwrap_err().to_string().contains("无法查看"));
        }

        // A Host at work is no open upgrade; one beside an unfinished upgrade is not taken for that.
        let busy = host::Core::script(work.path(), "echo '{\"status\":\"data_directory_busy\"}'\n");
        let root = deployment("running");
        fs::write(root.join("data/yuki.db.application.lock"), "").unwrap();
        assert!(migrate(&root, &busy).is_err());
        fs::write(root.join("data/core.sqlite"), "").unwrap();
        fs::create_dir(root.join("data/.python-upgrade-abc")).unwrap();
        assert!(migrate(&root, &busy).is_err());
        fs::remove_dir(root.join("data/.python-upgrade-abc")).unwrap();
        let result = migrate(&root, &busy).unwrap();
        assert_eq!(result["migrated"], serde_json::json!(["telegram"]));
    }

    #[cfg(unix)]
    #[test]
    fn a_replaced_file_takes_the_given_mode_and_leaves_no_temporary() {
        use std::os::unix::fs::PermissionsExt;
        let work = tempfile::tempdir().unwrap();
        let path = work.path().join("new/private");
        for text in ["first", "second"] {
            assert!(replace(&path, text.as_bytes(), 0o600, None, &|| true).unwrap());
            assert_eq!(fs::read_to_string(&path).unwrap(), text);
            let mode = fs::metadata(&path).unwrap().permissions().mode();
            assert_eq!(mode & 0o777, 0o600);
        }
        assert_eq!(fs::read_dir(path.parent().unwrap()).unwrap().count(), 1);
    }
}
