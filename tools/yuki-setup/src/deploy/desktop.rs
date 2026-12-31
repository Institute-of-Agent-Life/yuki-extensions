//! `desktop-configure`: the first installation, from the one JSON object install.sh and Yuki
//! Desktop send on stdin. Everything is checked before the first write. A file that exists is
//! kept, and .env is written last, so an interrupted installation is finished by the same call.
//!
//! The Host reads data/yuki.toml, webui-config/model_profiles.toml, config/control-operators.toml
//! and the persona SOUL_FILE names, character/SOUL.md. .env keeps upstream's shape for Compose and
//! the deployment scripts.
use super::{
    RELEASE, add, change,
    environment::{Document, Values},
    wizard::{check_gateway, profiles},
};
use crate::Error;
use serde::Deserialize;
use serde_json::{Value, json};
use std::{
    fs, io,
    path::{Component, Path, PathBuf},
};

const OPERATORS: &str = "config/control-operators.toml";
pub(super) const MODELS: &str = "webui-config/model_profiles.toml";
const SETTINGS: &str = "data/yuki.toml";
/// Keys saved beside the model file. They win over .env, and nothing here writes them.
const SECRETS: &str = "webui-config/model_profiles.secrets.json";
/// What an upgrade made of an earlier model file. deploy/start.sh gives the Host this one wherever it is, with
/// the keys beside it, whatever .env names.
const CONVERTED: &str = "webui-config/yuki-core/model_profiles.toml";
const CONVERTED_SECRETS: &str = "webui-config/yuki-core/model_profiles.secrets.json";
/// Where the files are put together for the core to check, and what marks that directory.
const CHECK: &str = ".yuki-setup-check";
const MARKER: &str = "operation.json";
const KIND: &str = "yuki setup desktop-configure";
/// The one persona file.
pub(super) const SOUL: &str = "character/SOUL.md";
/// Where the Host kept it before SOUL_FILE counted. A copy there is kept and never merged.
const COPY: &str = "data/SOUL.md";
const TOKEN: &str = "YUKI_CONTROL_OPERATOR_TOKEN";

/// Every task the Host routes; it refuses a file that leaves one out.
const ROUTES: [&str; 6] = [
    "chat_agent",
    "memory_extraction",
    "memory_self_reflection",
    "memory_dream",
    "plugin_agent_session",
    "utility_structured",
];
/// The tasks upstream gives the auxiliary model, and the two that only this Host routes, which follow them as they
/// do in a converted file.
const AUXILIARY: [&str; 4] = [
    "memory_self_reflection",
    "memory_extraction",
    "memory_dream",
    "utility_structured",
];
/// The model capabilities the Host's profile schema names.
const CAPABILITIES: [&str; 6] = [
    "tools",
    "structured_output",
    "reasoning",
    "long_context",
    "native_web_search",
    "image_input",
];
/// Upstream names these too; the Host would refuse the whole model file for one of them.
const UNSUPPORTED: [&str; 2] = ["video_input", "prompt_cache_breakpoints"];

/// What upstream's setup grants the installer's operator.
const GRANTED: [&str; 34] = [
    "control.system.read",
    "control.health.read",
    "control.operation.read",
    "control.config.read",
    "control.config.mutate",
    "control.config.file.content.read",
    "control.config.file.mutate",
    "control.character.read",
    "control.character.mutate",
    "control.plugin.read",
    "control.plugin.mutate",
    "control.plugin.config.content.read",
    "control.plugin.config.mutate",
    "control.work.read",
    "control.work.mutate",
    "control.execution.metadata.read",
    "control.execution.content.read",
    "identity.person.read",
    "identity.person.create",
    "identity.person.enable",
    "identity.person.disable",
    "identity.person.superuser",
    "identity.person.forget",
    "identity.person.merge",
    "identity.person.rename",
    "identity.binding.read",
    "identity.binding.attach",
    "identity.binding.enable",
    "identity.binding.disable",
    "identity.binding.transfer",
    "identity.client.pair",
    "identity.client.revoke",
    "identity.presence.read",
    "identity.presence.set_ingest",
];

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Answers {
    protocol: String,
    base_url: String,
    #[serde(default)]
    api_key: String,
    model: String,
    #[serde(default)]
    provider: Option<String>,
    #[serde(default)]
    capabilities: Vec<String>,
}

pub(super) fn random<const N: usize>() -> Result<[u8; N], Error> {
    let mut bytes = [0; N];
    getrandom::fill(&mut bytes).map_err(|_| "no system randomness")?;
    Ok(bytes)
}

pub(super) fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|byte| format!("{byte:02x}")).collect()
}

pub(super) fn uuid4() -> Result<String, Error> {
    let mut bytes = random::<16>()?;
    bytes[6] = bytes[6] & 0x0f | 0x40;
    bytes[8] = bytes[8] & 0x3f | 0x80;
    let text = hex(&bytes);
    Ok([
        &text[..8],
        &text[8..12],
        &text[12..16],
        &text[16..20],
        &text[20..],
    ]
    .join("-"))
}

/// The Host refuses to start with any other address, so an installation must not record one.
fn check_endpoint(base: &str) -> Result<(), Error> {
    let invalid = "LLM_BASE_URL 必须是绝对 HTTP(S) 地址，且不含账号、查询或片段";
    let (scheme, rest) = base.split_once("://").ok_or(invalid)?;
    let authority = rest.split('/').next().unwrap_or_default();
    let (host, port) = if let Some(tail) = authority.strip_prefix('[') {
        let (host, after) = tail.split_once(']').ok_or(invalid)?;
        host.parse::<std::net::Ipv6Addr>().map_err(|_| invalid)?;
        let port = match after {
            "" => None,
            after => Some(after.strip_prefix(':').ok_or(invalid)?),
        };
        (host, port)
    } else {
        match authority.split_once(':') {
            Some((host, port)) => (host, Some(port)),
            None => (authority, None),
        }
    };
    if host.is_empty()
        || base.contains(['?', '#', '@', '\\'])
        || base.contains(|c: char| c.is_whitespace() || c.is_control())
        || port.is_some_and(|port| port.parse::<u16>().is_err())
    {
        return Err(invalid.into());
    }
    match scheme.to_ascii_lowercase().as_str() {
        "http" | "https" => Ok(()),
        _ => Err(invalid.into()),
    }
}

impl Answers {
    fn read(input: &str) -> Result<Self, Error> {
        // The parser's message may quote a submitted value.
        let answers: Self = serde_json::from_str(input)
            .map_err(|_| "安装答案无效：需要 protocol、base_url、model，可选 api_key、provider、capabilities")?;
        answers.checked()
    }

    /// What the guided setup was told about the main model.
    pub(super) fn given(
        protocol: &str,
        provider: &str,
        base_url: &str,
        api_key: &str,
        model: &str,
    ) -> Result<Self, Error> {
        let answers = Self {
            protocol: protocol.into(),
            base_url: base_url.into(),
            api_key: api_key.into(),
            model: model.into(),
            provider: Some(provider.into()),
            capabilities: Vec::new(),
        };
        answers.checked()
    }

    fn checked(self) -> Result<Self, Error> {
        let answers = self;
        if !matches!(
            answers.protocol.as_str(),
            "chat_completions" | "responses" | "anthropic_messages" | "gemini"
        ) {
            return Err("主模型协议无效".into());
        }
        check_endpoint(&answers.base_url)?;
        let model = answers.model.trim();
        if model.is_empty()
            || model.to_ascii_lowercase().starts_with("replace-with-")
            || model.contains(char::is_control)
        {
            return Err("LLM_MODEL 无效".into());
        }
        if answers.api_key.contains(char::is_control) {
            return Err("LLM_API_KEY 无效".into());
        }
        if answers.provider.as_ref().is_some_and(|name| {
            !(1..=64).contains(&name.len())
                || !name
                    .bytes()
                    .all(|b| b.is_ascii_alphanumeric() || b"_.-".contains(&b))
        }) {
            return Err("provider 无效".into());
        }
        if !answers.capabilities.iter().all(|name| {
            CAPABILITIES.contains(&name.as_str()) || UNSUPPORTED.contains(&name.as_str())
        }) {
            return Err("capabilities 无效".into());
        }
        Ok(answers)
    }

    fn provider(&self) -> &str {
        self.provider
            .as_deref()
            .unwrap_or(match self.protocol.as_str() {
                "anthropic_messages" => "anthropic",
                "gemini" => "gemini",
                _ => "openai_compatible",
            })
    }

    /// The connection as the core is asked about it.
    pub(super) fn connection(&self) -> Value {
        json!({"protocol":self.protocol,"provider":self.provider(),"base_url":self.base_url,
            "api_key":self.api_key,"model":self.model.trim()})
    }

