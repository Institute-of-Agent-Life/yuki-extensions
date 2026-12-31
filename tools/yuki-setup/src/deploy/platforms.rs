//! `platforms-migrate`: the offline step before a new Bot starts. Telegram and Feishu/Lark
//! credentials move once out of .env, or out of the environment Compose filled from it, into the
//! pair the Host reads: `data/platforms.toml` and `data/platforms.secrets.json`. A pair that
//! upstream 4.2 already saved in `webui-config/` is copied there instead.
use super::{
    add, change,
    environment::{Document, Values},
    owner, replace,
};
use crate::Error;
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::{collections::BTreeMap, fs, io, path::Path};

const DOCUMENT: &str = "platforms.toml";
const SECRETS: &str = "platforms.secrets.json";
const LIMIT: u64 = 256 * 1024;

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct Keys {
    version: u8,
    keys: BTreeMap<String, String>,
}

struct Bundle {
    document: Option<Vec<u8>>,
    secrets: Option<Vec<u8>>,
}

/// The Host reads neither file of the pair when it has another name.
fn single(meta: &fs::Metadata) -> bool {
    #[cfg(unix)]
    {
        std::os::unix::fs::MetadataExt::nlink(meta) == 1
    }
    #[cfg(not(unix))]
    {
        let _ = meta;
        true
    }
}

fn read(path: &Path) -> Result<Option<Vec<u8>>, Error> {
    match fs::symlink_metadata(path) {
        Ok(meta) if meta.is_file() && meta.len() <= LIMIT && single(&meta) => {
            Ok(Some(fs::read(path)?))
        }
        Ok(_) => Err("平台文档不是普通文件、还有别的硬链接或过大".into()),
        Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(None),
        Err(error) => Err(error.into()),
    }
}

/// The Host opens the credentials only as one private file, and would not start otherwise.
fn check_private(root: &Path, folder: &str) -> Result<(), Error> {
    let meta = match fs::symlink_metadata(root.join(folder).join(SECRETS)) {
        Ok(meta) => meta,
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(()),
        Err(error) => return Err(error.into()),
    };
    #[cfg(unix)]
    let private = {
        use std::os::unix::fs::MetadataExt;
        meta.mode() & 0o077 == 0
    };
    #[cfg(not(unix))]
    let private = true;
    if meta.is_file() && single(&meta) && private {
        Ok(())
    } else {
        Err(format!("{folder}/{SECRETS} 必须是只有所有者能读写（0600）且没有其他链接的普通文件；未做任何修改").into())
    }
}

fn valid_key(name: &str, value: &str) -> bool {
    (1..=128).contains(&name.len())
        && name.starts_with(|c: char| c.is_ascii_uppercase())
        && name
            .bytes()
            .all(|b| b.is_ascii_uppercase() || b.is_ascii_digit() || b == b'_')
        && !value.trim().is_empty()
        && value.chars().count() <= 8192
        && !value.contains(['\n', '\r'])
}

/// One saved section must have exactly the fields the Host's own reader requires.
fn valid_section(name: &str, section: &toml::Table) -> bool {
    let texts: &[&str] = match name {
        "telegram" => &[],
        "feishu" | "lark" | "qq_official" => &["app_id"],
        _ => return false,
    };
    let flags: &[&str] = if name == "qq_official" {
        &["enabled", "sandbox"]
    } else {
        &["enabled"]
    };
    section.len() == texts.len() + flags.len()
        && texts
            .iter()
            .all(|key| section.get(*key).is_some_and(toml::Value::is_str))
        && flags
            .iter()
            .all(|key| section.get(*key).is_some_and(toml::Value::is_bool))
}

impl Bundle {
    fn saved(directory: &Path) -> Result<Self, Error> {
        let bundle = Self {
            document: read(&directory.join(DOCUMENT))?,
            secrets: read(&directory.join(SECRETS))?,
        };
        // Parser errors may quote a value, so only the category is reported.
        let refused = "webui-config 的平台文档无法读取；未迁移任何凭据";
        if let Some(raw) = &bundle.document {
            let text = std::str::from_utf8(raw).map_err(|_| refused)?;
            let sections: BTreeMap<String, toml::Table> =
                toml::from_str(text).map_err(|_| refused)?;
            if !sections
                .iter()
                .all(|(name, section)| valid_section(name, section))
            {
                return Err(refused.into());
            }
        }
        if let Some(raw) = &bundle.secrets {
            let saved: Keys = serde_json::from_slice(raw).map_err(|_| refused)?;
            if saved.version != 1 || !saved.keys.iter().all(|(k, v)| valid_key(k, v)) {
                return Err(refused.into());
            }
        }
        Ok(bundle)
    }

