//! `yuki setup <action>` for the Compose deployment that install.sh and install.ps1 create.
//! The files written here are the ones the Rust Host opens: its data directory is `data/`, so
//! SOUL.md, yuki.toml and platforms.toml live there, beside the .env that Compose reads.
//! No message carries a value from .env, stdin or a secret file.
mod desktop;
mod environment;
mod health;
mod http;
#[cfg(unix)]
mod manager;
mod pairing;
mod platforms;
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
        value = environment::Document::load(root)?
            .values()
            .get(name)
            .to_owned();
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

/// Pair through the running Bot's own Admin interface, with the operator credential that setup
/// created. Neither the credential nor a reply's content enters an error message.
fn desktop_pair(root: &Path) -> Result<Value, Error> {
    let credential = setting(root, "YUKI_CONTROL_OPERATOR_TOKEN", "")?;
    if credential.is_empty() {
        return Err("缺少 YUKI_CONTROL_OPERATOR_TOKEN".into());
    }
    let base = setting(root, "ADMIN_API_URL", "http://127.0.0.1:8080")?;
    let base = base.trim_end_matches('/');
    pairing::pair(&stdin()?, &|method, path, body| {
        let request = http::Request {
            method,
            url: &format!("{base}/admin/v1/{path}"),
            bearer: Some(&credential),
            body: body.map(Value::to_string),
        };
        let (status, reply) = http::send(&request, Duration::from_secs(30))?;
        Ok((status, serde_json::from_slice(&reply).unwrap_or_default()))
    })
}

fn act(options: &Options) -> Result<i32, Error> {
    let done = |value: Value| {
        println!("{value}");
        Ok(0)
    };
    match options.action.as_str() {
        "desktop-configure" => done(desktop::configure(&options.root, &stdin()?)?),
        "desktop-pair" => {
            let result = desktop_pair(&options.root)?;
            if result["code"].is_null() {
                eprintln!(
                    "配对码只显示一次，这个请求的配对码已经发出；请运行 sh deploy/pair.sh 取得新的"
                );
            }
            done(result)
        }
        "environment-check" => environment_check(options),
        "platforms-migrate" => done(platforms::migrate(&options.root, &process)?),
        "provider-presets" => {
            println!("{}", provider_presets(options.json)?);
            Ok(0)
        }
        "verify" => {
            health::verify(&options.health_url, options.timeout)?;
            println!("Yuki {RELEASE} 健康检查通过");
            Ok(0)
        }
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

/// Replace one file whole: a reader sees the previous bytes or all of the new ones.
fn write(path: &Path, content: &[u8], mode: u32, owner: Option<(u32, u32)>) -> io::Result<()> {
    let parent = path
        .parent()
        .ok_or_else(|| io::Error::other("file has no directory"))?;
    fs::create_dir_all(parent)?;
    let mut file = tempfile::Builder::new()
        .prefix(".yuki-setup-")
        .tempfile_in(parent)?;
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
    file.persist(path).map_err(|error| error.error)?;
    // The new bytes are in place; some bind mounts refuse to sync a directory.
    #[cfg(unix)]
    let _ = fs::File::open(parent).and_then(|directory| directory.sync_all());
    Ok(())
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

    #[cfg(unix)]
    #[test]
    fn a_replaced_file_takes_the_given_mode_and_leaves_no_temporary() {
        use std::os::unix::fs::PermissionsExt;
        let work = tempfile::tempdir().unwrap();
        let path = work.path().join("new/private");
        for text in ["first", "second"] {
            write(&path, text.as_bytes(), 0o600, None).unwrap();
            assert_eq!(fs::read_to_string(&path).unwrap(), text);
            let mode = fs::metadata(&path).unwrap().permissions().mode();
            assert_eq!(mode & 0o777, 0o600);
        }
        assert_eq!(fs::read_dir(path.parent().unwrap()).unwrap().count(), 1);
    }
}