    /// The model file. `auxiliary` gives the background tasks a model of their own, which .env names.
    pub(super) fn models(&self, auxiliary: bool) -> String {
        let provider = self.provider();
        // Agent routes require tools.
        let mut capabilities = vec!["tools"];
        for name in &self.capabilities {
            if CAPABILITIES.contains(&name.as_str()) && !capabilities.contains(&name.as_str()) {
                capabilities.push(name);
            }
        }
        let key = if self.api_key.is_empty() {
            ""
        } else {
            "LLM_API_KEY"
        };
        let background = if auxiliary {
            format!(
                r#"
[profiles.background_tasks]
provider = "{provider}"
protocol = "{protocol}"
base_url_env = "LLM_FLASH_BASE_URL"
api_key_env = "LLM_FLASH_API_KEY"
model_env = "LLM_FLASH_MODEL"
timeout_seconds = 600.0
max_retries = 1
default_temperature = 0.1
default_max_output_tokens = 8192
thinking_mode = "enabled"
reasoning_effort = "medium"
structured_output_mode = "text_json"
capabilities = []
"#,
                protocol = self.protocol,
            )
        } else {
            String::new()
        };
        let routes: String = ROUTES
            .iter()
            .map(|task| {
                let profile = if auxiliary && AUXILIARY.contains(task) {
                    "background_tasks"
                } else {
                    "primary_agent"
                };
                format!("{task} = \"{profile}\"\n")
            })
            .collect();
        format!(
            r#"schema_version = 3

# Generated by yuki setup. Secrets remain in .env.
[profiles.primary_agent]
provider = "{provider}"
protocol = "{protocol}"
base_url_env = "LLM_BASE_URL"
api_key_env = "{key}"
model_env = "LLM_MODEL"
timeout_seconds = 600.0
max_retries = 2
default_temperature = 0.7
default_max_output_tokens = 32768
thinking_mode = "enabled"
reasoning_effort = "medium"
reasoning_effort_env = "LLM_REASONING_EFFORT"
structured_output_mode = "function_tool"
capabilities = {capabilities}
{background}
[routes]
{routes}"#,
            protocol = self.protocol,
            capabilities = json!(capabilities),
        )
    }
}

fn exists(path: &Path) -> io::Result<bool> {
    match fs::symlink_metadata(path) {
        Ok(_) => Ok(true),
        Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(false),
        Err(error) => Err(error),
    }
}

/// The operator credential in .env and, unless a policy is already deployed, its policy.
fn operator(root: &Path, values: &mut Values) -> Result<Option<String>, Error> {
    if !values.get("CONTROL_OPERATORS_FILE").trim().is_empty() {
        return Ok(None);
    }
    values.set("CONTROL_OPERATORS_FILE", OPERATORS);
    let path = root.join(OPERATORS);
    let deployed = exists(&path)?;
    if deployed {
        let policy: toml::Table = toml::from_str(&fs::read_to_string(&path)?)
            .map_err(|_| "config/control-operators.toml 无法读取")?;
        let ours = policy
            .get("operators")
            .and_then(toml::Value::as_array)
            .is_some_and(|operators| {
                operators
                    .iter()
                    .any(|item| item.get("token_env").and_then(toml::Value::as_str) == Some(TOKEN))
            });
        if !ours {
            return Ok(None);
        }
    }
    let mut token = values.get(TOKEN).trim().to_owned();
    if token.is_empty() || token.to_ascii_lowercase().starts_with("replace-with-") {
        token = hex(&random::<32>()?);
        values.set(TOKEN, &token);
    }
    if !token.is_ascii() || !(32..=4096).contains(&token.len()) {
        return Err("YUKI_CONTROL_OPERATOR_TOKEN 必须是至少 32 字符的 ASCII 凭据".into());
    }
    if deployed {
        return Ok(None);
    }
    let granted: String = GRANTED
        .iter()
        .map(|name| format!("    \"{name}\",\n"))
        .collect();
    Ok(Some(format!(
        "[[operators]]\nprincipal_id = \"{}\"\ntoken_env = \"{TOKEN}\"\nenabled = true\nroles = [\"operator\"]\ncapabilities = [\n{granted}]\n",
        uuid4()?
    )))
}

/// The Host's own settings. The model file replaces protocol, endpoint, model and output limit
/// of `[main]` at every start, so its endpoint is one that nothing answers.
fn host_settings(values: &Values, models: &str) -> Result<String, Error> {
    let from_data = |file: &str| {
        if Path::new(file).is_absolute() {
            file.to_owned()
        } else {
            format!("../{file}")
        }
    };
    let or = |name: &str, fallback: &str| match values.get(name).trim() {
        "" => fallback.to_owned(),
        value => value.to_owned(),
    };
    let profile = |task: &str| {
        json!({"profile_task":task,"endpoint":"http://127.0.0.1:9/v1/chat/completions",
            "model":"model-profiles","name":or("YUKI_CHARACTER_NAME", "Yuki"),
            "timezone":or("DEFAULT_TIMEZONE", "Asia/Shanghai"),"merge_ms":450,"root_slots":64,
            "max_input_units":4_000_000,"max_output":32768,"allow_remote":true})
    };
    let settings = json!({"format_version":1,"listen":"0.0.0.0:8080",
        "model_profiles_file":from_data(models),
        "operator_registry_file":from_data(values.get("CONTROL_OPERATORS_FILE").trim()),
        "memory":{"mode":"lexical-only"},"main":profile("chat_agent"),
        "extraction":{"mode":"function_tool","profile":profile("memory_extraction")}});
    let settings = toml::Value::try_from(settings)?;
    Ok(format!(
        "# Generated by yuki setup. Models are in ../{models}.\n{}",
        toml::to_string(&settings)?
    ))
}

/// Settings that are already there, as a start reads them: which of its two model files counts is decided by what
/// is there, not by the one of them that this file names. Any other name stays, and is reported.
fn as_started(settings: &[u8], models: &str) -> Vec<u8> {
    let table = std::str::from_utf8(settings)
        .ok()
        .and_then(|text| toml::from_str::<toml::Table>(text).ok());
    let Some(mut table) = table else {
        return settings.to_vec();
    };
    let named = table
        .get("model_profiles_file")
        .and_then(toml::Value::as_str);
    let ours = named.is_some_and(|named| {
        let below = named
            .strip_prefix("../")
            .or_else(|| named.strip_prefix("/app/"));
        below.is_some_and(|below| [MODELS, CONVERTED].contains(&below))
    });
    if !ours {
        return settings.to_vec();
    }
    table.insert(
        "model_profiles_file".into(),
        toml::Value::String(format!("../{models}")),
    );
    toml::to_string(&table).map_or_else(|_| settings.to_vec(), String::into_bytes)
}

/// The model file a start uses, and the keys beside it.
fn in_effect(root: &Path) -> Result<(&'static str, &'static str), Error> {
    Ok(if exists(&root.join(CONVERTED))? {
        (CONVERTED, CONVERTED_SECRETS)
    } else {
        (MODELS, SECRETS)
    })
}

/// The persona is one file. Its content comes from the first of these that is there.
fn persona(root: &Path) -> Result<Vec<u8>, Error> {
    let source = [SOUL, COPY, "config/SOUL.md"]
        .into_iter()
        .map(|name| root.join(name))
        .find(|path| path.is_file())
        .ok_or("部署目录缺少 config/SOUL.md")?;
    Ok(fs::read(source).map_err(|_| "SOUL.md 无法读取")?)
}

/// The regular file `name` holds now, or None.
fn current(root: &Path, name: &str) -> Result<Option<Vec<u8>>, Error> {
    let path = root.join(name);
    let unreadable = |_| format!("已有的 {name} 无法读取；未做任何修改");
    let found = match fs::symlink_metadata(&path) {
        Ok(found) => found,
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(None),
        Err(error) => return Err(unreadable(error).into()),
    };
    if !found.is_file() {
        return Err(format!("已有的 {name} 不是普通文件；未做任何修改").into());
    }
    #[cfg(unix)]
    {
        use std::os::unix::fs::MetadataExt;
        if [SECRETS, CONVERTED_SECRETS].contains(&name) && found.mode() & 0o077 != 0 {
            return Err(
                format!("已有的 {name} 能被其他用户读取；未做任何修改。先把它改成 0600").into(),
            );
        }
        // The copy the core checks has one name. The Host refuses the file itself when it has more.
        if name != SETTINGS && found.nlink() != 1 {
            return Err(format!(
                "已有的 {name} 还有别的硬链接，Host 不会读取它；未做任何修改。先把它换成单独的文件"
            )
            .into());
        }
    }
    Ok(Some(fs::read(&path).map_err(unreadable)?))
}

/// One file the Host will read: what is there, or what this installation adds.
struct Planned {
    name: String,
    content: Option<Vec<u8>>,
    mode: u32,
    kept: bool,
}

impl Planned {
    fn new(root: &Path, name: &str, added: Option<String>, mode: u32) -> Result<Self, Error> {
        let found = current(root, name)?;
        Ok(Self {
            name: name.to_owned(),
            kept: found.is_some(),
            content: found.or_else(|| added.map(String::into_bytes)),
            mode,
        })
    }
}

impl Planned {
    /// For a policy: whether it is made here, and the settings that hold the operators' credentials.
    fn operators(&self) -> (bool, Vec<String>) {
        let table: toml::Table = self
            .content
            .as_deref()
            .and_then(|content| std::str::from_utf8(content).ok())
            .and_then(|text| toml::from_str(text).ok())
            .unwrap_or_default();
        let listed = table.get("operators").and_then(toml::Value::as_array);
        let names = listed
            .into_iter()
            .flatten()
            .filter(|item| item.get("enabled").and_then(toml::Value::as_bool) != Some(false))
            .filter_map(|item| item.get("token_env")?.as_str().map(str::to_owned))
            .collect();
        (!self.kept && self.content.is_some(), names)
    }
}

/// A private directory of this program inside the deployment, for as long as it lives. It gets its name with the
/// marker in it, which lists the files it may hold. A directory is removed only when it has nothing else.
struct Stage(PathBuf);

