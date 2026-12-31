//! `desktop-configure`: the first installation, from the one JSON object install.sh and Yuki
//! Desktop send on stdin. Everything is checked before the first write. A file that exists is
//! kept, and .env is written last, so an interrupted installation is finished by the same call.
//!
//! The Host reads data/yuki.toml, webui-config/model_profiles.toml, config/control-operators.toml
//! and the persona SOUL_FILE names, character/SOUL.md. .env keeps upstream's shape for Compose and
//! the deployment scripts.
use super::{
    RELEASE, add,
    environment::{Document, Values},
};
use crate::Error;
use serde::Deserialize;
use serde_json::{Value, json};
use std::{fs, io, path::Path};

const OPERATORS: &str = "config/control-operators.toml";
const MODELS: &str = "webui-config/model_profiles.toml";
/// The one persona file.
const SOUL: &str = "character/SOUL.md";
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
struct Answers {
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

fn random<const N: usize>() -> Result<[u8; N], Error> {
    let mut bytes = [0; N];
    getrandom::fill(&mut bytes).map_err(|_| "no system randomness")?;
    Ok(bytes)
}

fn hex(bytes: &[u8]) -> String {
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

    fn models(&self) -> String {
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
        let routes: String = ROUTES
            .iter()
            .map(|task| format!("{task} = \"primary_agent\"\n"))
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
fn host_settings(values: &Values) -> Result<String, Error> {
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
        "model_profiles_file":from_data(MODELS),
        "operator_registry_file":from_data(values.get("CONTROL_OPERATORS_FILE").trim()),
        "memory":{"mode":"lexical-only"},"main":profile("chat_agent"),
        "extraction":{"mode":"function_tool","profile":profile("memory_extraction")}});
    let settings = toml::Value::try_from(settings)?;
    Ok(format!(
        "# Generated by yuki setup. Models are in ../{MODELS}.\n{}",
        toml::to_string(&settings)?
    ))
}

/// A file an earlier run or the user left decides what the Host does. One that says something else
/// than these answers would win over them in silence, so the installation stops and names it.
fn agrees(root: &Path, name: &str, wanted: &str, keys: &[&[&str]]) -> Result<bool, Error> {
    let path = root.join(name);
    if !exists(&path)? {
        return Ok(false);
    }
    // The parser's message may quote a value.
    let found: toml::Value = fs::read_to_string(&path)
        .ok()
        .and_then(|text| toml::from_str(&text).ok())
        .ok_or_else(|| format!("已有的 {name} 无法读取；未做任何修改"))?;
    let wanted: toml::Value = toml::from_str(wanted)?;
    let at = |document: &toml::Value, keys: &[&str]| {
        keys.iter()
            .try_fold(document.clone(), |value, key| value.get(*key).cloned())
    };
    for keys in keys {
        if at(&found, keys) != at(&wanted, keys) {
            return Err(format!(
                "已有的 {name} 与这次的答案不一致（{}）；未做任何修改。用原来的答案重跑，或移走这个文件",
                keys.join(".")
            )
            .into());
        }
    }
    Ok(true)
}

/// `check` sends one text request to the model chosen here and gives upstream's report of it.
pub(super) fn configure(
    root: &Path,
    input: &str,
    check: &dyn Fn(&Value) -> Value,
) -> Result<Value, Error> {
    let answers = Answers::read(input)?;
    if root.join(".env").is_file() {
        return Ok(json!({"configured":true,"version":RELEASE,"preserved":true}));
    }
    let document = Document::load(root)?;
    let mut values = document.values();
    for (name, value) in [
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
    ] {
        values.set(name, value);
    }
    let policy = operator(root, &mut values)?;
    let character = root.join(SOUL);
    let copy = root.join(COPY);
    // The persona is one file. Its content comes from the first of these that is there.
    let source = [character.clone(), copy.clone(), root.join("config/SOUL.md")]
        .into_iter()
        .find(|path| path.is_file())
        .ok_or("部署目录缺少 config/SOUL.md")?;
    let soul = fs::read(source).map_err(|_| "SOUL.md 无法读取")?;
    let models = answers.models();
    let settings = host_settings(&values)?;
    let profile = |field| ["profiles", "primary_agent", field];
    let known_models = agrees(
        root,
        MODELS,
        &models,
        &[
            &["routes", "chat_agent"],
            &profile("provider"),
            &profile("protocol"),
            &profile("base_url_env"),
            &profile("api_key_env"),
            &profile("model_env"),
        ],
    )?;
    agrees(
        root,
        "data/yuki.toml",
        &settings,
        &[&["model_profiles_file"], &["operator_registry_file"]],
    )?;

    for name in [
        "data",
        "character",
        "config",
        "webui-config",
        "workspace",
        "plugins",
    ] {
        fs::create_dir_all(root.join(name))?;
    }
    add(&character, &soul, 0o640, None)?;
    add(&root.join(MODELS), models.as_bytes(), 0o600, None)?;
    if let Some(policy) = policy {
        add(&root.join(OPERATORS), policy.as_bytes(), 0o644, None)?;
    }
    add(
        &root.join("data/yuki.toml"),
        settings.as_bytes(),
        0o600,
        None,
    )?;
    let env = document.merge(&values)?;
    if !add(&root.join(".env"), env.as_bytes(), 0o600, None)? {
        return Err(".env 刚被另一个程序写入，已保留；请重跑".into());
    }
    // As upstream: a model file that was there before is not tried.
    let connection = if known_models {
        Value::Null
    } else {
        check(
            &json!({"protocol":answers.protocol,"provider":answers.provider(),
            "base_url":answers.base_url,"api_key":answers.api_key,"model":answers.model.trim()}),
        )
    };
    let mut result = json!({"configured":true,"version":RELEASE,"connection_check":connection});
    if copy.is_file() && fs::read(&copy).ok() != fs::read(&character).ok() {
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

    fn configure(root: &Path, input: &str) -> Result<Value, Error> {
        super::configure(root, input, &|_| Value::Null)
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
        assert!(super::configure(root, "{}", &check).is_err());
        let result = super::configure(root, &answers, &check).unwrap();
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
        super::configure(root, &answers, &check).unwrap();
        fs::remove_file(root.join(".env")).unwrap();
        super::configure(root, &answers, &check).unwrap();
        assert_eq!(asked.borrow().len(), 1);
        assert!(super::configure(root, "{}", &check).is_err());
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
            let models: toml::Table = toml::from_str(&answers.models()).unwrap();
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
