//! The plugins of the deployment's own folder: what the guided setup lists, and `apply-pending`, which has the
//! running Host approve and enable the chosen ones.
use super::{RELEASE, pairing};
use crate::Error;
use serde::Deserialize;
use serde_json::{Value, json};
use std::{
    collections::{BTreeMap, BTreeSet},
    fs, io,
    path::Path,
};

/// Upstream's plugin API; its manifests may name it or an earlier minor version, of which there is none.
const API: &str = "10.0";
pub(super) const PENDING: &str = "data/setup/pending.json";
pub(super) const RESTART: &str = "data/setup/restart-required";
const PERMISSIONS: [&str; 44] = [
    "message.current.read",
    "message.reply.read",
    "message.history.read",
    "message.private.send",
    "message.group.send",
    "message.media.send",
    "person.current.read",
    "person.read",
    "person.alias.read",
    "person.alias.write",
    "group.current.read",
    "group.read",
    "group.members.read",
    "group.settings.write",
    "memory.person.read",
    "memory.group.read",
    "memory.search",
    "memory.write",
    "memory.delete",
    "agent.run",
    "agent.session",
    "web.search",
    "web.read",
    "network.http.allowlisted",
    "network.http.unrestricted",
    "vision.analyze",
    "media.current.read",
    "media.artifact.create",
    "automation.read",
    "automation.manage_self",
    "plugin.config.read",
    "plugin.config.write",
    "onebot.read",
    "onebot.send",
    "onebot.mutate",
    "prompt.context.register",
    "prompt.guidance.register",
    "tool.register",
    "command.register",
    "event.subscribe",
    "background.worker",
    "notification.publish",
    "notification.agent",
    "storage.private",
];

/// What the list shows of a manifest. The Host reads all of it again before it runs anything.
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Manifest {
    pub(super) id: String,
    pub(super) name: String,
    pub(super) version: String,
    description: String,
    entrypoint: String,
    plugin_api: String,
    yuki_requires: String,
    #[serde(default)]
    pub(super) permissions: Vec<String>,
    #[serde(default, rename = "secrets")]
    _secrets: Vec<String>,
    #[serde(default, rename = "network")]
    _network: toml::Table,
    #[serde(default, rename = "limits")]
    _limits: toml::Table,
}

/// The numbers of a release version.
fn numbers(text: &str) -> Option<Vec<u32>> {
    let mut numbers: Vec<u32> = text
        .trim()
        .split('.')
        .map(|part| part.parse().ok())
        .collect::<Option<_>>()?;
    while numbers.last() == Some(&0) {
        numbers.pop();
    }
    Some(numbers)
}

/// Whether this release satisfies a specifier such as `>=4.0.0,<5.0`.
fn satisfied(specifier: &str) -> bool {
    let Some(ours) = numbers(RELEASE) else {
        return false;
    };
    specifier.split(',').map(str::trim).all(|part| {
        let split = part.find(|c: char| c.is_ascii_digit()).unwrap_or(0);
        let (operator, version) = part.split_at(split);
        numbers(version).is_some_and(|wanted| match operator.trim() {
            ">=" => ours >= wanted,
            "<=" => ours <= wanted,
            ">" => ours > wanted,
            "<" => ours < wanted,
            "==" => ours == wanted,
            "!=" => ours != wanted,
            _ => false,
        })
    })
}

impl Manifest {
    fn read(folder: &Path) -> Option<Self> {
        let text = fs::read_to_string(folder.join("plugin.toml")).ok()?;
        let manifest: Self = toml::from_str(&text).ok()?;
        let id = manifest.id.as_str();
        let edge = |c: Option<char>| c.is_some_and(|c| c.is_ascii_alphanumeric());
        let named = folder.file_name().and_then(|name| name.to_str()) == Some(id)
            && id.len() <= 128
            && id
                .bytes()
                .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b".-".contains(&b))
            && edge(id.chars().next())
            && edge(id.chars().next_back());
        // These end up on the operator's terminal.
        let shown = |text: &str, longest: usize| {
            (1..=longest).contains(&text.chars().count()) && !text.contains(char::is_control)
        };
        let valid = named
            && shown(&manifest.name, 128)
            && shown(&manifest.version, 64)
            && (1..=1000).contains(&manifest.description.chars().count())
            && manifest.entrypoint.contains(':')
            && manifest.plugin_api.trim() == API
            && satisfied(&manifest.yuki_requires)
            && manifest
                .permissions
                .iter()
                .all(|name| PERMISSIONS.contains(&name.as_str()));
        valid.then_some(manifest)
    }
}