impl Stage {
    fn new(root: &Path, files: &[PathBuf]) -> Result<Self, Error> {
        let path = root.join(CHECK);
        Self::clear(&path)?;
        for item in fs::read_dir(root)? {
            let item = item?;
            // Stopped before it had its name.
            if item.file_name().to_str().is_some_and(unnamed) {
                Self::clear(&item.path())?;
            }
        }
        let operation = uuid4()?;
        let made = root.join(format!("{CHECK}-{operation}"));
        let mut builder = fs::DirBuilder::new();
        #[cfg(unix)]
        {
            use std::os::unix::fs::DirBuilderExt;
            builder.mode(0o700);
        }
        builder.create(&made)?;
        let marker = json!({"kind":KIND,"operation":operation,"files":files}).to_string();
        let named = add(&made.join(MARKER), marker.as_bytes(), 0o600, None)
            .and_then(|_| fs::rename(&made, &path));
        if let Err(error) = named {
            let _ = Self::clear(&made);
            return Err(error.into());
        }
        Ok(Self(path))
    }

    /// The files its marker lists, if the marker is one of this program.
    fn listed(path: &Path) -> Option<Vec<PathBuf>> {
        let marker: Value = serde_json::from_slice(&fs::read(path.join(MARKER)).ok()?).ok()?;
        let own = marker["kind"] == KIND && marker["operation"].as_str().is_some_and(identifier);
        let files = marker["files"].as_array().filter(|_| own)?;
        files
            .iter()
            .map(|file| file.as_str().map(PathBuf::from))
            .collect()
    }

    /// Whether `path` has nothing, or only the beginning of a marker that an earlier version was writing in place.
    fn cut_off(path: &Path) -> Result<bool, Error> {
        for item in fs::read_dir(path)? {
            let item = item?;
            if item.file_name() != MARKER || !item.file_type()?.is_file() {
                return Ok(false);
            }
        }
        let begun = match fs::read(path.join(MARKER)) {
            Ok(begun) => begun,
            Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(true),
            Err(error) => return Err(error.into()),
        };
        Ok(format!("{{\"kind\":\"{KIND}\",\"operation\":\"")
            .as_bytes()
            .starts_with(&begun))
    }

    /// Put everything in `path` into `found`, files and directories apart, each directory after what is in it.
    /// False when something there is not on the list.
    fn contents(
        path: &Path,
        below: &Path,
        listed: &[PathBuf],
        found: &mut [Vec<PathBuf>; 2],
    ) -> Result<bool, Error> {
        for item in fs::read_dir(path.join(below))? {
            let item = item?;
            let name = below.join(item.file_name());
            let kind = item.file_type()?;
            // What `add` was writing when it was stopped.
            let staged = item
                .file_name()
                .to_string_lossy()
                .starts_with(".yuki-setup-");
            if kind.is_dir() {
                let known =
                    name == Path::new("data") || listed.iter().any(|f| f.starts_with(&name));
                if !known || !Self::contents(path, &name, listed, found)? {
                    return Ok(false);
                }
                found[1].push(name);
            } else if !kind.is_file() || !staged && !listed.contains(&name) {
                return Ok(false);
            } else {
                found[0].push(name);
            }
        }
        Ok(true)
    }

    fn clear(path: &Path) -> Result<(), Error> {
        let name = path.file_name().and_then(|name| name.to_str());
        let name = name.unwrap_or(CHECK);
        let foreign = || format!("{name} 不是 yuki setup 建立的；未做任何修改。移走它后重跑");
        match fs::symlink_metadata(path) {
            Ok(found) if found.is_dir() => {}
            Ok(_) => return Err(foreign().into()),
            Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(()),
            Err(error) => return Err(error.into()),
        }
        let mut listed = match Self::listed(path) {
            Some(listed) => listed,
            None if unnamed(name) || Self::cut_off(path)? => Vec::new(),
            None => return Err(foreign().into()),
        };
        listed.push(MARKER.into());
        let mut found = [Vec::new(), Vec::new()];
        if !Self::contents(path, Path::new(""), &listed, &mut found)? {
            return Err(foreign().into());
        }
        let [mut files, directories] = found;
        // The marker goes last, so that this can be interrupted too.
        files.retain(|file| file != Path::new(MARKER));
        for file in files {
            fs::remove_file(path.join(file))?;
        }
        for directory in directories {
            fs::remove_dir(path.join(directory))?;
        }
        if exists(&path.join(MARKER))? {
            fs::remove_file(path.join(MARKER))?;
        }
        Ok(fs::remove_dir(path)?)
    }
}

/// Whether a text has the form `uuid4` gives.
fn identifier(text: &str) -> bool {
    text.len() == 36 && text.bytes().all(|b| b.is_ascii_hexdigit() || b == b'-')
}

/// Whether a name is the one a directory has before its marker is whole. It holds nothing but that.
fn unnamed(name: &str) -> bool {
    name.strip_prefix(CHECK)
        .and_then(|rest| rest.strip_prefix('-'))
        .is_some_and(identifier)
}

impl Drop for Stage {
    fn drop(&mut self) {
        // One that stays has its marker, and the next run removes it.
        let _ = Self::clear(&self.0);
    }
}

/// Where a file goes in the stage. An absolute path is read where it is.
fn inside(name: &str) -> Option<PathBuf> {
    Path::new(name)
        .components()
        .filter(|part| *part != Component::CurDir)
        .map(|part| match part {
            Component::Normal(part) => Some(part),
            _ => None,
        })
        .collect()
}

/// What the core has against a set of files: the file, a setting of .env, or neither, and the field.
enum Fault {
    File(String, String),
    Setting(String),
    Other(String),
}

/// The core reads the whole set that will be in effect, as a start would, before any of it is written.
fn examine(
    root: &Path,
    planned: &[Planned; 4],
    values: &Values,
    connection: &Value,
    verify: &Verify,
) -> Result<Option<Fault>, Error> {
    let [models, _, _, secrets] = planned;
    let staged: Vec<_> = planned
        .iter()
        .filter_map(|file| Some((inside(&file.name)?, file)))
        .collect();
    let names: Vec<_> = staged.iter().map(|(name, _)| name.clone()).collect();
    let stage = Stage::new(root, &names)?;
    fs::create_dir(stage.0.join("data"))?;
    for (name, file) in &staged {
        let Some(content) = &file.content else {
            continue;
        };
        let path = stage.0.join(name);
        fs::create_dir_all(path.parent().ok_or("invalid file name")?)?;
        if file.name == SETTINGS {
            add(&path, &as_started(content, &models.name), 0o600, None)?;
        } else {
            add(&path, content, 0o600, None)?;
        }
    }
    let report = verify(&stage.0, values, connection)
        .map_err(|_| "yuki-core 没能核对这次的设置；未做任何修改。用 YUKI_CORE_BIN 指定它后重跑")?;
    if report["ok"] == true {
        return Ok(None);
    }
    // Both come from the core's fixed lists; a longer or stranger one is not repeated.
    let field = report["field"]
        .as_str()
        .filter(|field| {
            field.len() <= 64
                && field
                    .bytes()
                    .all(|b| b.is_ascii_alphanumeric() || b"_./".contains(&b))
        })
        .unwrap_or("content")
        .to_owned();
    let name = match report["file"].as_str() {
        Some("settings") => SETTINGS,
        Some("models") => models.name.as_str(),
        Some("secrets") => secrets.name.as_str(),
        Some("operators") => values.get("CONTROL_OPERATORS_FILE").trim(),
        Some("environment") => return Ok(Some(Fault::Setting(field))),
        _ => return Ok(Some(Fault::Other(field))),
    };
    Ok(Some(Fault::File(name.to_owned(), field)))
}

/// A file an earlier run or the user left decides what the Host does. One that says something else than these
/// answers would win over them in silence, so the installation stops and names it.
fn settle(
    root: &Path,
    planned: &[Planned; 4],
    values: &Values,
    connection: &Value,
    verify: &Verify,
) -> Result<(), Error> {
    let (name, field) = match examine(root, planned, values, connection, verify)? {
        None => return Ok(()),
        Some(Fault::File(name, field)) => (name, field),
        Some(Fault::Setting(field)) => {
            return Err(format!("设置 {field} 的值不能用；未做任何修改").into());
        }
        Some(Fault::Other(field)) => {
            return Err(format!("Host 不接受这次的答案（{field}）；未做任何修改").into());
        }
    };
    Err(if planned.iter().any(|file| file.kept && file.name == name) {
        format!(
            "已有的 {name} 与这次的答案不一致（{field}）；未做任何修改。用原来的答案重跑，或移走这个文件"
        )
    } else {
        format!("Host 不接受将要写入的 {name}（{field}）；未做任何修改")
    }
    .into())
}

/// The core's report on a directory, the settings in .env and the connection chosen here.
pub(super) type Verify<'a> = dyn Fn(&Path, &Values, &Value) -> io::Result<Value> + 'a;

/// A first installation that the core has read whole. Nothing of it is written yet.
pub(super) struct Installation {
    env: String,
    pub(super) values: Values,
    soul: Vec<u8>,
    planned: [Planned; 4],
}

/// Put the installation together. `values` are the whole .env, and `fixed` names those that are decided here.
pub(super) fn prepare(
    root: &Path,
    document: &Document,
    values: &Values,
    fixed: &[&str],
    models: (String, Value),
    verify: &Verify,
) -> Result<Installation, Error> {
    let (added, connection) = models;
    // One setting may be made of others. So what counts is what the finished file says when it is read again,
    // which is what the Host gets.
    let document = Document::new(&document.merge(values, fixed)?);
    let mut values = document.values();
    let policy = operator(root, &mut values)?;
    let env = document.merge(&values, &["CONTROL_OPERATORS_FILE", TOKEN])?;
    let mut values = Document::new(&env).values();
    let soul = persona(root)?;
    let operators = values.get("CONTROL_OPERATORS_FILE").trim().to_owned();
    let (models, secrets) = in_effect(root)?;
    values.set("MODEL_PROFILES_FILE", models);
    let settings = host_settings(&values, models)?;
    let planned = [
        Planned::new(root, models, Some(added), 0o600)?,
        Planned::new(root, &operators, policy, 0o644)?,
        Planned::new(root, SETTINGS, Some(settings), 0o600)?,
        Planned::new(root, secrets, None, 0o600)?,
    ];
    if let Some(models) = &planned[0].content {
        connected(models, &values)?;
    }
    settle(root, &planned, &values, &connection, verify)?;
    Ok(Installation {
        env,
        values,
        soul,
        planned,
    })
}

