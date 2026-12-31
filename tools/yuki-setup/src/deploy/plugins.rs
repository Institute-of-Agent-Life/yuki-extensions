//! The plugins a deployment adds: what the guided setup lists, and `apply-pending`, which has the Host
//! approve and enable the chosen ones, through yuki-core while it is stopped.
use super::{RELEASE, pairing};
use crate::Error;
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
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
    #[serde(default)]
    network: toml::Table,
    #[serde(default, rename = "limits")]
    _limits: toml::Table,
}

/// The numbers of a release version, as many as it is written with.
fn numbers(text: &str) -> Option<Vec<u32>> {
    let digits = |part: &str| part.bytes().all(|byte| byte.is_ascii_digit());
    text.trim()
        .split('.')
        .map(|part| part.parse().ok().filter(|_| digits(part)))
        .collect()
}

/// Whether a version begins with these numbers. What it does not name is zero.
fn within(version: &[u32], prefix: &[u32]) -> bool {
    let mut numbered = prefix.iter().enumerate();
    numbered.all(|(at, number)| version.get(at).copied().unwrap_or(0) == *number)
}

/// Whether this release satisfies a specifier such as `>=4.0.0,<5.0`, `~=4.2` or `==4.2.*`; an empty one asks
/// for nothing.
fn satisfied(specifier: &str) -> bool {
    let Some(ours) = numbers(RELEASE) else {
        return false;
    };
    let mut parts = specifier
        .split(',')
        .map(str::trim)
        .filter(|part| !part.is_empty());
    parts.all(|part| {
        let split = part.find(|c: char| c.is_ascii_digit()).unwrap_or(0);
        let (operator, version) = part.split_at(split);
        let operator = operator.trim();
        let family = version.trim().strip_suffix(".*");
        let Some(wanted) = numbers(family.unwrap_or(version)) else {
            return false;
        };
        if family.is_some() {
            return match operator {
                "==" => within(&ours, &wanted),
                "!=" => !within(&ours, &wanted),
                _ => false,
            };
        }
        let length = ours.len().max(wanted.len());
        let padded = |numbers: &[u32]| {
            let mut numbers = numbers.to_vec();
            numbers.resize(length, 0);
            numbers
        };
        let (mine, theirs) = (padded(&ours), padded(&wanted));
        match operator {
            ">=" => mine >= theirs,
            "<=" => mine <= theirs,
            ">" => mine > theirs,
            "<" => mine < theirs,
            "==" => mine == theirs,
            "===" => version.trim() == RELEASE,
            "!=" => mine != theirs,
            "~=" => {
                wanted.len() > 1 && mine >= theirs && within(&ours, &wanted[..wanted.len() - 1])
            }
            _ => false,
        }
    })
}

/// Whether an entry point is `module.path:Symbol`.
fn entry(text: &str) -> bool {
    let name = |text: &str| {
        text.starts_with(|c: char| c.is_ascii_alphabetic() || c == '_')
            && text
                .bytes()
                .all(|byte| byte.is_ascii_alphanumeric() || byte == b'_')
    };
    text.trim()
        .split_once(':')
        .is_some_and(|(module, symbol)| module.split('.').all(name) && name(symbol))
}