    /// The retired credentials, and the platforms they belong to.
    fn retired(setting: &dyn Fn(&str) -> String) -> Result<(Self, Vec<&'static str>), Error> {
        let mut sections: BTreeMap<&str, toml::Table> = BTreeMap::new();
        let mut keys = BTreeMap::new();
        let mut enable = |name: &'static str, key: &str, secret: String, app_id: Option<String>| {
            let mut section = toml::Table::new();
            section.insert("enabled".into(), toml::Value::Boolean(true));
            if let Some(app_id) = app_id {
                section.insert("app_id".into(), toml::Value::String(app_id));
            }
            sections.insert(name, section);
            keys.insert(key.to_owned(), secret);
        };
        let token = setting("TELEGRAM_BOT_TOKEN");
        if !token.is_empty() {
            enable("telegram", "TELEGRAM_BOT_TOKEN", token, None);
        }
        let (id, secret) = (setting("FEISHU_APP_ID"), setting("FEISHU_APP_SECRET"));
        if id.is_empty() != secret.is_empty() {
            return Err("FEISHU_APP_ID 与 FEISHU_APP_SECRET 必须同时存在才能迁移".into());
        }
        if !id.is_empty() {
            if setting("FEISHU_DOMAIN") == "https://open.larksuite.com" {
                enable("lark", "LARK_APP_SECRET", secret, Some(id));
            } else {
                enable("feishu", "FEISHU_APP_SECRET", secret, Some(id));
            }
        }
        if !keys.iter().all(|(name, value)| valid_key(name, value)) {
            return Err("平台凭据无效或平台文档无法读取".into());
        }
        let names: Vec<_> = sections.keys().copied().collect();
        if names.is_empty() {
            let bundle = Self {
                document: None,
                secrets: None,
            };
            return Ok((bundle, names));
        }
        let bundle = Self {
            document: Some(toml::to_string(&sections)?.into_bytes()),
            secrets: Some(serde_json::to_vec(&Keys { version: 1, keys })?),
        };
        Ok((bundle, names))
    }
}

fn move_document(root: &Path, process: &dyn Fn(&str) -> Option<String>) -> Result<Value, Error> {
    let present = |path: &Path| fs::symlink_metadata(path).is_ok();
    let kept = || Ok(json!({"migrated":[],"preserved":true}));
    let host = root.join("data");
    check_private(root, "data")?;
    if present(&host.join(DOCUMENT)) {
        return kept();
    }
    let saved = root.join("webui-config");
    let copied = present(&saved.join(DOCUMENT)) || present(&saved.join(SECRETS));
    let source = if copied {
        check_private(root, "webui-config")
            .and_then(|()| Bundle::saved(&saved))
            .map(|bundle| (bundle, Vec::new()))
    } else {
        let file = if root.join(".env").is_file() {
            Document::load(root)?.settings()
        } else {
            Values::default()
        };
        Bundle::retired(&|name| {
            let value = file.get(name).trim();
            if value.is_empty() {
                process(name).unwrap_or_default().trim().to_owned()
            } else {
                value.to_owned()
            }
        })
    };
    let held = present(&host.join(SECRETS));
    let (bundle, names) = match source {
        Err(_) if held => return kept(),
        source => source?,
    };
    // Secrets are written first. A run that stopped there is finished by the same bytes; any
    // other sidecar belongs to someone else and stays.
    if held
        && (bundle.document.is_none()
            || read(&host.join(SECRETS)).ok() != Some(bundle.secrets.clone()))
    {
        return kept();
    }
    let account = owner(if host.is_dir() { &host } else { root })?;
    let publish = |name: &str, content: &[u8]| -> Result<(), Error> {
        if add(&host.join(name), content, 0o600, account)? {
            Ok(())
        } else {
            Err(format!("data/{name} 刚被另一个程序写入，已保留；请重跑").into())
        }
    };
    if let Some(secrets) = bundle.secrets.as_deref().filter(|_| !held) {
        publish(SECRETS, secrets)?;
    }
    if let Some(document) = &bundle.document {
        publish(DOCUMENT, document)?;
    }
    let mut result = json!({"migrated":names,"preserved":copied});
    if copied {
        result["copied_from"] = json!("webui-config");
    }
    Ok(result)
}