impl Installation {
    /// The name of a model file that was there before and stays.
    pub(super) fn models_kept(&self) -> Option<&str> {
        let models = &self.planned[0];
        models.kept.then_some(models.name.as_str())
    }

    /// Whether this installation made the operator, and the settings that hold the operators' credentials.
    pub(super) fn operators(&self) -> (bool, Vec<String>) {
        self.planned[1].operators()
    }

    /// Write it, and `more` that belongs to it, as one change: a setup that is stopped has written nothing, or
    /// the next one finishes it. .env comes last and completes the installation.
    pub(super) fn write(&self, root: &Path, more: Vec<change::File>) -> Result<(), Error> {
        let new = |name: &str, after: &[u8], mode: u32| change::File {
            name: name.to_owned(),
            before: None,
            after: after.to_vec(),
            mode,
            backed: false,
        };
        let mut files = Vec::new();
        if !exists(&root.join(SOUL))? {
            files.push(new(SOUL, &self.soul, 0o640));
        }
        for file in &self.planned {
            let read = file.content.as_deref().filter(|_| file.kept);
            if current(root, &file.name)?.as_deref() != read {
                return Err(change::Trouble::Moved(file.name.clone()).error());
            }
            if let (Some(content), false) = (&file.content, file.kept) {
                files.push(new(&file.name, content, file.mode));
            }
        }
        files.extend(more);
        files.push(new(".env", self.env.as_bytes(), 0o600));
        change::directories(
            root,
            &[
                "data",
                "character",
                "config",
                "webui-config",
                "workspace",
                "plugins",
            ],
        )?;
        change::commit(root, &files).map_err(change::Trouble::error)?;
        Ok(())
    }
}

/// The connection a model file and its saved keys give the Agent, as the Host makes it out of them.
fn agent(models: &[u8], secrets: Option<&[u8]>, values: &Values) -> Option<Value> {
    let models: Value = toml::from_str(std::str::from_utf8(models).ok()?).ok()?;
    let keys: Value = match secrets {
        Some(secrets) => serde_json::from_slice(secrets).ok()?,
        None => Value::Null,
    };
    let profile = &models["profiles"][models["routes"]["chat_agent"].as_str()?];
    // A name that is given in .env counts before the value beside it.
    let either = |name: &str| {
        let named = profile[format!("{name}_env")].as_str().unwrap_or_default();
        match values.get(named).trim() {
            "" => profile[name].as_str().map(str::to_owned),
            value => Some(value.to_owned()),
        }
    };
    let alias = profile["api_key_env"].as_str().unwrap_or_default();
    let key = keys["keys"][alias].as_str();
    Some(
        json!({"protocol":profile["protocol"].as_str()?,"provider":profile["provider"].as_str()?,
        "base_url":either("base_url")?,"model":either("model")?,
        "api_key":key.unwrap_or_else(|| values.get(alias))}),
    )
}

/// Refuse a deployment whose .env names a model file somewhere else than setup knows it.
pub(super) fn known_models(root: &Path, values: &Values) -> Result<(), Error> {
    let named = values.get("MODEL_PROFILES_FILE").trim();
    let below = named.strip_prefix("/app/").unwrap_or(named);
    let whole = root.canonicalize().unwrap_or_else(|_| root.to_owned());
    let known = |file: &&str| {
        let named = Path::new(named);
        below == *file || named == root.join(file) || named == whole.join(file)
    };
    if [MODELS, CONVERTED].iter().any(known) {
        return Ok(());
    }
    Err(
        ".env 的 MODEL_PROFILES_FILE 仍指向旧路径；先改为 webui-config/model_profiles.toml。"
            .into(),
    )
}

/// Refuse a deployment whose model file is still where an earlier Yuki had it.
pub(super) fn migrated(root: &Path) -> Result<(), Error> {
    if !root.join(MODELS).is_file() && root.join("config/model_profiles.toml").is_file() {
        return Err("发现旧 config/model_profiles.toml，但新 webui-config/model_profiles.toml 不存在；先按 Model-Profile-Path-Migration.md 核对并迁移模型文件及同目录 secrets，再运行 setup。".into());
    }
    Ok(())
}

/// Name what a connection that is switched on lacks. The main model's own is in the model file, and .env has to
/// give only what that takes from it.
fn connected(models: &[u8], values: &Values) -> Result<(), Error> {
    let table: Value = std::str::from_utf8(models)
        .ok()
        .and_then(|text| toml::from_str(text).ok())
        .unwrap_or_default();
    let taken = |profile: &Value, name: &str| {
        ["base_url_env", "model_env"]
            .iter()
            .any(|field| profile[field].as_str() == Some(name))
    };
    let main = &table["profiles"][table["routes"]["chat_agent"].as_str().unwrap_or_default()];
    let flash = ["background_tasks", "flash"].map(|name| &table["profiles"][name]);
    let on = |name: &str| values.get(name).trim().eq_ignore_ascii_case("true");
    let groups = [
        ("基础配置", ["LLM_BASE_URL", "LLM_MODEL"], None),
        ("Flash ", ["LLM_FLASH_BASE_URL", "LLM_FLASH_MODEL"], None),
        (
            "Embedding ",
            ["MEMORY_EMBEDDING_BASE_URL", "MEMORY_EMBEDDING_MODEL"],
            Some(on("MEMORY_EMBEDDING_ENABLED")),
        ),
        (
            "Vision ",
            ["VISION_BASE_URL", "VISION_MODEL"],
            Some(on("VISION_ENABLED")),
        ),
    ];
    let mut addresses = Vec::new();
    for (label, names, on) in groups {
        let needed = |name: &&str| {
            on.unwrap_or_else(|| {
                taken(main, name) || flash.iter().any(|profile| taken(profile, name))
            })
        };
        let missing: Vec<&str> = names
            .into_iter()
            .filter(needed)
            .filter(|name| {
                let value = values.get(name).trim().to_lowercase();
                value.is_empty() || value.starts_with("replace-with-")
            })
            .collect();
        if !missing.is_empty() {
            return Err(format!("{label}本地验证失败，缺少：{}", missing.join(", ")).into());
        }
        if needed(&names[0]) {
            addresses.push(names[0]);
        }
    }
    for name in addresses {
        if !absolute(values.get(name).trim()) {
            return Err(format!("{name} 必须是绝对 HTTP(S) 地址").into());
        }
    }
    Ok(())
}

pub(super) fn absolute(address: &str) -> bool {
    address.split_once("://").is_some_and(|(scheme, rest)| {
        ["http", "https"].contains(&scheme.to_lowercase().as_str())
            && rest.split(['/', '?', '#']).next() != Some("")
    })
}

/// Whether the Agent can search with a connection's own key, as the core finds the address for it.
pub(super) fn searchable(provider: &str, protocol: &str, base: &str) -> bool {
    let provider = provider.trim().to_lowercase();
    if ["gemini", "anthropic_messages"].contains(&protocol)
        || protocol == "responses" && provider != "deepseek"
    {
        return true;
    }
    let Some((_, rest)) = base.trim().split_once("://") else {
        return false;
    };
    let path = rest.find('/').map_or("", |at| &rest[at..]);
    match provider.as_str() {
        "groq" | "mistral" | "siliconflow" | "together" | "fake" => false,
        _ if rest.contains(['@', '?']) => false,
        "deepseek" => ["", "/v1"].contains(&path.trim_end_matches('/')),
        "zhipu" => path.trim_end_matches('/') == "/api/paas/v4",
        _ => true,
    }
}

/// Have the core read the files of a deployment that is set up, with the connection they give the Agent.
fn sound(
    root: &Path,
    planned: &[Planned; 4],
    values: &Values,
    verify: &Verify,
) -> Result<Value, Error> {
    let [models, _, _, secrets] = planned;
    let name = &models.name;
    let content = models.content.as_deref();
    let content = content.ok_or_else(|| format!("无法读取 {name}"))?;
    let connection = agent(content, secrets.content.as_deref(), values)
        .ok_or_else(|| format!("{name} 没有可用的主模型连接"))?;
    match examine(root, planned, values, &connection, verify)? {
        None => Ok(connection),
        Some(Fault::File(name, field)) => Err(format!("{name} 不能用（{field}）").into()),
        Some(Fault::Setting(field) | Fault::Other(field)) => {
            Err(format!("设置 {field} 的值不能用").into())
        }
    }
}

/// What the model file of a deployment that is set up says.
pub(super) struct Standing {
    /// The Agent's connection, or None without a file or a usable route.
    pub(super) connection: Option<Value>,
    /// Whether the background tasks have a model of their own.
    pub(super) auxiliary: bool,
    /// Whether there is a model file.
    pub(super) found: bool,
    /// Whether the Agent can search: with a connection the file names, or with its own.
    pub(super) searches: bool,
    /// What the file's own `[search]` and `[vision]` switch on or off. The Host then asks no setting.
    pub(super) search: Option<bool>,
    pub(super) vision: Option<bool>,
}