/// The plugins that can be approved, and the folders that hold none, by name.
pub(super) fn found(root: &Path) -> Result<(Vec<Manifest>, Vec<String>), Error> {
    let mut folders = Vec::new();
    match fs::read_dir(root.join("plugins")) {
        Ok(items) => {
            for item in items {
                let path = item?.path();
                if path.join("plugin.toml").is_file() {
                    folders.push(path);
                }
            }
        }
        Err(error) if error.kind() == io::ErrorKind::NotFound => {}
        Err(_) => return Err("插件目录无法读取".into()),
    }
    folders.sort();
    let (mut valid, mut invalid) = (Vec::new(), Vec::new());
    for folder in folders {
        let name = folder.file_name().unwrap_or_default().to_string_lossy();
        if name.starts_with('.') {
            continue;
        }
        match Manifest::read(&folder) {
            Some(manifest) => valid.push(manifest),
            None => invalid.push(name.replace(char::is_control, "?")),
        }
    }
    Ok((valid, invalid))
}

/// The choice as `apply-pending` reads it.
pub(super) fn pending(selected: &[String]) -> Result<String, Error> {
    let choice = json!({"schema_version":1,"selected_plugins":selected});
    Ok(serde_json::to_string_pretty(&choice)? + "\n")
}

fn names(value: &Value) -> Option<BTreeSet<&str>> {
    value.as_array()?.iter().map(Value::as_str).collect()
}

/// What is known of one plugin before the guided setup asks about it.
pub(super) struct State {
    pub(super) enabled: bool,
    /// None for one that is chosen and not applied yet: its approval is still to be given.
    approved: Option<BTreeSet<String>>,
}

impl State {
    /// Whether it is on with an approval of exactly what its manifest asks for now.
    pub(super) fn holds(&self, requested: &BTreeSet<&str>) -> bool {
        self.enabled
            && self.approved.as_ref().is_none_or(|approved| {
                approved
                    .iter()
                    .map(String::as_str)
                    .eq(requested.iter().copied())
            })
    }
}

pub(super) type States = BTreeMap<String, State>;

/// The saved choice that is not applied yet, if there is one.
pub(super) fn chosen(root: &Path) -> Result<Option<States>, Error> {
    let broken = "待应用插件配置损坏；未执行任何插件状态变更";
    let raw = match fs::read(root.join(PENDING)) {
        Ok(raw) => raw,
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(None),
        Err(_) => return Err(broken.into()),
    };
    let choice: Value = serde_json::from_slice(&raw).map_err(|_| broken)?;
    let selected = names(&choice["selected_plugins"])
        .filter(|_| choice["schema_version"] == 1)
        .ok_or(broken)?;
    let state = |id: &str| {
        let state = State {
            enabled: true,
            approved: None,
        };
        (id.to_owned(), state)
    };
    Ok(Some(selected.into_iter().map(state).collect()))
}

/// The plugins as the running Host has them.
pub(super) fn known(admin: pairing::Admin) -> Result<States, Error> {
    let listed = pairing::read(admin, "plugins")?;
    let state = |row: &Value| {
        let approved = names(&row["approved_permissions"])?;
        let state = State {
            enabled: row["enabled"] == true && row["status"] != "discovered",
            approved: Some(approved.into_iter().map(str::to_owned).collect()),
        };
        Some((row["plugin_id"].as_str()?.to_owned(), state))
    };
    let states = listed
        .as_array()
        .and_then(|rows| rows.iter().map(state).collect());
    states.ok_or_else(|| "Bot 管理接口没有给出插件列表".into())
}

