//! `yuki setup <action>` for the Compose deployment that install.sh and install.ps1 create.
//! The files written here are the ones the Rust Host opens: its data directory is `data/`, so
//! SOUL.md, yuki.toml and platforms.toml live there, beside the .env that Compose reads.
//! No message carries a value from .env, stdin or a secret file.
mod desktop;
mod environment;
mod platforms;
use crate::Error;
use serde_json::Value;
use std::{
    collections::{BTreeMap, BTreeSet},
    env, fs,
    io::{self, Read, Write},
    path::{Path, PathBuf},
};

/// The release whose deployment bundle this installs.
const RELEASE: &str = "4.2.1";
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
    Ok(Options {
        action: action.unwrap_or_else(|| "configure".into()),
        root,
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

fn act(options: &Options) -> Result<i32, Error> {
    let done = |value: Value| {
        println!("{value}");
        Ok(0)
    };
    match options.action.as_str() {
        "desktop-configure" => done(desktop::configure(&options.root, &stdin()?)?),
        "platforms-migrate" => done(platforms::migrate(&options.root, &process)?),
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
        for line in ["verify verify", "verify --unknown", "verify --timeout"] {
            assert!(parse(&args(line)).is_err(), "{line}");
        }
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