pub(super) fn standing(root: &Path, values: &Values) -> Result<Standing, Error> {
    let (models, secrets) = in_effect(root)?;
    let Some(content) = current(root, models)? else {
        return Ok(Standing {
            connection: None,
            auxiliary: false,
            found: false,
            searches: true,
            search: None,
            vision: None,
        });
    };
    let table: Value = std::str::from_utf8(&content)
        .ok()
        .and_then(|text| toml::from_str(text).ok())
        .ok_or_else(|| format!("{models} 无法读取"))?;
    let routes = &table["routes"];
    let connection = agent(&content, current(root, secrets)?.as_deref(), values);
    let main = &table["profiles"][routes["chat_agent"].as_str().unwrap_or_default()];
    let named = main["search_connection"].is_string()
        || table["search_connection"].is_string()
        || ["native", "both"].contains(&main["search_mode"].as_str().unwrap_or_default());
    let own = connection.as_ref().is_some_and(|main| {
        let text = |name: &str| main[name].as_str().unwrap_or_default();
        searchable(text("provider"), text("protocol"), text("base_url"))
    });
    let vision = &table["vision"];
    Ok(Standing {
        auxiliary: routes["memory_dream"] != routes["chat_agent"],
        found: true,
        searches: named || own && main["search_mode"] != "disabled",
        search: table["search"]["mode"]
            .as_str()
            .map(|mode| ["native", "both"].contains(&mode)),
        vision: vision.is_object().then(|| vision["enabled"] != false),
        connection,
    })
}

/// The model file with the search backend that is chosen here. Everything else in it stays as it is written.
fn searched(content: &[u8]) -> Result<Vec<u8>, Error> {
    const NAME: &str = "search_backend";
    const WANTED: &str = "\"model\"";
    let refused = "无法在模型配置里改 search_backend；未做任何修改。请用 yuki admin model 修改";
    let text = std::str::from_utf8(content).map_err(|_| refused)?;
    let table = |text: &str| toml::from_str::<toml::Table>(text).map_err(|_| refused);
    let mut wanted = table(text)?;
    if wanted.get(NAME).and_then(toml::Value::as_str) == Some("model") {
        return Ok(content.to_vec());
    }
    wanted.insert(NAME.into(), toml::Value::String("model".into()));
    let mut lines: Vec<String> = text.split_inclusive('\n').map(str::to_owned).collect();
    let top = lines
        .iter()
        .position(|line| line.trim_start().starts_with('['))
        .unwrap_or(lines.len());
    // The value of a top-level line of this name.
    let value = |line: &str, name: &str| -> Option<usize> {
        let rest = line.trim_start().strip_prefix(name)?.trim_start();
        let rest = rest.strip_prefix('=')?.trim_start();
        Some(line.len() - rest.len())
    };
    let place = |name: &str| {
        let mut numbered = lines[..top].iter().enumerate();
        numbered.find_map(|(at, line)| Some((at, value(line, name)?)))
    };
    if let Some((at, start)) = place(NAME) {
        let line = &lines[at];
        let quote = line[start..].chars().next().unwrap_or_default();
        let end = line[start..].get(1..).and_then(|rest| rest.find(quote));
        let end = start + end.ok_or(refused)? + 2;
        let changed = format!("{}{WANTED}{}", &line[..start], &line[end..]);
        lines[at] = changed;
    } else {
        // Where upstream's setup puts it.
        let at = place("schema_version").map_or(0, |(at, _)| at + 1);
        lines.insert(at, format!("{NAME} = {WANTED}\n"));
    }
    let changed = lines.concat();
    // A line that only looks like one of its settings, inside a longer value, shows here.
    if table(&changed)? != wanted {
        return Err(refused.into());
    }
    Ok(changed.into_bytes())
}

/// What the answers change about the model file.
pub(super) struct Models {
    /// The file for a deployment that has none.
    pub(super) made: Option<String>,
    /// Whether the Agent's searches go to its own model from now on.
    pub(super) search: bool,
}

/// A change of a deployment that is set up, which the core has read whole. Nothing of it is written yet.
pub(super) struct Revision {
    /// In the order they are to be written in: .env completes the change.
    pub(super) files: Vec<change::File>,
    pub(super) values: Values,
    pub(super) connection: Value,
    /// Whether the model file is new.
    pub(super) made: bool,
    policy: Planned,
}

impl Revision {
    pub(super) fn operators(&self) -> (bool, Vec<String>) {
        self.policy.operators()
    }

    /// Whether a running Host has to start again, by what upstream marks as such.
    pub(super) fn restarts(&self) -> bool {
        let mut files = self.files.iter();
        files.any(|file| file.name != SOUL && file.before.as_ref() != Some(&file.after))
    }
}

/// Put a change together. Of .env only the settings that get another value are written again; the others keep
/// their lines, also when one is made of others.
pub(super) fn revise(
    root: &Path,
    document: &Document,
    values: &Values,
    models: Models,
    verify: &Verify,
) -> Result<Revision, Error> {
    let before = document.text().as_bytes().to_vec();
    let document = Document::new(&document.merge(values, &[])?);
    let mut values = document.values();
    let policy = operator(root, &mut values)?;
    let env = document.merge(&values, &[])?;
    let mut settings = Document::new(&env).settings();
    let operators = settings.get("CONTROL_OPERATORS_FILE").trim().to_owned();
    let (name, secrets) = in_effect(root)?;
    let found = current(root, name)?;
    let content = match &found {
        Some(content) if models.search => searched(content)?,
        Some(content) => content.clone(),
        None => models
            .made
            .ok_or_else(|| format!("无法读取 {name}"))?
            .into_bytes(),
    };
    settings.set("MODEL_PROFILES_FILE", name);
    let host = host_settings(&settings, name)?;
    let planned = [
        Planned {
            name: name.to_owned(),
            content: Some(content.clone()),
            mode: change::mode(&root.join(name), 0o600),
            kept: found.is_some(),
        },
        Planned::new(root, &operators, policy, 0o644)?,
        // Without one the next start makes this one.
        Planned::new(root, SETTINGS, Some(host), 0o600)?,
        Planned::new(root, secrets, None, 0o600)?,
    ];
    connected(&content, &settings)?;
    let connection = sound(root, &planned, &settings, verify)?;
    let made = found.is_none();
    let [models, policy, _, _] = planned;
    let mut files = Vec::new();
    if found.as_ref() != Some(&content) {
        files.push(change::File {
            name: models.name,
            before: found,
            after: content,
            mode: models.mode,
            backed: true,
        });
    }
    if let (Some(content), false) = (&policy.content, policy.kept) {
        files.push(change::File {
            name: policy.name.clone(),
            before: None,
            after: content.clone(),
            mode: policy.mode,
            backed: true,
        });
    }
    if !exists(&root.join(SOUL))? {
        files.push(change::File {
            name: SOUL.into(),
            before: None,
            after: persona(root)?,
            mode: 0o640,
            backed: false,
        });
    }
    files.push(change::File {
        name: ".env".into(),
        before: Some(before),
        after: env.into_bytes(),
        mode: 0o600,
        backed: true,
    });
    Ok(Revision {
        files,
        values: settings,
        connection,
        made,
        policy,
    })
}

/// The settings of a deployment that setup has finished.
pub(super) fn configured(root: &Path) -> Result<Values, Error> {
    migrated(root)?;
    if !root.join(".env").is_file() {
        return Err("尚未生成 .env，请先运行 yuki setup".into());
    }
    let values = Document::load(root)?.settings();
    known_models(root, &values)?;
    Ok(values)
}

/// `validate`: hold the deployment as it is against what a start reads. Nothing is changed.
pub(super) fn validate(root: &Path, verify: &Verify) -> Result<(), Error> {
    let mut values = configured(root)?;
    if profiles(&values).contains("snowluma") {
        check_gateway(&values)?;
    }
    let soul = match values.get("SOUL_FILE").trim() {
        "" => SOUL,
        named => named.strip_prefix("/app/").unwrap_or(named),
    };
    if !root.join(soul).is_file() {
        return Err(format!("人格文件 {soul} 不存在；重跑 yuki setup 或放回它").into());
    }
    let (models, secrets) = in_effect(root)?;
    values.set("MODEL_PROFILES_FILE", models);
    let operators = values.get("CONTROL_OPERATORS_FILE").trim().to_owned();
    let planned = [
        Planned::new(root, models, None, 0o600)?,
        Planned::new(root, &operators, None, 0o644)?,
        Planned::new(root, SETTINGS, None, 0o600)?,
        Planned::new(root, secrets, None, 0o600)?,
    ];
    if let Some(models) = &planned[0].content {
        connected(models, &values)?;
    }
    sound(root, &planned, &values, verify).map(|_| ())
}

/// `check` sends one text request to the model chosen here and gives upstream's report of it.
pub(super) fn configure(
    root: &Path,
    input: &str,
    check: &dyn Fn(&Value) -> Value,
    verify: &Verify,
) -> Result<Value, Error> {
    let answers = Answers::read(input)?;
    if root.join(".env").is_file() {
        return Ok(json!({"configured":true,"version":RELEASE,"preserved":true}));
    }
    let document = Document::load(root)?;
    let mut values = document.values();
    let decided = [
        ("YUKI_VERSION", RELEASE),
        ("COMPOSE_PROFILES", ""),
        ("ONEBOT_ACCESS_TOKEN", ""),
        ("LLM_BASE_URL", answers.base_url.as_str()),
        ("LLM_API_KEY", answers.api_key.as_str()),
        ("LLM_MODEL", answers.model.trim()),
        ("MODEL_PROFILES_FILE", MODELS),
        ("SOUL_FILE", SOUL),
        ("WEB_MODE", "native"),
        ("MEMORY_EMBEDDING_ENABLED", "false"),
        ("VISION_ENABLED", "false"),
    ];
    for (name, value) in decided {
        values.set(name, value);
    }
    let fixed = decided.map(|(name, _)| name);
    let connection = answers.connection();
    let models = (answers.models(false), connection.clone());
    let installation = prepare(root, &document, &values, &fixed, models, verify)?;
    installation.write(root, Vec::new())?;
    // As upstream: a model file that was there before is not tried.
    let connection = if installation.models_kept().is_some() {
        Value::Null
    } else {
        check(&connection)
    };
    let mut result = json!({"configured":true,"version":RELEASE,"connection_check":connection});
    let copy = root.join(COPY);
    if copy.is_file() && fs::read(&copy).ok() != fs::read(root.join(SOUL)).ok() {
        result["different_persona_kept"] = json!(COPY);
    }
    let ignored: Vec<_> = answers
        .capabilities
        .iter()
        .filter(|name| UNSUPPORTED.contains(&name.as_str()))
        .collect();
    if !ignored.is_empty() {
        result["unsupported_capabilities"] = json!(ignored);
    }
    Ok(result)
}