/// Carry the saved choice out through the running Host. How many plugins were switched, or `None` when there was
/// no choice. The saved choice goes only when all of it is done, so a run that stopped can be repeated.
pub(super) fn apply(root: &Path, admin: pairing::Admin) -> Result<Option<usize>, Error> {
    let path = root.join(PENDING);
    let invalid = "待应用插件配置无效";
    let raw = match fs::read(&path) {
        Ok(raw) => raw,
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(None),
        Err(_) => return Err(invalid.into()),
    };
    let choice: Value = serde_json::from_slice(&raw).map_err(|_| invalid)?;
    let selected = names(&choice["selected_plugins"])
        .filter(|_| choice["schema_version"] == 1)
        .ok_or(invalid)?;
    let act = |id: &str, action: &str, mut body: Value| -> Result<(), Error> {
        let revision = if action == "discover" {
            json!(0)
        } else {
            pairing::read(admin, &format!("plugins/{id}"))?["revision"].clone()
        };
        body["expected_revision"] = revision;
        let request = super::desktop::uuid4()?;
        let path = format!("plugins/{id}/actions/{action}");
        let done = pairing::change(admin, &path, &request, body)?;
        if done["success"] == false || !done["error_category"].is_null() {
            return Err(format!("插件 {id} 的 {action} 没有完成；重跑 apply-pending").into());
        }
        Ok(())
    };
    act("yuki", "discover", json!({}))?;
    let listed = pairing::read(admin, "plugins")?;
    let unreadable = "Bot 管理接口没有给出插件列表";
    let rows: Vec<(&str, bool)> = listed
        .as_array()
        .ok_or(unreadable)?
        .iter()
        .map(|row| Some((row["plugin_id"].as_str()?, row["enabled"] == true)))
        .collect::<Option<_>>()
        .ok_or(unreadable)?;
    if !selected
        .iter()
        .all(|wanted| rows.iter().any(|(id, _)| id == wanted))
    {
        return Err("选择的插件已不存在或 Manifest 无效".into());
    }
    let mut changed = 0;
    for (id, enabled) in rows {
        let wanted = selected.contains(id);
        if wanted {
            let state = pairing::read(admin, &format!("plugins/{id}"))?;
            let status = state["status"].as_str().unwrap_or_default();
            let requested = names(&state["requested_permissions"]).ok_or(unreadable)?;
            if ["discovered", "pending_approval"].contains(&status)
                || state["manifest_hash_matches"] == false
                || names(&state["approved_permissions"]) != Some(requested)
            {
                let granted = json!({"permissions":state["requested_permissions"]});
                act(id, "approve", granted)?;
            }
        }
        if wanted != enabled {
            act(id, if wanted { "enable" } else { "disable" }, json!({}))?;
            changed += 1;
        }
    }
    fs::remove_file(&path)?;
    Ok(Some(changed))
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::cell::RefCell;

    const MANIFEST: &str = "id = \"monitor\"\nname = \"Monitor\"\nversion = \"1.0.0\"\ndescription = \"d\"\nentrypoint = \"m:P\"\nplugin_api = \"10.0\"\nyuki_requires = \">=4.0.0,<5.0\"\npermissions = [\"web.read\"]\n[limits]\nstorage_mb = 1\n";

    #[test]
    fn only_a_manifest_this_release_runs_can_be_approved() {
        let work = tempfile::tempdir().unwrap();
        assert!(found(work.path()).unwrap().0.is_empty());
        for (folder, text) in [
            ("monitor", MANIFEST.to_owned()),
            (".hidden", MANIFEST.to_owned()),
            ("renamed", MANIFEST.to_owned()),
            (
                "newer",
                MANIFEST
                    .replace("\"monitor\"", "\"newer\"")
                    .replace("<5.0", "<4.2"),
            ),
            (
                "rights",
                MANIFEST
                    .replace("\"monitor\"", "\"rights\"")
                    .replace("web.read", "root"),
            ),
        ] {
            let folder = work.path().join("plugins").join(folder);
            fs::create_dir_all(&folder).unwrap();
            fs::write(folder.join("plugin.toml"), text).unwrap();
        }
        fs::create_dir(work.path().join("plugins/none")).unwrap();
        let (valid, invalid) = found(work.path()).unwrap();
        let valid: Vec<_> = valid.iter().map(|manifest| manifest.id.as_str()).collect();
        assert_eq!(valid, ["monitor"]);
        assert_eq!(invalid, ["newer", "renamed", "rights"]);
    }

    #[test]
    fn a_plugin_is_on_only_with_the_approval_its_manifest_asks_for() {
        let work = tempfile::tempdir().unwrap();
        assert!(chosen(work.path()).unwrap().is_none());
        let path = work.path().join(PENDING);
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        fs::write(&path, pending(&["chosen".into()]).unwrap()).unwrap();
        let states = chosen(work.path()).unwrap().unwrap();
        assert!(states["chosen"].holds(&BTreeSet::from(["web.read"])));
        fs::write(&path, "{}").unwrap();
        assert!(chosen(work.path()).is_err());

        let row = |id: &str, status: &str, enabled: bool| {
            json!({"plugin_id":id,"status":status,"enabled":enabled,
                "approved_permissions":["web.search","web.read"]})
        };
        let rows = json!([
            row("on", "running", true),
            row("off", "disabled", false),
            row("new", "discovered", true)
        ]);
        let states = known(&|method, path, _| {
            assert_eq!((method, path), ("GET", "plugins"));
            Ok((200, json!({"data":rows})))
        })
        .unwrap();
        let asked = BTreeSet::from(["web.read", "web.search"]);
        assert!(states["on"].holds(&asked));
        assert!(states["on"].enabled && !states["on"].holds(&BTreeSet::from(["web.read"])));
        assert!(!states["off"].holds(&asked) && !states["new"].holds(&asked));
    }

    #[test]
    fn a_choice_is_applied_whole_or_stays() {
        let work = tempfile::tempdir().unwrap();
        let calls = RefCell::new(Vec::new());
        let row = |id: &str, status: &str, enabled: bool| {
            json!({"plugin_id":id,"status":status,"enabled":enabled,"revision":7,
                "requested_permissions":["web.read"],"approved_permissions":["web.read"]})
        };
        let rows = json!([
            row("chosen", "discovered", false),
            row("off", "running", true)
        ]);
        let admin = |method: &str, path: &str, body: Option<&Value>| -> io::Result<(u16, Value)> {
            if method == "POST" {
                calls.borrow_mut().push(path.to_owned());
                let body = body.unwrap();
                let first = path.ends_with("discover");
                assert_eq!(body["expected_revision"], if first { 0 } else { 7 });
                assert_eq!(body.get("permissions").is_some(), path.ends_with("approve"));
                return Ok((200, json!({"data":{"resource_id":"x"}})));
            }
            let data = match path {
                "plugins" => rows.clone(),
                "plugins/chosen" => rows[0].clone(),
                _ => rows[1].clone(),
            };
            Ok((200, json!({"data":data})))
        };
        assert_eq!(apply(work.path(), &admin).unwrap(), None);
        let path = work.path().join(PENDING);
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        fs::write(&path, pending(&["gone".into()]).unwrap()).unwrap();
        assert!(apply(work.path(), &admin).is_err() && path.exists());
        calls.borrow_mut().clear();
        fs::write(&path, pending(&["chosen".into()]).unwrap()).unwrap();
        assert_eq!(apply(work.path(), &admin).unwrap(), Some(2));
        assert!(!path.exists());
        assert_eq!(
            *calls.borrow(),
            [
                "plugins/yuki/actions/discover",
                "plugins/chosen/actions/approve",
                "plugins/chosen/actions/enable",
                "plugins/off/actions/disable"
            ]
        );
    }
}