/// Whether an id is one of Yuki's own.
fn reserved(id: &str) -> bool {
    ["yuki", "core", "system"].iter().any(|own| {
        id.strip_prefix(own)
            .is_some_and(|rest| rest.is_empty() || rest.starts_with(['.', '-']))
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
            && edge(id.chars().next_back())
            && !reserved(id);
        // These end up on the operator's terminal.
        let shown = |text: &str, longest: usize| {
            (1..=longest).contains(&text.chars().count()) && !text.contains(char::is_control)
        };
        let valid = named
            && shown(&manifest.name, 128)
            && shown(&manifest.version, 64)
            && (1..=1000).contains(&manifest.description.chars().count())
            && entry(&manifest.entrypoint)
            && manifest.plugin_api.trim() == API
            && satisfied(&manifest.yuki_requires)
            && manifest
                .permissions
                .iter()
                .all(|name| PERMISSIONS.contains(&name.as_str()));
        // Hosts are named only beside a permission to reach them.
        let hosts = manifest.network.get("allowed_hosts");
        let hosts = hosts.and_then(toml::Value::as_array);
        let reaches = manifest
            .permissions
            .iter()
            .any(|name| name.starts_with("network.http."));
        let valid = valid && (reaches || hosts.is_none_or(Vec::is_empty));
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

/// A plugin the Host lists: it reads the declarations of its settings and no folder. The ones that come with the
/// image are not governed here.
pub(super) struct Offer {
    pub(super) id: String,
    pub(super) permissions: BTreeSet<String>,
    /// Changes with anything in the declaration.
    manifest: String,
    declaration: Value,
}

pub(super) fn offered(root: &Path) -> Result<Vec<Offer>, Error> {
    let unreadable = "data/yuki.toml 的插件声明无法读取";
    let text = match fs::read_to_string(root.join("data/yuki.toml")) {
        Ok(text) => text,
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(Vec::new()),
        Err(_) => return Err(unreadable.into()),
    };
    let settings: toml::Table = toml::from_str(&text).map_err(|_| unreadable)?;
    let mut offers = Vec::new();
    let declared = settings.get("plugins").and_then(toml::Value::as_array);
    for plugin in declared.into_iter().flatten() {
        let text = |name: &str| plugin.get(name).and_then(toml::Value::as_str);
        let id = text("id").filter(|id| !id.is_empty() && !id.contains(char::is_control));
        let id = id.ok_or(unreadable)?;
        if text("namespace").is_some_and(|name| name.starts_with("official.")) {
            continue;
        }
        let grants = plugin.get("grants").and_then(toml::Value::as_array);
        let permissions = grants
            .into_iter()
            .flatten()
            .map(|grant| {
                grant
                    .as_str()
                    .filter(|name| !name.contains(char::is_control))
                    .map(str::to_owned)
            })
            .collect::<Option<_>>()
            .ok_or(unreadable)?;
        offers.push(Offer {
            id: id.to_owned(),
            permissions,
            manifest: super::desktop::hex(&Sha256::digest(serde_json::to_vec(plugin)?)),
            declaration: serde_json::to_value(plugin)?,
        });
    }
    Ok(offers)
}

/// What was decided about one plugin, and what it was decided on.
#[derive(Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Reviewed {
    enabled: bool,
    permissions: BTreeSet<String>,
    manifest: String,
}

/// The plugins one setup asked about. No other is touched when they are applied.
#[derive(Clone, Default)]
pub(super) struct Choice {
    reviewed: BTreeMap<String, Reviewed>,
    /// The saved choice this one was made from.
    pub(super) before: Option<Vec<u8>>,
}

impl Choice {
    pub(super) fn decide(&mut self, offer: Offer, enabled: bool) {
        let reviewed = Reviewed {
            enabled,
            permissions: offer.permissions,
            manifest: offer.manifest,
        };
        self.reviewed.insert(offer.id, reviewed);
    }

    pub(super) fn from(before: Option<Vec<u8>>) -> Self {
        Self {
            reviewed: BTreeMap::new(),
            before,
        }
    }

    pub(super) fn selected(&self) -> Vec<&str> {
        let reviewed = self.reviewed.iter();
        let on = reviewed.filter(|(_, reviewed)| reviewed.enabled);
        on.map(|(id, _)| id.as_str()).collect()
    }

    /// The choice as `apply-pending` reads it.
    pub(super) fn pending(&self) -> Result<String, Error> {
        let choice = json!({"schema_version":1,"selected_plugins":self.selected(),
            "reviewed":self.reviewed});
        Ok(serde_json::to_string_pretty(&choice)? + "\n")
    }
}

fn names(value: &Value) -> Option<BTreeSet<&str>> {
    value.as_array()?.iter().map(Value::as_str).collect()
}

/// What is known of one plugin before the guided setup asks about it.
pub(super) struct State {
    pub(super) enabled: bool,
    /// None for one that an earlier setup chose without writing down what it had shown.
    approved: Option<BTreeSet<String>>,
}

impl State {
    /// Whether it is on with an approval of exactly what it asks for now.
    pub(super) fn holds(&self, requested: &BTreeSet<String>) -> bool {
        self.enabled
            && self
                .approved
                .as_ref()
                .is_none_or(|approved| approved == requested)
    }
}

pub(super) type States = BTreeMap<String, State>;

type Saved = (BTreeSet<String>, Option<BTreeMap<String, Reviewed>>);

/// The chosen plugins of a saved choice, and what was reviewed, if that was written down.
fn parsed(raw: &[u8]) -> Option<Saved> {
    let choice: Value = serde_json::from_slice(raw).ok()?;
    if choice["schema_version"] != 1 {
        return None;
    }
    let selected = names(&choice["selected_plugins"])?;
    let selected = selected.into_iter().map(str::to_owned).collect();
    let reviewed = match &choice["reviewed"] {
        Value::Null => None,
        reviewed => Some(serde_json::from_value(reviewed.clone()).ok()?),
    };
    Some((selected, reviewed))
}

/// What the saved choice says that is not applied yet.
pub(super) fn chosen(raw: Option<&[u8]>) -> Result<States, Error> {
    let Some(raw) = raw else {
        return Ok(States::new());
    };
    let (selected, reviewed) = parsed(raw).ok_or("待应用插件配置损坏；未执行任何插件状态变更")?;
    let Some(reviewed) = reviewed else {
        let state = |id| {
            let state = State {
                enabled: true,
                approved: None,
            };
            (id, state)
        };
        return Ok(selected.into_iter().map(state).collect());
    };
    let state = |(id, reviewed): (String, Reviewed)| {
        let state = State {
            enabled: reviewed.enabled,
            approved: Some(reviewed.permissions),
        };
        (id, state)
    };
    Ok(reviewed.into_iter().map(state).collect())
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

/// One request of the running Host, on the state it has now.
fn act(admin: pairing::Admin, id: &str, action: &str, mut body: Value) -> Result<(), Error> {
    body["expected_revision"] = if action == "discover" {
        json!(0)
    } else {
        pairing::read(admin, &format!("plugins/{id}"))?["revision"].clone()
    };
    let request = super::desktop::uuid4()?;
    let path = format!("plugins/{id}/actions/{action}");
    let done = pairing::change(admin, &path, &request, body)?;
    if done["success"] == false || !done["error_category"].is_null() {
        return Err(format!("插件 {id} 的 {action} 没有完成；重跑 apply-pending").into());
    }
    Ok(())
}

/// Bring one plugin to what was decided. Every step follows from the state the Host has, so a run that stopped
/// anywhere is finished by the next. Whether anything had to be done.
fn bring(admin: pairing::Admin, id: &str, wanted: &Reviewed) -> Result<bool, Error> {
    let read = || pairing::read(admin, &format!("plugins/{id}"));
    let mut state = read()?;
    let mut changed = false;
    if wanted.enabled {
        let status = state["status"].as_str().unwrap_or_default();
        let shown: BTreeSet<&str> = wanted.permissions.iter().map(String::as_str).collect();
        if ["discovered", "pending_approval"].contains(&status)
            || state["manifest_hash_matches"] == false
            || names(&state["approved_permissions"]).as_ref() != Some(&shown)
        {
            act(admin, id, "approve", json!({"permissions":shown}))?;
            changed = true;
            // Another approval switches a running plugin off.
            state = read()?;
        }
    }
    if wanted.enabled != (state["enabled"] == true) {
        let action = if wanted.enabled { "enable" } else { "disable" };
        act(admin, id, action, json!({}))?;
        changed = true;
        state = read()?;
    }
    if wanted.enabled != (state["enabled"] == true) {
        return Err(format!("插件 {id} 的状态没有改成所选的；重跑 apply-pending").into());
    }
    Ok(changed)
}

const GONE: &str = "选择的插件已不存在或 Manifest 无效";

fn differs(id: &str) -> Error {
    format!(
        "插件 {id} 的声明或权限在批准后变化了，没有应用任何选择；重跑 yuki setup，在 Plugin 页重新批准"
    )
    .into()
}

/// The saved choice as it is written, and what was reviewed in it.
type Written = (Vec<u8>, BTreeMap<String, Reviewed>);

fn saved(root: &Path) -> Result<Option<Written>, Error> {
    let invalid = "待应用插件配置无效";
    let raw = match fs::read(root.join(PENDING)) {
        Ok(raw) => raw,
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(None),
        Err(_) => return Err(invalid.into()),
    };
    let (_, reviewed) = parsed(&raw).ok_or(invalid)?;
    let reviewed = reviewed
        .ok_or("待应用插件配置没有写明批准了哪些权限；重跑 yuki setup，在 Plugin 页重新批准")?;
    Ok(Some((raw, reviewed)))
}

/// The saved choice is done with, unless another was made meanwhile.
fn applied(root: &Path, raw: &[u8]) -> Result<(), Error> {
    let path = root.join(PENDING);
    if fs::read(&path).is_ok_and(|now| now == raw) {
        fs::remove_file(&path)?;
    }
    Ok(())
}

fn restart(root: &Path) -> Result<(), Error> {
    let mark = b"plugin-selection-changed\n";
    super::replace(&root.join(RESTART), mark, 0o644, None, &|| true)?;
    Ok(())
}

/// Carry the saved choice out in the data of a stopped Host. `decide` hands it to yuki-core, which checks it against
/// the declarations and applies all of it or nothing. How many plugins were changed, or `None` when there was no
/// choice, or when the Host runs and has to be asked itself.
pub(super) fn apply_stopped(
    root: &Path,
    decide: &dyn Fn(&Value) -> Result<Option<Value>, Error>,
) -> Result<Option<usize>, Error> {
    let Some((raw, reviewed)) = saved(root)? else {
        return Ok(None);
    };
    let offers = offered(root)?;
    let decision = |(id, reviewed): (&String, &Reviewed)| {
        // One that is not as it was shown goes without its declaration, which yuki-core refuses for a chosen one.
        let same = |offer: &&Offer| offer.id == *id && offer.manifest == reviewed.manifest;
        let declaration = offers.iter().find(same).map(|offer| &offer.declaration);
        let decision = json!({"enabled":reviewed.enabled,"permissions":reviewed.permissions,
            "declaration":declaration});
        (id.clone(), decision)
    };
    let decisions: serde_json::Map<_, _> = reviewed.iter().map(decision).collect();
    let body = json!({"request_id":super::desktop::uuid4()?,"plugins":decisions});
    let Some(done) = decide(&body)? else {
        return Ok(None);
    };
    if let Some(id) = done["refused"]["plugin"].as_str() {
        return Err(if done["refused"]["reason"] == "missing" {
            GONE.into()
        } else {
            differs(id)
        });
    }
    let changed = done["changed"]
        .as_u64()
        .ok_or("yuki-core 没有给出可读的结果")? as usize;
    if changed > 0 {
        restart(root)?;
    }
    applied(root, &raw)?;
    Ok(Some(changed))
}

/// Carry the saved choice out through the running Host. How many plugins were changed, or `None` when there was
/// no choice. Only what was reviewed is touched, and as it was shown. The saved choice goes only when all of it is
/// done, so a run that stopped can be repeated.
pub(super) fn apply(root: &Path, admin: pairing::Admin) -> Result<Option<usize>, Error> {
    let Some((raw, reviewed)) = saved(root)? else {
        return Ok(None);
    };
    act(admin, "yuki", "discover", json!({}))?;
    let listed = pairing::read(admin, "plugins")?;
    let rows = listed.as_array().ok_or("Bot 管理接口没有给出插件列表")?;
    let offers = offered(root)?;
    let mut wanted = Vec::new();
    for (id, reviewed) in &reviewed {
        let row = rows.iter().find(|row| row["plugin_id"] == id.as_str());
        let Some(row) = row else {
            if reviewed.enabled {
                return Err(GONE.into());
            }
            continue;
        };
        let same = || {
            let offer = offers.iter().find(|offer| offer.id == *id);
            let shown: BTreeSet<&str> = reviewed.permissions.iter().map(String::as_str).collect();
            offer.is_some_and(|offer| offer.manifest == reviewed.manifest)
                && names(&row["requested_permissions"]) == Some(shown)
        };
        if reviewed.enabled && !same() {
            return Err(differs(id));
        }
        wanted.push((id, reviewed));
    }
    // Before the first change, so that a run that stops has not lost it.
    if !wanted.is_empty() {
        restart(root)?;
    }
    let mut changed = 0;
    for (id, reviewed) in wanted {
        changed += usize::from(bring(admin, id, reviewed)?);
    }
    applied(root, &raw)?;
    Ok(Some(changed))
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::cell::{Cell, RefCell};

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
    fn the_rules_of_a_manifest_are_the_originals() {
        for (specifier, wanted) in [
            ("", true),
            ("~=4.2", true),
            ("~=4.1.0", false),
            ("~=4", false),
            ("==4.2.*", true),
            ("!=4.2.*", false),
            ("==4.3.*", false),
            (">=4.2,!=4.2.0", true),
            ("==4.2.1.0", true),
            (">=+4", false),
        ] {
            assert_eq!(satisfied(specifier), wanted, "{specifier}");
        }
        for (text, wanted) in [
            ("a.b_1:C", true),
            (":", false),
            ("a:", false),
            ("a-b:C", false),
        ] {
            assert_eq!(entry(text), wanted, "{text}");
        }
        for (id, wanted) in [("core.foo", true), ("yuki", true), ("corefoo", false)] {
            assert_eq!(reserved(id), wanted, "{id}");
        }
    }

    const DECLARED: &str = "[[plugins]]\nid = \"chosen\"\nnamespace = \"mine.chosen\"\nprogram = \"p\"\ngrants = [\"web.read\"]\n[[plugins]]\nid = \"off\"\nnamespace = \"mine.off\"\nprogram = \"p\"\n[[plugins]]\nid = \"env\"\nnamespace = \"official.env\"\nprogram = \"p\"\n";

    fn declare(root: &Path, text: &str) {
        fs::create_dir_all(root.join("data/setup")).unwrap();
        fs::write(root.join("data/yuki.toml"), text).unwrap();
    }

    #[test]
    fn a_plugin_is_on_only_with_the_approval_its_manifest_asks_for() {
        let work = tempfile::tempdir().unwrap();
        assert!(offered(work.path()).unwrap().is_empty() && chosen(None).unwrap().is_empty());
        declare(work.path(), DECLARED);
        let asked = |names: &[&str]| -> BTreeSet<String> {
            names.iter().map(|name| (*name).to_owned()).collect()
        };
        let mut choice = Choice::default();
        for offer in offered(work.path()).unwrap() {
            let enabled = offer.id == "chosen";
            choice.decide(offer, enabled);
        }
        assert_eq!(choice.reviewed.len(), 2);
        assert_eq!(choice.selected(), ["chosen"]);
        let states = chosen(Some(choice.pending().unwrap().as_bytes())).unwrap();
        assert!(states["chosen"].holds(&asked(&["web.read"])));
        assert!(!states["chosen"].holds(&asked(&["web.read", "web.search"])));
        assert!(!states["off"].holds(&asked(&[])));
        let earlier = br#"{"schema_version":1,"selected_plugins":["chosen"]}"#;
        let states = chosen(Some(earlier)).unwrap();
        assert!(states["chosen"].holds(&asked(&["web.read"])));
        assert!(chosen(Some(b"{}")).is_err());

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
        let both = asked(&["web.read", "web.search"]);
        assert!(states["on"].holds(&both));
        assert!(states["on"].enabled && !states["on"].holds(&asked(&["web.read"])));
        assert!(!states["off"].holds(&both) && !states["new"].holds(&both));
    }

    /// A Host with three plugins, that acts as the core does: another approval switches a plugin off.
    struct Host {
        rows: RefCell<Vec<Value>>,
        calls: RefCell<Vec<String>>,
        /// The first request of this action is refused.
        refuse: Cell<&'static str>,
    }

    impl Host {
        fn new() -> Self {
            let row = |id: &str, enabled: bool, requested: Value, approved: Value| {
                json!({"plugin_id":id,"status":if enabled {"running"} else {"disabled"},
                    "enabled":enabled,"revision":7,"requested_permissions":requested,
                    "approved_permissions":approved})
            };
            Self {
                rows: RefCell::new(vec![
                    row("chosen", true, json!(["web.read"]), json!([])),
                    row("off", true, json!([]), json!([])),
                    row("unseen", true, json!([]), json!([])),
                ]),
                calls: RefCell::default(),
                refuse: Cell::new(""),
            }
        }

        fn answer(&self, method: &str, path: &str, body: Option<&Value>) -> (u16, Value) {
            let mut rows = self.rows.borrow_mut();
            let mut parts = path.split('/').skip(1);
            let (id, action) = (parts.next(), parts.nth(1).unwrap_or_default());
            let row = rows.iter_mut().find(|row| row["plugin_id"].as_str() == id);
            if method == "POST" {
                self.calls.borrow_mut().push(path.to_owned());
                if self.refuse.get() == action {
                    self.refuse.set("");
                    return (200, json!({"data":{"success":false}}));
                }
                let body = body.unwrap();
                if let Some(row) = row {
                    assert_eq!(body["expected_revision"], row["revision"]);
                    row["revision"] = json!(row["revision"].as_i64().unwrap() + 1);
                    row["enabled"] = json!(action == "enable");
                    if action == "approve" {
                        row["approved_permissions"] = body["permissions"].clone();
                    }
                }
                return (200, json!({"data":{"resource_id":"x"}}));
            }
            let data = match row {
                Some(row) => row.clone(),
                None => json!(*rows),
            };
            (200, json!({"data":data}))
        }
    }

    #[test]
    fn a_stopped_host_takes_the_choice_from_yuki_core() {
        let work = tempfile::tempdir().unwrap();
        let root = work.path();
        let nobody = |_: &Value| -> Result<Option<Value>, Error> { panic!("nothing to ask") };
        assert_eq!(apply_stopped(root, &nobody).unwrap(), None);
        declare(root, DECLARED);
        let path = root.join(PENDING);
        let mut choice = Choice::default();
        for offer in offered(root).unwrap() {
            let enabled = offer.id == "chosen";
            choice.decide(offer, enabled);
        }
        fs::write(&path, choice.pending().unwrap()).unwrap();
        // A running Host is asked itself.
        assert_eq!(apply_stopped(root, &|_| Ok(None)).unwrap(), None);
        for (reason, said) in [("missing", "已不存在"), ("changed", "chosen")] {
            let refused = json!({"refused":{"plugin":"chosen","reason":reason}});
            let error = apply_stopped(root, &|_| Ok(Some(refused.clone()))).unwrap_err();
            assert!(error.to_string().contains(said) && path.exists());
        }
        assert!(!root.join(RESTART).exists());
        let asked = RefCell::new(Vec::new());
        let decide = |body: &Value| {
            asked.borrow_mut().push(body["plugins"].clone());
            Ok(Some(json!({"changed":asked.borrow().len() - 1})))
        };
        // What was declared since is not what was shown.
        let later = DECLARED.replacen("program = \"p\"", "program = \"other\"", 1);
        declare(root, &later);
        assert_eq!(apply_stopped(root, &decide).unwrap(), Some(0));
        assert!(!path.exists() && !root.join(RESTART).exists());
        declare(root, DECLARED);
        fs::write(&path, choice.pending().unwrap()).unwrap();
        assert_eq!(apply_stopped(root, &decide).unwrap(), Some(1));
        assert!(!path.exists() && root.join(RESTART).exists());
        let asked = asked.take();
        assert!(asked[0]["chosen"]["declaration"].is_null());
        assert_eq!(
            asked[1],
            json!({
                "chosen":{"enabled":true,"permissions":["web.read"],"declaration":{"id":"chosen",
                    "namespace":"mine.chosen","program":"p","grants":["web.read"]}},
                "off":{"enabled":false,"permissions":[],"declaration":{"id":"off",
                    "namespace":"mine.off","program":"p"}}
            })
        );
    }

    #[test]
    fn a_choice_is_applied_whole_or_stays() {
        let work = tempfile::tempdir().unwrap();
        let root = work.path();
        let host = Host::new();
        let admin = |method: &str, path: &str, body: Option<&Value>| -> io::Result<(u16, Value)> {
            Ok(host.answer(method, path, body))
        };
        assert_eq!(apply(root, &admin).unwrap(), None);
        declare(root, DECLARED);
        let path = root.join(PENDING);
        let mut choice = Choice::default();
        for offer in offered(root).unwrap() {
            let enabled = offer.id == "chosen";
            choice.decide(offer, enabled);
        }
        let saved = choice.pending().unwrap();
        // Neither a plugin that is gone, nor one that says something else than was shown, nor a choice that does
        // not say what was shown.
        for wrong in [
            saved.replace("\"chosen\"", "\"gone\""),
            saved.replace("web.read", "web.search"),
            "{\"schema_version\":1,\"selected_plugins\":[\"chosen\"]}".into(),
        ] {
            fs::write(&path, wrong).unwrap();
            assert!(apply(root, &admin).is_err() && path.exists());
        }
        fs::write(&path, &saved).unwrap();
        declare(
            root,
            &DECLARED.replacen("program = \"p\"", "program = \"other\"", 1),
        );
        assert!(apply(root, &admin).is_err() && path.exists());
        declare(root, DECLARED);
        assert!(!root.join(RESTART).exists());
        let calls = |host: &Host| {
            let mut calls = host.calls.take();
            calls.retain(|call| !call.ends_with("discover"));
            calls
        };
        assert!(calls(&host).is_empty());

        // It was approved and is off now when the run stops; the next one switches it on.
        host.refuse.set("enable");
        assert!(apply(root, &admin).is_err() && path.exists() && root.join(RESTART).exists());
        assert_eq!(apply(root, &admin).unwrap(), Some(2));
        assert!(!path.exists());
        assert_eq!(
            calls(&host),
            [
                "plugins/chosen/actions/approve",
                "plugins/chosen/actions/enable",
                "plugins/chosen/actions/enable",
                "plugins/off/actions/disable"
            ]
        );
        let on = |id: usize| host.rows.borrow()[id]["enabled"] == true;
        assert!(on(0) && !on(1) && on(2));
    }
}