#[cfg(test)]
mod tests {
    use super::*;

    const KEY: &str = "isolated-local-test";

    // Upstream: test_existing_setup_native_selection_replaces_old_tavily_inheritance, for the file; and, for what
    // of it stays, test_setup_rewrite_keeps_semantic_route_and_concurrent_saves.
    #[test]
    fn the_search_backend_is_changed_and_the_rest_of_the_file_stays() {
        let rest = "# mine\n[profiles.a]\nmodel = \"m\" # kept\nheaders = { X-Fixture = \"kept\" }\n[semantic_observation]\nroute = \"jev\"\n";
        for (top, wanted) in [
            (
                "schema_version = 3\n",
                "schema_version = 3\nsearch_backend = \"model\"\n",
            ),
            (
                "search_backend = 'tavily' # old\nschema_version = 3\n",
                "search_backend = \"model\" # old\nschema_version = 3\n",
            ),
            ("search_backend=\"model\"\n", "search_backend=\"model\"\n"),
            ("", "search_backend = \"model\"\n"),
        ] {
            let done = searched(format!("{top}{rest}").as_bytes()).unwrap();
            let done = String::from_utf8(done).unwrap();
            assert_eq!(done, format!("{wanted}{rest}"));
        }
        for broken in [
            "not toml",
            "search_backend = 7\n",
            "note = \"\"\"\nsearch_backend = 'x'\n\"\"\"\n",
        ] {
            assert!(searched(broken.as_bytes()).is_err(), "{broken}");
        }
    }

    // As the core's own test of it: with an address that searches, or none.
    #[test]
    fn a_provider_without_a_search_is_known() {
        for (provider, protocol, base, wanted) in [
            ("deepseek", "responses", "https://a.example/v1/", true),
            ("deepseek", "chat_completions", "https://a.example/x", false),
            ("gemini", "gemini", "https://a.example/v1beta", true),
            (
                "zhipu",
                "chat_completions",
                "https://a.example/api/paas/v4",
                true,
            ),
            ("zhipu", "chat_completions", "https://a.example/v1", false),
            ("groq", "chat_completions", "https://a.example/v1", false),
            ("qwen", "chat_completions", "https://a.example/v1", true),
        ] {
            assert_eq!(searchable(provider, protocol, base), wanted, "{provider}");
        }
    }

    fn configure(root: &Path, input: &str) -> Result<Value, Error> {
        super::configure(root, input, &|_| Value::Null, &core)
    }

    /// In the core's place: the parts of its check that these tests turn on.
    fn core(stage: &Path, values: &Values, connection: &Value) -> io::Result<Value> {
        let fault = |file: &str, field: &str| Ok(json!({"ok":false,"file":file,"field":field}));
        let host = table(&stage.join(SETTINGS));
        if host["model_profiles_file"].as_str() != Some("../webui-config/model_profiles.toml") {
            return fault("settings", "model_profiles_file");
        }
        assert!(stage.join(values.get("CONTROL_OPERATORS_FILE")).is_file());
        let models = table(&stage.join(MODELS));
        let profile = &models["profiles"]["primary_agent"];
        if profile["protocol"].as_str() != connection["protocol"].as_str() {
            return fault("models", "protocol");
        }
        let name = profile["api_key_env"].as_str().unwrap_or_default();
        let key = if name.is_empty() {
            ""
        } else {
            values.get(name)
        };
        if name.is_empty() != key.is_empty() || connection["api_key"] != key {
            return fault("models", "api_key");
        }
        if let Ok(saved) = fs::read(stage.join(SECRETS)) {
            let saved: Value = serde_json::from_slice(&saved).unwrap();
            if saved["keys"]["LLM_API_KEY"] != connection["api_key"] {
                return fault("secrets", "api_key");
            }
        }
        Ok(json!({"ok":true}))
    }

    fn bundle() -> tempfile::TempDir {
        let work = tempfile::tempdir().unwrap();
        fs::write(
            work.path().join(".env.example"),
            "# Yuki\nYUKI_CHARACTER_NAME=Yuki\nLLM_MODEL=replace-with-model-name\nAUTOMATION_ENABLED=true\n",
        )
        .unwrap();
        fs::create_dir(work.path().join("config")).unwrap();
        fs::write(work.path().join("config/SOUL.md"), "{{name}}\n").unwrap();
        work
    }

    fn body(base: &str, model: &str) -> String {
        json!({"protocol":"chat_completions","base_url":base,"api_key":KEY,"model":model})
            .to_string()
    }

    fn table(path: &Path) -> toml::Table {
        toml::from_str(&fs::read_to_string(path).unwrap()).unwrap()
    }

    fn files(root: &Path) -> Vec<(String, Vec<u8>)> {
        [".env", SOUL, "data/yuki.toml", MODELS, OPERATORS]
            .into_iter()
            .map(|name| (name.to_owned(), fs::read(root.join(name)).unwrap()))
            .collect()
    }

    #[test]
    fn an_installation_is_validated_as_it_is_and_stays() {
        let work = bundle();
        let root = work.path();
        let check = || super::validate(root, &core).map_err(|error| error.to_string());
        assert!(check().unwrap_err().contains("尚未生成 .env"));
        configure(root, &body("https://api.example/v1", "m")).unwrap();
        let env = fs::read_to_string(root.join(".env")).unwrap();
        assert_eq!(check(), Ok(()));
        assert_eq!(fs::read_to_string(root.join(".env")).unwrap(), env);
        assert!(!root.join(CHECK).exists());

        // Another file in the deployment is not the one that would be checked in its place.
        let whole = root.join("config/old.toml");
        for named in ["config/old.toml", whole.to_str().unwrap()] {
            fs::write(root.join(".env"), env.replace(MODELS, named)).unwrap();
            assert!(check().unwrap_err().contains("旧路径"), "{named}");
        }
        let same = env.replace(MODELS, root.join(MODELS).to_str().unwrap());
        fs::write(root.join(".env"), same).unwrap();
        assert_eq!(check(), Ok(()));
        for (more, wanted) in [
            (
                "VISION_ENABLED=true\nVISION_BASE_URL=https://eye.example\nVISION_MODEL=\n",
                "Vision 本地验证失败，缺少：VISION_MODEL",
            ),
            (
                "COMPOSE_PROFILES=snowluma\nSNOWLUMA_IMAGE=own\nSNOWLUMA_VNC_PASSWORD=long-enough\nSNOWLUMA_WEBUI_HOST_PORT=70000\n",
                "SNOWLUMA_WEBUI_HOST_PORT 必须是 1 到 65535 之间的端口",
            ),
        ] {
            fs::write(root.join(".env"), format!("{env}{more}")).unwrap();
            assert_eq!(check(), Err(wanted.to_owned()));
        }
        fs::write(root.join(".env"), &env).unwrap();
        // Upstream: test_validation_reads_only_the_selected_soul_and_allows_empty_text.
        fs::write(root.join(SOUL), "").unwrap();
        assert_eq!(check(), Ok(()));
        fs::remove_file(root.join(SOUL)).unwrap();
        assert!(check().unwrap_err().contains(SOUL));
        fs::write(root.join(SOUL), "persona").unwrap();
        fs::remove_file(root.join(MODELS)).unwrap();
        assert!(check().unwrap_err().contains(MODELS));
        fs::write(root.join("config/model_profiles.toml"), "").unwrap();
        assert!(
            check()
                .unwrap_err()
                .starts_with("发现旧 config/model_profiles.toml")
        );
    }

    #[test]
    fn a_saved_key_and_a_named_setting_count_before_what_is_written_beside_them() {
        let models = "[profiles.main]\nprotocol=\"responses\"\nprovider=\"openai\"\nbase_url=\"https://a/v1\"\nmodel=\"m\"\nmodel_env=\"LLM_MODEL\"\napi_key_env=\"KEY\"\n[routes]\nchat_agent=\"main\"\n";
        let mut values = Values::default();
        values.set("KEY", "environment");
        values.set("LLM_MODEL", "named");
        let found = agent(models.as_bytes(), None, &values).unwrap();
        assert_eq!(
            found,
            json!({"protocol":"responses","provider":"openai","base_url":"https://a/v1",
                "model":"named","api_key":"environment"})
        );
        let saved = br#"{"version":1,"keys":{"KEY":"saved"}}"#;
        let found = agent(models.as_bytes(), Some(saved), &values).unwrap();
        assert_eq!(found["api_key"], "saved");
    }