/// Where the Host has its pair: beside the document PLATFORMS_FILE names, as the Compose file names one in
/// webui-config, once that document is there; before that in its data directory.
fn folder(root: &Path) -> Result<String, Error> {
    let mut named = super::setting(root, "PLATFORMS_FILE", "")?;
    if named.is_empty() && root.join("docker-compose.yml").is_file() {
        named = format!("webui-config/{DOCUMENT}");
    }
    let below = Path::new(named.strip_prefix("/app/").unwrap_or(&named));
    let place = below.parent().and_then(Path::to_str).unwrap_or_default();
    let used = !place.is_empty() && root.join(below).is_file();
    Ok(if used { place } else { "data" }.to_owned())
}

/// The platform pair as setup finds it, and as the answers make it.
pub(super) struct Pair {
    folder: String,
    found: Bundle,
    sections: BTreeMap<String, toml::Table>,
    keys: BTreeMap<String, String>,
    changed: bool,
}

/// What was answered about one platform.
#[derive(Clone)]
pub(super) struct Change {
    pub(super) enabled: bool,
    pub(super) settings: Vec<(&'static str, toml::Value)>,
    /// The name of its credential and a new value, if one was given.
    pub(super) secret: Option<(&'static str, String)>,
}

impl Pair {
    /// The Host's own pair, or else the one upstream 4.2 saved.
    pub(super) fn load(root: &Path) -> Result<Self, Error> {
        let folder = folder(root)?;
        let host = root.join(&folder);
        check_private(root, &folder)?;
        let refused = "平台文档无法读取";
        let saved = |directory: &Path| Bundle::saved(directory).map_err(|_| refused);
        let found = saved(&host)?;
        let source = if found.document.is_none() && found.secrets.is_none() {
            check_private(root, "webui-config")?;
            saved(&root.join("webui-config"))?
        } else {
            saved(&host)?
        };
        let sections: BTreeMap<String, toml::Table> = match &source.document {
            Some(raw) => {
                let text = std::str::from_utf8(raw).map_err(|_| refused)?;
                toml::from_str(text).map_err(|_| refused)?
            }
            None => BTreeMap::new(),
        };
        let keys = match &source.secrets {
            Some(raw) => {
                let saved: Keys = serde_json::from_slice(raw).map_err(|_| refused)?;
                saved.keys
            }
            None => BTreeMap::new(),
        };
        Ok(Self {
            changed: found.document.is_none() && source.document.is_some(),
            folder,
            found,
            sections,
            keys,
        })
    }

    pub(super) fn folder(&self) -> &str {
        &self.folder
    }

    pub(super) fn enabled(&self, platform: &str) -> bool {
        self.flag(platform, "enabled")
    }

    pub(super) fn flag(&self, platform: &str, name: &str) -> bool {
        let section = self.sections.get(platform);
        let value = section.and_then(|section| section.get(name));
        value.and_then(toml::Value::as_bool).unwrap_or(false)
    }

    pub(super) fn app_id(&self, platform: &str) -> &str {
        let section = self.sections.get(platform);
        let value = section.and_then(|section| section.get("app_id"));
        value.and_then(toml::Value::as_str).unwrap_or_default()
    }

    pub(super) fn has_key(&self, name: &str) -> bool {
        self.keys.contains_key(name)
    }

    pub(super) fn change(&mut self, platform: &str, change: &Change) -> Result<(), Error> {
        let section = self.sections.entry(platform.to_owned()).or_default();
        section.insert("enabled".into(), toml::Value::Boolean(change.enabled));
        for (name, value) in &change.settings {
            section.insert((*name).to_owned(), value.clone());
        }
        let mut valid = valid_section(platform, section);
        if let Some((name, value)) = &change.secret {
            valid &= valid_key(name, value);
            self.keys.insert((*name).to_owned(), value.clone());
        }
        self.changed = true;
        if valid {
            Ok(())
        } else {
            Err("平台凭据无效或平台文档无法读取".into())
        }
    }

    pub(super) fn names(&self) -> Vec<&str> {
        let names = self.sections.keys().map(String::as_str);
        names.filter(|name| self.enabled(name)).collect()
    }

    /// Both files as they are to be written, if the answers change them. Secrets first, as `move_document`
    /// writes them: a platform is never on without its credential.
    pub(super) fn files(&self, root: &Path) -> Result<Vec<change::File>, Error> {
        if !self.changed {
            return Ok(Vec::new());
        }
        let secrets = serde_json::to_vec(&json!({"version":1,"keys":self.keys}))?;
        let document = toml::to_string(&self.sections)?.into_bytes();
        let files = [
            (SECRETS, secrets, &self.found.secrets),
            (DOCUMENT, document, &self.found.document),
        ];
        let files = files.into_iter().map(|(file, after, before)| {
            let name = format!("{}/{file}", self.folder);
            change::File {
                mode: change::mode(&root.join(&name), 0o600),
                name,
                before: before.clone(),
                after,
                backed: false,
            }
        });
        Ok(files.collect())
    }

    /// Write them for a first installation.
    pub(super) fn save(&self, root: &Path) -> Result<(), Error> {
        let host = root.join(&self.folder);
        let account = owner(if host.is_dir() { &host } else { root })?;
        for file in self.files(root)? {
            let path = root.join(&file.name);
            let unchanged = || read(&path).is_ok_and(|now| now == file.before);
            if !replace(&path, &file.after, file.mode, account, &unchanged)? {
                return Err(format!("{} 刚被另一个程序写入，已保留；请重跑", file.name).into());
            }
        }
        Ok(())
    }
}

fn uses_snowluma(values: &Values) -> bool {
    values
        .get("COMPOSE_PROFILES")
        .split(',')
        .any(|name| name.trim().eq_ignore_ascii_case("snowluma"))
}

/// `process` reads the environment this command was started with.
pub(super) fn migrate(
    root: &Path,
    process: &dyn Fn(&str) -> Option<String>,
) -> Result<Value, Error> {
    let mut result = move_document(root, process)?;
    let path = root.join(".env");
    if path.is_file() {
        let document = Document::load(root)?;
        let values = document.values();
        // Desktop's "QQ 登入" follows this setting; an upgrade must not make it disappear.
        if uses_snowluma(&values) && values.get("SNOWLUMA_VNC_HOST").trim().is_empty() {
            let changed = document.with("SNOWLUMA_VNC_HOST", "snowluma")?;
            let account = owner(&path)?;
            let unchanged = || document.current(&path);
            if !replace(&path, changed.as_bytes(), 0o600, account, &unchanged)? {
                return Err(".env 刚被另一个程序修改，已保留；请重跑".into());
            }
            result["snowluma_vnc_host"] = json!("snowluma");
        }
    }
    Ok(result)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn none(_: &str) -> Option<String> {
        None
    }

    fn deployment(env: &str) -> tempfile::TempDir {
        let work = tempfile::tempdir().unwrap();
        for name in ["data", "webui-config"] {
            fs::create_dir(work.path().join(name)).unwrap();
        }
        fs::write(work.path().join(".env"), env).unwrap();
        work
    }

    fn sections(root: &Path) -> Value {
        match fs::read_to_string(root.join("data/platforms.toml")) {
            Ok(text) => toml::from_str(&text).unwrap(),
            Err(_) => json!({}),
        }
    }

    // Upstream: test_platform_migration_maps_the_old_domain_and_refuses_unpaired_credentials.
    #[test]
    fn retired_credentials_move_once_and_an_unpaired_one_is_refused() {
        let lark = "FEISHU_APP_ID=cli_lark\nFEISHU_APP_SECRET=lark-secret\nFEISHU_DOMAIN=https://open.larksuite.com\n";
        let work = deployment(lark);
        let result = migrate(work.path(), &none).unwrap();
        assert_eq!(result, json!({"migrated":["lark"],"preserved":false}));
        assert_eq!(
            sections(work.path()),
            json!({"lark":{"enabled":true,"app_id":"cli_lark"}})
        );
        let secrets = fs::read(work.path().join("data/platforms.secrets.json")).unwrap();
        assert_eq!(
            serde_json::from_slice::<Value>(&secrets).unwrap(),
            json!({"version":1,"keys":{"LARK_APP_SECRET":"lark-secret"}})
        );
        assert_eq!(fs::read_to_string(work.path().join(".env")).unwrap(), lark);
        fs::write(work.path().join(".env"), "TELEGRAM_BOT_TOKEN=later\n").unwrap();
        let again = migrate(work.path(), &none).unwrap();
        assert_eq!(again, json!({"migrated":[],"preserved":true}));
        assert!(sections(work.path()).get("telegram").is_none());

        for (env, accepted) in [
            ("FEISHU_APP_ID=cli_half\n", false),
            ("TELEGRAM_BOT_TOKEN=\nFEISHU_APP_ID=\n", true),
        ] {
            let work = deployment(env);
            assert_eq!(migrate(work.path(), &none).is_ok(), accepted, "{env}");
            assert_eq!(fs::read_dir(work.path().join("data")).unwrap().count(), 0);
        }
    }

    #[test]
    fn answers_go_to_the_pair_the_host_has() {
        let work = deployment("");
        let root = work.path();
        assert_eq!(Pair::load(root).unwrap().folder(), "data");
        let saved = "[telegram]\nenabled = false\n";
        fs::write(root.join("webui-config/platforms.toml"), saved).unwrap();
        // Without Compose nothing names it: it is only copied from.
        let pair = Pair::load(root).unwrap();
        assert_eq!(
            (pair.folder(), pair.files(root).unwrap().len()),
            ("data", 2)
        );
        for (file, text) in [
            ("docker-compose.yml", "services: {}\n"),
            (".env", "PLATFORMS_FILE=/app/webui-config/platforms.toml\n"),
        ] {
            let before = fs::read(root.join(".env")).unwrap();
            fs::write(root.join(file), text).unwrap();
            fs::write(root.join("data/platforms.toml"), "").unwrap();
            let mut pair = Pair::load(root).unwrap();
            assert_eq!(pair.folder(), "webui-config");
            assert!(pair.files(root).unwrap().is_empty());
            let on = Change {
                enabled: true,
                settings: Vec::new(),
                secret: Some(("TELEGRAM_BOT_TOKEN", "token".into())),
            };
            pair.change("telegram", &on).unwrap();
            let files = pair.files(root).unwrap();
            let names: Vec<_> = files.iter().map(|file| file.name.as_str()).collect();
            assert_eq!(
                names,
                [
                    "webui-config/platforms.secrets.json",
                    "webui-config/platforms.toml"
                ]
            );
            assert_eq!(files[1].before.as_deref(), Some(saved.as_bytes()));
            fs::remove_file(root.join(file)).unwrap();
            fs::write(root.join(".env"), before).unwrap();
        }
    }

    #[test]
    fn a_value_compose_inlined_is_used_when_the_file_has_none() {
        let work = deployment("OTHER=1\n");
        let inlined = |name: &str| (name == "TELEGRAM_BOT_TOKEN").then(|| " 123:token ".to_owned());
        let result = migrate(work.path(), &inlined).unwrap();
        assert_eq!(result["migrated"], json!(["telegram"]));
        assert_eq!(sections(work.path()), json!({"telegram":{"enabled":true}}));
    }

    #[test]
    fn a_pair_upstream_saved_is_copied_and_an_unreadable_one_is_refused() {
        let work = deployment("TELEGRAM_BOT_TOKEN=retired\n");
        let saved = work.path().join("webui-config");
        fs::write(saved.join(DOCUMENT), "[telegram]\nenabled = false\n").unwrap();
        let secrets = r#"{"version": 1, "keys": {"TELEGRAM_BOT_TOKEN": "saved"}}"#;
        fs::write(saved.join(SECRETS), secrets).unwrap();
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let set = |mode| {
                let mode = fs::Permissions::from_mode(mode);
                fs::set_permissions(saved.join(SECRETS), mode).unwrap();
            };
            // As the original, which reads no credentials that others can read or that have another name.
            let refused = || {
                for error in [
                    migrate(work.path(), &none).map(|_| ()),
                    Pair::load(work.path()).map(|_| ()),
                ] {
                    let error = error.unwrap_err().to_string();
                    assert!(error.contains("webui-config/platforms.secrets.json"));
                }
                assert_eq!(fs::read_dir(work.path().join("data")).unwrap().count(), 0);
            };
            set(0o644);
            refused();
            set(0o600);
            let other = work.path().join("other");
            fs::hard_link(saved.join(SECRETS), &other).unwrap();
            refused();
            fs::remove_file(other).unwrap();
        }
        let result = migrate(work.path(), &none).unwrap();
        assert_eq!(result["copied_from"], "webui-config");
        let host = work.path().join("data");
        for name in [DOCUMENT, SECRETS] {
            assert_eq!(
                fs::read(host.join(name)).unwrap(),
                fs::read(saved.join(name)).unwrap()
            );
            fs::remove_file(host.join(name)).unwrap();
        }
        fs::write(saved.join(DOCUMENT), "[matrix]\nenabled = true\n").unwrap();
        assert!(migrate(work.path(), &none).is_err());
        assert_eq!(fs::read_dir(host).unwrap().count(), 0);
    }

    #[test]
    fn a_run_that_stopped_after_the_secrets_is_finished_and_a_foreign_sidecar_stays() {
        let work = deployment("TELEGRAM_BOT_TOKEN=token\n");
        migrate(work.path(), &none).unwrap();
        let host = work.path().join("data");
        fs::remove_file(host.join(DOCUMENT)).unwrap();
        let result = migrate(work.path(), &none).unwrap();
        assert_eq!(result["migrated"], json!(["telegram"]));
        assert!(host.join(DOCUMENT).is_file());
        fs::remove_file(host.join(DOCUMENT)).unwrap();
        // Written over the private file, so its mode stays.
        fs::write(host.join(SECRETS), "{}").unwrap();
        let result = migrate(work.path(), &none).unwrap();
        assert_eq!(result, json!({"migrated":[],"preserved":true}));
        assert_eq!(fs::read(host.join(SECRETS)).unwrap(), b"{}");
        assert!(!host.join(DOCUMENT).exists());
    }

    #[cfg(unix)]
    #[test]
    fn a_credential_file_the_host_would_refuse_is_named_and_nothing_is_written() {
        use std::os::unix::fs::{PermissionsExt, symlink};
        let work = deployment("TELEGRAM_BOT_TOKEN=token\n");
        let secrets = work.path().join("data").join(SECRETS);
        let other = work.path().join("other");
        fs::write(&other, "{}").unwrap();
        fs::set_permissions(&other, fs::Permissions::from_mode(0o600)).unwrap();
        let refused = || {
            let error = migrate(work.path(), &none).unwrap_err().to_string();
            assert!(error.contains(SECRETS), "{error}");
            assert_eq!(fs::read_dir(work.path().join("data")).unwrap().count(), 1);
            assert_eq!(fs::read(&other).unwrap(), b"{}");
            fs::remove_file(&secrets).unwrap();
        };
        fs::write(&secrets, "{}").unwrap();
        fs::set_permissions(&secrets, fs::Permissions::from_mode(0o644)).unwrap();
        refused();
        symlink(&other, &secrets).unwrap();
        refused();
        fs::hard_link(&other, &secrets).unwrap();
        refused();
        migrate(work.path(), &none).unwrap();
        assert!(sections(work.path()).get("telegram").is_some());
    }

    #[test]
    fn adding_the_qq_login_changes_nothing_else_in_env() {
        let env = "COMPOSE_PROFILES=snowluma\nNOTE='first\nBOT_DISPLAY_NAME=inside\nlast'\nSYSTEM_PROMPT=mine\n";
        let work = deployment(env);
        migrate(work.path(), &none).unwrap();
        assert_eq!(
            fs::read_to_string(work.path().join(".env")).unwrap(),
            format!("{env}\nSNOWLUMA_VNC_HOST=snowluma\n")
        );
    }

    #[test]
    fn a_credential_with_blanks_around_its_equals_sign_is_moved() {
        let work = deployment("export TELEGRAM_BOT_TOKEN = '123:token'  # mine\n");
        let result = migrate(work.path(), &none).unwrap();
        assert_eq!(result["migrated"], json!(["telegram"]));
    }

    // Upstream: test_platform_migration_keeps_qq_login_of_the_bundled_snowluma.
    #[test]
    fn the_bundled_snowluma_keeps_its_qq_login() {
        for (env, host) in [
            (
                "COMPOSE_PROFILES=snowluma\nONEBOT_ACCESS_TOKEN=kept\n",
                "snowluma",
            ),
            (
                "COMPOSE_PROFILES=snowluma\nSNOWLUMA_VNC_HOST=qq.example\n",
                "qq.example",
            ),
            ("COMPOSE_PROFILES=\n", ""),
        ] {
            let work = deployment(env);
            for _ in 0..2 {
                migrate(work.path(), &none).unwrap();
                let values = Document::load(work.path()).unwrap().values();
                assert_eq!(values.get("SNOWLUMA_VNC_HOST"), host);
                assert_eq!(
                    values.get("ONEBOT_ACCESS_TOKEN"),
                    if env.contains("kept") { "kept" } else { "" }
                );
            }
        }
    }
}