    #[test]
    fn an_auxiliary_model_gets_the_background_tasks_and_changes_nothing_else() {
        let answers =
            Answers::given("gemini", "gemini", "https://api.example/v1", "k", "m").unwrap();
        let read = |auxiliary| -> Value { toml::from_str(&answers.models(auxiliary)).unwrap() };
        let (plain, both) = (read(false), read(true));
        assert!(plain["profiles"].get("background_tasks").is_none());
        assert_eq!(
            both["profiles"]["primary_agent"],
            plain["profiles"]["primary_agent"]
        );
        let added = &both["profiles"]["background_tasks"];
        assert_eq!(added["protocol"], "gemini");
        assert_eq!(added["api_key_env"], "LLM_FLASH_API_KEY");
        for task in ROUTES {
            assert_eq!(plain["routes"][task], "primary_agent");
            let wanted = if AUXILIARY.contains(&task) {
                "background_tasks"
            } else {
                "primary_agent"
            };
            assert_eq!(both["routes"][task], wanted, "{task}");
        }
    }

    #[test]
    fn a_first_installation_writes_what_the_host_reads_and_a_second_changes_nothing() {
        let work = bundle();
        let root = work.path();
        let result = configure(root, &body("https://api.example/v1", "local-test-model")).unwrap();
        assert_eq!(
            result,
            json!({"configured":true,"version":RELEASE,"connection_check":null})
        );
        let values = Document::load(root).unwrap().values();
        assert_eq!(values.get("LLM_API_KEY"), KEY);
        assert_eq!(values.get("LLM_MODEL"), "local-test-model");
        assert_eq!(values.get("AUTOMATION_ENABLED"), "true");
        assert_eq!(values.get("CONTROL_OPERATORS_FILE"), OPERATORS);
        assert!(values.get(TOKEN).len() >= 32);
        assert_eq!(values.get("SOUL_FILE"), SOUL);
        assert!(!root.join(COPY).exists());

        let models = table(&root.join(MODELS));
        assert_eq!(models["routes"].as_table().unwrap().len(), ROUTES.len());
        assert_eq!(
            models["profiles"]["primary_agent"]["api_key_env"].as_str(),
            Some("LLM_API_KEY")
        );
        let policy = table(&root.join(OPERATORS));
        assert_eq!(policy["operators"][0]["token_env"].as_str(), Some(TOKEN));
        let host = table(&root.join("data/yuki.toml"));
        assert_eq!(
            host["model_profiles_file"].as_str(),
            Some("../webui-config/model_profiles.toml")
        );
        assert_eq!(
            host["operator_registry_file"].as_str(),
            Some("../config/control-operators.toml")
        );
        assert_eq!(host["main"]["name"].as_str(), Some("Yuki"));
        let saved = files(root);
        for (name, content) in &saved {
            let text = String::from_utf8_lossy(content);
            let private = text.contains(KEY) || text.contains(values.get(TOKEN));
            assert_eq!(private, name == ".env", "{name}");
        }
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            for (name, mode) in [
                (".env", 0o600),
                (MODELS, 0o600),
                (OPERATORS, 0o644),
                ("character/SOUL.md", 0o640),
            ] {
                let found = fs::metadata(root.join(name)).unwrap().permissions().mode();
                assert_eq!(found & 0o777, mode, "{name}");
            }
        }

        let again = configure(root, &body("https://api.example/v1", "must-not-replace")).unwrap();
        assert_eq!(again["preserved"], true);
        assert_eq!(files(root), saved);
    }

    // Upstream: test_desktop_setup_resumes_interrupted_first_commit.
    #[test]
    fn an_interrupted_installation_is_finished_with_the_files_it_left() {
        let work = bundle();
        let root = work.path();
        let answers = body("https://api.example/v1", "first");
        configure(root, &answers).unwrap();
        let before = files(root);
        fs::remove_file(root.join(".env")).unwrap();
        fs::write(root.join(SOUL), "edited").unwrap();
        configure(root, &answers).unwrap();
        for (name, content) in before {
            let now = fs::read(root.join(&name)).unwrap();
            match name.as_str() {
                ".env" => assert!(!now.is_empty()),
                SOUL => assert_eq!(now, b"edited"),
                _ => assert_eq!(now, content, "{name}"),
            }
        }
    }

    #[test]
    fn a_file_that_contradicts_the_answers_stops_the_installation() {
        let work = bundle();
        let root = work.path();
        let answers = body("https://api.example/v1", "first");
        configure(root, &answers).unwrap();
        fs::remove_file(root.join(".env")).unwrap();
        let keyless = answers.replace(KEY, "");
        let other = answers.replace("chat_completions", "gemini");
        for input in [&keyless, &other] {
            let error = configure(root, input).unwrap_err().to_string();
            assert!(error.contains(MODELS) && !error.contains(KEY), "{error}");
            assert!(!root.join(".env").exists());
        }
        let host = fs::read_to_string(root.join("data/yuki.toml")).unwrap();
        let elsewhere = host.replace("model_profiles.toml\"", "other.toml\"");
        assert_ne!(elsewhere, host);
        fs::write(root.join("data/yuki.toml"), elsewhere).unwrap();
        let error = configure(root, &answers).unwrap_err().to_string();
        assert!(error.contains("data/yuki.toml"), "{error}");
        fs::write(root.join("data/yuki.toml"), host).unwrap();
        configure(root, &answers).unwrap();
    }

    #[test]
    fn a_saved_key_that_would_win_over_the_answer_stops_the_installation() {
        let work = bundle();
        let root = work.path();
        let answers = body("https://api.example/v1", "m");
        fs::create_dir(root.join("webui-config")).unwrap();
        let secrets = root.join(SECRETS);
        let old = "{\"version\":1,\"keys\":{\"LLM_API_KEY\":\"earlier-canary\"}}";
        add(&secrets, old.as_bytes(), 0o600, None).unwrap();
        let error = configure(root, &answers).unwrap_err().to_string();
        assert!(
            error.contains(SECRETS) && error.contains("api_key"),
            "{error}"
        );
        assert!(!error.contains("canary") && !error.contains(KEY), "{error}");
        assert_eq!(fs::read_to_string(&secrets).unwrap(), old);
        for name in [".env", MODELS, "data", CHECK] {
            assert!(!root.join(name).exists(), "{name}");
        }
        fs::remove_file(&secrets).unwrap();
        add(
            &secrets,
            old.replace("earlier-canary", KEY).as_bytes(),
            0o600,
            None,
        )
        .unwrap();
        configure(root, &answers).unwrap();
        assert!(!root.join(CHECK).exists());
    }

    #[test]
    fn nothing_is_written_unless_the_core_has_checked_the_files() {
        let work = bundle();
        let root = work.path();
        let answers = body("https://api.example/v1", "m");
        let absent = |_: &Path, _: &Values, _: &Value| -> io::Result<Value> {
            Err(io::ErrorKind::NotFound.into())
        };
        let unclear = |_: &Path, _: &Values, _: &Value| -> io::Result<Value> {
            Ok(json!({"file":KEY,"field":"a b"}))
        };
        for verify in [&absent as &Verify, &unclear] {
            let error = super::configure(root, &answers, &|_| Value::Null, verify)
                .unwrap_err()
                .to_string();
            assert!(!error.contains(KEY) && !error.contains("a b"), "{error}");
            for name in [".env", MODELS, "data", CHECK] {
                assert!(!root.join(name).exists(), "{name}");
            }
        }
    }

    #[test]
    fn a_file_that_changes_after_the_check_is_kept_and_does_not_take_effect() {
        for (name, there) in [(MODELS, true), (MODELS, false), (SECRETS, false)] {
            let work = bundle();
            let root = work.path();
            let answers = body("https://api.example/v1", "m");
            if there {
                configure(root, &answers).unwrap();
                fs::remove_file(root.join(".env")).unwrap();
            }
            let raced = |stage: &Path, values: &Values, connection: &Value| {
                let report = core(stage, values, connection);
                let path = root.join(name);
                fs::create_dir_all(path.parent().unwrap()).unwrap();
                let _ = fs::remove_file(&path);
                add(&path, b"theirs = 1\n", 0o600, None).unwrap();
                report
            };
            let error = super::configure(root, &answers, &|_| Value::Null, &raced)
                .unwrap_err()
                .to_string();
            assert!(error.contains(name), "{error}");
            assert_eq!(fs::read(root.join(name)).unwrap(), b"theirs = 1\n");
            assert!(!root.join(".env").exists());
        }
    }

    #[test]
    fn only_a_directory_with_the_marker_is_removed() {
        let work = bundle();
        let root = work.path();
        let answers = body("https://api.example/v1", "m");
        let place = root.join(CHECK);
        fs::create_dir(&place).unwrap();
        fs::write(place.join("notes"), "someone else's").unwrap();
        let error = configure(root, &answers).unwrap_err().to_string();
        assert!(error.contains(CHECK), "{error}");
        assert_eq!(fs::read(place.join("notes")).unwrap(), b"someone else's");
        assert!(!root.join(".env").exists());
        fs::remove_dir_all(&place).unwrap();

        // What a killed run left is removed: a full directory, and one with half a marker.
        std::mem::forget(Stage::new(root, &["data/copy".into()]).unwrap());
        fs::create_dir(place.join("data")).unwrap();
        fs::write(place.join("data/copy"), KEY).unwrap();
        configure(root, &answers).unwrap();
        assert!(!place.exists());
        fs::create_dir(&place).unwrap();
        fs::write(place.join(MARKER), "{").unwrap();
        fs::remove_file(root.join(".env")).unwrap();
        configure(root, &answers).unwrap();
        assert!(!place.exists());
        // One that did not have its name yet.
        let half = root.join(format!("{CHECK}-{}", uuid4().unwrap()));
        fs::create_dir(&half).unwrap();
        fs::write(half.join(".yuki-setup-abc"), "{").unwrap();
        fs::remove_file(root.join(".env")).unwrap();
        configure(root, &answers).unwrap();
        assert!(!place.exists() && !half.exists());

        // A file that only has the marker's name, and one put beside this program's own, are somebody else's.
        fs::remove_file(root.join(".env")).unwrap();
        fs::create_dir(&place).unwrap();
        fs::write(place.join(MARKER), "{\"mine\":1}").unwrap();
        assert!(configure(root, &answers).is_err());
        assert_eq!(fs::read(place.join(MARKER)).unwrap(), b"{\"mine\":1}");
        fs::remove_dir_all(&place).unwrap();
        std::mem::forget(Stage::new(root, &["data/copy".into()]).unwrap());
        fs::create_dir(place.join("data")).unwrap();
        for name in ["data/copy", "data/theirs"] {
            fs::write(place.join(name), KEY).unwrap();
        }
        assert!(configure(root, &answers).is_err());
        assert!(place.join("data/copy").exists() && place.join("data/theirs").exists());
        assert!(place.join(MARKER).exists() && !root.join(".env").exists());
    }

    #[test]
    fn the_model_file_a_start_would_use_is_the_one_that_is_checked() {
        let work = bundle();
        let root = work.path();
        let answers = body("https://api.example/v1", "m");
        configure(root, &answers).unwrap();
        fs::remove_file(root.join(".env")).unwrap();
        // An upgrade left its own file, with another provider's address, and yuki.toml as a start writes it.
        let theirs = fs::read_to_string(root.join(MODELS)).unwrap();
        let theirs = theirs.replace(
            "base_url_env = \"LLM_BASE_URL\"",
            "base_url = \"https://other\"",
        );
        fs::create_dir(root.join("webui-config/yuki-core")).unwrap();
        add(&root.join(CONVERTED), theirs.as_bytes(), 0o600, None).unwrap();
        add(&root.join(CONVERTED_SECRETS), b"{}", 0o600, None).unwrap();
        let host = fs::read_to_string(root.join(SETTINGS)).unwrap();
        fs::write(
            root.join(SETTINGS),
            host.replace("../webui-config/", "/app/webui-config/yuki-core/"),
        )
        .unwrap();
        let verify = |stage: &Path, values: &Values, _: &Value| -> io::Result<Value> {
            assert_eq!(values.get("MODEL_PROFILES_FILE"), CONVERTED);
            assert_eq!(fs::read(stage.join(CONVERTED))?, theirs.as_bytes());
            assert_eq!(fs::read(stage.join(CONVERTED_SECRETS))?, b"{}");
            assert!(!stage.join(MODELS).exists());
            let named = table(&stage.join(SETTINGS));
            assert_eq!(
                named["model_profiles_file"].as_str(),
                Some("../webui-config/yuki-core/model_profiles.toml")
            );
            Ok(json!({"ok":false,"file":"models","field":"base_url"}))
        };
        let error = super::configure(root, &answers, &|_| Value::Null, &verify);
        let error = error.unwrap_err().to_string();
        assert!(error.contains(CONVERTED), "{error}");
        assert!(!root.join(".env").exists());
    }

    #[test]
    fn the_core_checks_what_the_written_settings_expand_to() {
        let work = bundle();
        let root = work.path();
        let template = "LLM_MODEL=old\nLLM_BASE_URL=https://a.test/${LLM_MODEL}\nDEFAULT_TIMEZONE=${LLM_MODEL}/x\n";
        fs::write(root.join(".env.example"), template).unwrap();
        let verify = |stage: &Path, values: &Values, connection: &Value| {
            assert_eq!(values.get("LLM_BASE_URL"), "https://a.test/old");
            assert_eq!(values.get("DEFAULT_TIMEZONE"), "new/x");
            core(stage, values, connection)
        };
        let answers = body("https://a.test/old", "new");
        super::configure(root, &answers, &|_| Value::Null, &verify).unwrap();
        let written = Document::load(root).unwrap().values();
        assert_eq!(written.get("LLM_BASE_URL"), "https://a.test/old");
        let host = table(&root.join(SETTINGS));
        assert_eq!(host["main"]["timezone"].as_str(), Some("new/x"));
    }

    #[cfg(unix)]
    #[test]
    fn a_file_with_a_second_name_is_refused_as_the_host_refuses_it() {
        for name in [MODELS, OPERATORS] {
            let work = bundle();
            let root = work.path();
            let answers = body("https://api.example/v1", "m");
            configure(root, &answers).unwrap();
            fs::remove_file(root.join(".env")).unwrap();
            let second = root.join("second");
            fs::hard_link(root.join(name), &second).unwrap();
            let error = configure(root, &answers).unwrap_err().to_string();
            assert!(error.contains(name) && error.contains("硬链接"), "{error}");
            assert!(!root.join(".env").exists());
            fs::remove_file(second).unwrap();
            configure(root, &answers).unwrap();
        }
    }

    #[test]
    fn two_different_personas_are_both_kept_and_reported() {
        let work = bundle();
        let root = work.path();
        for (name, text) in [(SOUL, "deployed"), (COPY, "from the Host")] {
            fs::create_dir_all(root.join(name).parent().unwrap()).unwrap();
            fs::write(root.join(name), text).unwrap();
        }
        let result = configure(root, &body("https://api.example/v1", "m")).unwrap();
        assert_eq!(result["different_persona_kept"], COPY);
        assert_eq!(fs::read(root.join(SOUL)).unwrap(), b"deployed");
        assert_eq!(fs::read(root.join(COPY)).unwrap(), b"from the Host");

        // A copy alone is the persona, not the bundled one.
        fs::remove_file(root.join(".env")).unwrap();
        fs::remove_file(root.join(SOUL)).unwrap();
        let result = configure(root, &body("https://api.example/v1", "m")).unwrap();
        assert!(result.get("different_persona_kept").is_none());
        assert_eq!(fs::read(root.join(SOUL)).unwrap(), b"from the Host");
    }

    #[test]
    fn the_chosen_model_is_tried_once_when_its_file_is_new() {
        let work = bundle();
        let root = work.path();
        let asked = std::cell::RefCell::new(Vec::new());
        let check = |connection: &Value| {
            assert!(root.join(".env").is_file());
            asked.borrow_mut().push(connection.clone());
            json!({"answered":false,"error":"LLMAuthenticationError"})
        };
        let answers = body("https://api.example/v1", "m");
        assert!(super::configure(root, "{}", &check, &core).is_err());
        let result = super::configure(root, &answers, &check, &core).unwrap();
        assert_eq!(result["configured"], true);
        assert_eq!(
            result["connection_check"]["error"],
            "LLMAuthenticationError"
        );
        assert_eq!(
            *asked.borrow(),
            [
                json!({"protocol":"chat_completions","provider":"openai_compatible",
                "base_url":"https://api.example/v1","api_key":KEY,"model":"m"})
            ]
        );
        // Neither a finished nor an interrupted installation pays for a second one.
        super::configure(root, &answers, &check, &core).unwrap();
        fs::remove_file(root.join(".env")).unwrap();
        super::configure(root, &answers, &check, &core).unwrap();
        assert_eq!(asked.borrow().len(), 1);
        assert!(super::configure(root, "{}", &check, &core).is_err());
    }

    #[test]
    fn refused_answers_write_nothing_and_are_not_repeated() {
        let work = bundle();
        let good = body("https://api.example/v1", "m");
        for input in [
            String::new(),
            good.replace("\"model\"", "\"modle\""),
            good.replace("chat_completions", KEY),
            body("https://user:isolated-local-test@api.example/v1", "m"),
            body("https://api.example/v1?key=isolated-local-test", "m"),
            body("https:///v1", "m"),
            body("https://api.example:port/v1", "m"),
            body("https://api.example/v1", "replace-with-model-name"),
        ] {
            let error = configure(work.path(), &input).unwrap_err().to_string();
            assert!(!error.contains(KEY), "{error}");
            assert!(!work.path().join(".env").exists() && !work.path().join("data").exists());
        }
        for base in [
            "https://api.example",
            "http://127.0.0.1:1234/v1",
            "http://[::1]:1/v1",
            "http://host.docker.internal:12345/v1",
            "http://localhost:1234/v1",
        ] {
            check_endpoint(base).unwrap();
        }
    }

    #[test]
    fn the_model_file_names_provider_and_only_capabilities_the_host_knows() {
        for (protocol, provider, expected) in [
            ("chat_completions", None, "openai_compatible"),
            ("anthropic_messages", None, "anthropic"),
            ("gemini", None, "gemini"),
            ("responses", Some("deepseek"), "deepseek"),
        ] {
            let input = json!({"protocol":protocol,"provider":provider,"base_url":"https://a.example",
                "model":"m","capabilities":["image_input","tools","video_input"]});
            let answers = Answers::read(&input.to_string()).unwrap();
            let models: toml::Table = toml::from_str(&answers.models(false)).unwrap();
            let profile = &models["profiles"]["primary_agent"];
            assert_eq!(profile["provider"].as_str(), Some(expected));
            assert_eq!(profile["protocol"].as_str(), Some(protocol));
            assert_eq!(profile["api_key_env"].as_str(), Some(""));
            assert_eq!(profile["capabilities"].as_array().unwrap().len(), 2);
        }
    }

    #[test]
    fn identifiers_are_version_four() {
        let id = uuid4().unwrap();
        assert_eq!((id.len(), &id[14..15]), (36, "4"));
        assert!(matches!(&id[19..20], "8" | "9" | "a" | "b"));
        assert_ne!(id, uuid4().unwrap());
    }
}
