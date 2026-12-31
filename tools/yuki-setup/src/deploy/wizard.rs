//! `yuki setup`: upstream's guided setup, page by page in its words and with its defaults. A first installation
//! goes through every page. A deployment that has its .env chooses which of its settings to change, and the
//! others stay as they are written. What is written is put together and checked by `desktop`; `change` writes it
//! to a deployment that is set up.
//!
//! It differs from the original in two places. Tavily is retired, so the web page does not offer it. And the one
//! text request to the main model is a question of its own: nothing is called by itself.
use super::{
    PRESETS, RELEASE, change,
    desktop::{self, Answers, Verify},
    environment::{Document, Values},
    lock, platforms, plugins, taken,
    terminal::{Stop, Terminal},
    unfinished,
};
use crate::Error;
use serde_json::Value;
use std::{
    collections::{BTreeMap, BTreeSet},
    path::Path,
};

const PAGES: [(Page, &str); 8] = [
    (Page::Basic, "基础配置与主模型"),
    (Page::Auxiliary, "辅助任务模型"),
    (Page::Embedding, "Embedding"),
    (Page::Web, "Web 搜索"),
    (Page::Vision, "Vision"),
    (Page::Plugin, "Plugin"),
    (Page::Automation, "Automation"),
    (Page::Gateway, "聊天平台"),
];
const PERSISTENT: [&str; 12] = [
    "data",
    "workspace",
    "social-transfer",
    "data/setup",
    "config",
    "character",
    "webui-config",
    "plugins",
    "snowluma-data",
    "snowluma-qq-config",
    "snowluma-qq-data",
    "snowluma-extra-accounts",
];
const ZONES: &str = "/usr/share/zoneinfo";

#[derive(Clone, Copy, PartialEq)]
enum Page {
    Basic,
    Auxiliary,
    Embedding,
    Web,
    Vision,
    Plugin,
    Automation,
    Gateway,
}

/// The deployment, and what of yuki-core the setup needs: a check of the files and, once the person agreed, one
/// text request.
pub(super) struct Place<'a> {
    pub(super) root: &'a Path,
    pub(super) check: &'a dyn Fn(&Value) -> Value,
    pub(super) verify: &'a Verify<'a>,
    /// The plugins as the running Host has them.
    pub(super) plugins: &'a dyn Fn() -> Result<plugins::States, Error>,
}

/// The main model of a deployment that is set up.
#[derive(Clone)]
struct Saved {
    model: String,
    key: bool,
}

const PLUGIN_SWITCH: &str = "PLUGIN_SYSTEM_ENABLED";

/// The answers so far. Nothing of them is written before the last page.
#[derive(Clone)]
struct Draft {
    values: Values,
    decided: BTreeSet<&'static str>,
    protocol: String,
    auxiliary: bool,
    plugins: Option<plugins::Choice>,
    platforms: BTreeMap<&'static str, platforms::Change>,
    /// None for a first installation.
    saved: Option<Saved>,
    /// Whether an existing model file is to search with its own model.
    search: bool,
    /// Whether the model file that a first installation found has an auxiliary model.
    kept: Option<bool>,
    /// Whether the main model of a deployment that is set up can search.
    searches: bool,
    /// What the model file itself switches on or off, whatever the settings say.
    own_search: Option<bool>,
    own_vision: Option<bool>,
    /// Whether added plugins run where the settings do not say; None where that is not known.
    runs_plugins: Option<bool>,
}

fn configured(value: &str) -> &str {
    let value = value.trim();
    if value.to_lowercase().starts_with("replace-with-") {
        ""
    } else {
        value
    }
}

fn truth(value: &str) -> bool {
    ["1", "true", "yes", "on"].contains(&value.trim().to_lowercase().as_str())
}

fn state(on: bool) -> &'static str {
    if on { "开启" } else { "关闭" }
}

impl Draft {
    fn new(values: Values) -> Self {
        Self {
            values,
            decided: BTreeSet::new(),
            protocol: "chat_completions".into(),
            auxiliary: false,
            plugins: None,
            platforms: BTreeMap::new(),
            saved: None,
            search: false,
            kept: None,
            searches: true,
            own_search: None,
            own_vision: None,
            runs_plugins: Some(false),
        }
    }

    fn set(&mut self, name: &'static str, value: &str) {
        self.values.set(name, value);
        self.decided.insert(name);
    }

    fn switch(&mut self, name: &'static str, on: bool) {
        self.set(name, if on { "true" } else { "false" });
    }

    fn configured(&self, name: &str) -> String {
        configured(self.values.get(name)).to_owned()
    }

    /// Whether a search that is switched on finds an address.
    fn can_search(&self) -> bool {
        if self.saved.is_some() {
            return self.searches;
        }
        let value = |name| self.values.get(name);
        desktop::searchable(value("LLM_PROVIDER"), &self.protocol, value("LLM_BASE_URL"))
    }

    fn on(&self, name: &str, unset: bool) -> bool {
        match self.values.get(name) {
            "" => unset,
            value => truth(value),
        }
    }
}

fn absolute(label: &str, value: &str) -> Result<(), Stop> {
    if desktop::absolute(value) {
        Ok(())
    } else {
        Err(format!("{label} 必须是绝对 HTTP(S) 地址").into())
    }
}

fn secret(
    ui: &mut Terminal,
    draft: &mut Draft,
    label: &str,
    name: &'static str,
) -> Result<(), Stop> {
    let known = !draft.configured(name).is_empty();
    let value = ui.ask_secret(label, known)?;
    if value.is_empty() && !known {
        return Err(format!(
            "{label} 未填写。本地验证失败：启用此功能必须提供凭据；向导不会联网判断 API Key 是否真实有效"
        )
        .into());
    }
    if !value.is_empty() {
        draft.set(name, &value);
    }
    Ok(())
}

/// Upstream's list, each preset under a name that can also be typed.
fn presets() -> Result<Vec<(String, Value)>, Error> {
    let rows: Vec<Value> = serde_json::from_str(PRESETS)?;
    let mut named: Vec<(String, Value)> = Vec::new();
    for row in rows {
        let provider = row["provider"].as_str().unwrap_or_default().to_owned();
        let known = |name: &str| named.iter().any(|(known, _)| known == name);
        let mut name = provider.clone();
        if known(&name) {
            name = format!(
                "{provider}/{}",
                row["protocol"].as_str().unwrap_or_default()
            );
        }
        let mut number = 2;
        while known(&name) {
            name = format!("{provider}/{number}");
            number += 1;
        }
        named.push((name, row));
    }
    Ok(named)
}

fn basic(ui: &mut Terminal, draft: &mut Draft) -> Result<(), Stop> {
    if draft.saved.is_some() {
        ui.info("模型连接与任务路由请编辑模型配置文件，再通过 admin model apply 应用。");
        return Ok(());
    }
    let presets = presets()?;
    let text = |row: &Value, name: &str| row[name].as_str().unwrap_or_default().to_owned();
    let shown: Vec<String> = presets
        .iter()
        .map(|(_, row)| text(row, "display_name"))
        .collect();
    let choices: Vec<(&str, &str)> = presets
        .iter()
        .zip(&shown)
        .map(|((name, _), shown)| (name.as_str(), shown.as_str()))
        .collect();
    let existing = match draft.values.get("LLM_PROVIDER") {
        "" => "openai".to_owned(),
        value => value.to_owned(),
    };
    let default = if choices.iter().any(|(name, _)| *name == existing) {
        existing.as_str()
    } else {
        "openai"
    };
    // A sign-in with a ChatGPT plan would be one more choice of this list, and take the place of the address and
    // the key below.
    ui.info("ChatGPT 订阅的浏览器登录还不能在这里使用；请选择用 API Key 的服务。");
    let chosen = ui.choose("主模型服务", &choices, default)?;
    let row = &presets[chosen].1;
    let provider = text(row, "provider");
    draft.protocol = text(row, "protocol");
    draft.set("LLM_PROVIDER", &provider);
    ui.info("主模型需支持 Function Calling。新建配置时会声明主模型使用工具。");
    ui.info("写入前可以发一次可能计费的纯文字请求，须你同意。其他能力可在模型管理里配置。");
    let known = draft.configured("LLM_BASE_URL");
    let base = if !known.is_empty() && existing == provider {
        known
    } else {
        text(row, "default_base_url")
    };
    let base = ui.ask("主模型 Base URL", &base)?;
    draft.set("LLM_BASE_URL", &base);
    secret(ui, draft, "主模型 API Key", "LLM_API_KEY")?;
    let model = ui.ask("主模型名称", &draft.configured("LLM_MODEL"))?;
    draft.set("LLM_MODEL", &model);
    let missing: Vec<&str> = ["LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL"]
        .into_iter()
        .filter(|name| draft.configured(name).is_empty())
        .collect();
    if !missing.is_empty() {
        return Err(format!("基础配置不完整：{}", missing.join(", ")).into());
    }
    absolute("主模型 Base URL", &base)?;
    answers(draft).map(|_| ())
}

fn answers(draft: &Draft) -> Result<Answers, Stop> {
    let value = |name| draft.values.get(name);
    Answers::given(
        &draft.protocol,
        value("LLM_PROVIDER"),
        value("LLM_BASE_URL"),
        value("LLM_API_KEY"),
        value("LLM_MODEL"),
    )
    .map_err(Stop::from)
}

fn auxiliary(ui: &mut Terminal, draft: &mut Draft) -> Result<(), Stop> {
    ui.info("辅助任务模型沿用主模型协议，用于自省和 Dream，需要能用文本返回 JSON。");
    let wanted = ui.confirm("启用辅助任务模型？", draft.auxiliary)?;
    if let Some(kept) = draft.kept.filter(|kept| *kept != wanted) {
        return Err(format!(
            "已有的模型配置文件会保留，它的辅助任务模型是{}的；请照它选择，或退出后移走这个文件",
            state(kept)
        )
        .into());
    }
    draft.auxiliary = wanted;
    if !draft.auxiliary {
        return Ok(());
    }
    if ui.confirm("复用主模型 Base URL 和 API Key？", true)? {
        for (name, main) in [
            ("LLM_FLASH_BASE_URL", "LLM_BASE_URL"),
            ("LLM_FLASH_API_KEY", "LLM_API_KEY"),
        ] {
            let value = draft.values.get(main).to_owned();
            draft.set(name, &value);
        }
    } else {
        let base = ui.ask("Flash Base URL", &draft.configured("LLM_FLASH_BASE_URL"))?;
        draft.set("LLM_FLASH_BASE_URL", &base);
        secret(ui, draft, "Flash API Key", "LLM_FLASH_API_KEY")?;
    }
    let model = ui.ask("辅助任务模型名", &draft.configured("LLM_FLASH_MODEL"))?;
    draft.set("LLM_FLASH_MODEL", &model);
    absolute("Flash Base URL", draft.values.get("LLM_FLASH_BASE_URL"))
}

fn embedding(ui: &mut Terminal, draft: &mut Draft) -> Result<(), Stop> {
    ui.info("配置 Embedding 后可以按意思检索记忆。");
    ui.info("跳过时按文字检索，夜间整理和人物画像照常。");
    // The template's switch is on without a key; only a saved deployment chose it.
    let saved = draft.saved.is_some() && draft.on("MEMORY_EMBEDDING_ENABLED", false);
    let enabled = ui.confirm("单独配置 Embedding？", saved)?;
    draft.switch("MEMORY_EMBEDDING_ENABLED", enabled);
    if !enabled {
        return Ok(());
    }
    for (label, name, usual) in [
        (
            "Embedding Base URL",
            "MEMORY_EMBEDDING_BASE_URL",
            "https://dashscope.aliyuncs.com/api/v1",
        ),
        (
            "Embedding 模型",
            "MEMORY_EMBEDDING_MODEL",
            "qwen3.7-text-embedding",
        ),
    ] {
        let known = draft.configured(name);
        let value = ui.ask(label, if known.is_empty() { usual } else { &known })?;
        draft.set(name, &value);
    }
    secret(ui, draft, "Embedding API Key", "MEMORY_EMBEDDING_API_KEY")?;
    absolute(
        "Embedding Base URL",
        draft.values.get("MEMORY_EMBEDDING_BASE_URL"),
    )
}

const OWN: &str = "它优先于这里的选择；请用 yuki admin model 修改。";
const NO_SEARCH: &str =
    "主模型的服务没有可用的搜索接口，开启后也不能搜索；可在模型管理里另外指定搜索连接。";

fn web(ui: &mut Terminal, draft: &mut Draft) -> Result<(), Stop> {
    if draft.own_search.is_some() {
        ui.info(&format!("模型配置文件里有自己的 [search]，{OWN}"));
        return Ok(());
    }
    ui.info("读网页由 Yuki 自己完成；搜索沿用主模型的密钥另发请求。");
    let choices = [
        ("disabled", "关闭"),
        ("native", "模型搜索与网页读取（无需其他密钥）"),
    ];
    let current = match draft.values.get("WEB_MODE").to_lowercase().as_str() {
        "" if draft.on("WEB_ENABLED", true) => "native",
        "native" => "native",
        // Also what upstream falls back to for a mode it does not list, as Tavily's are here.
        _ => "disabled",
    };
    let mode = choices[ui.choose("Web 搜索方式", &choices, current)?].0;
    draft.set("WEB_MODE", mode);
    draft.switch("WEB_ENABLED", mode != "disabled");
    draft.search = mode == "native";
    if draft.search {
        draft.set("WEB_SEARCH_BACKEND", "model");
        if !draft.can_search() {
            ui.warning(NO_SEARCH);
        }
    }
    Ok(())
}

fn vision(ui: &mut Terminal, draft: &mut Draft) -> Result<(), Stop> {
    if draft.own_vision.is_some() {
        ui.info(&format!("模型配置文件里有自己的 [vision]，{OWN}"));
        return Ok(());
    }
    ui.info(
        "按模型配置中的 image_input 判断是否把图片交给主模型。独立识图可供插件和表情识别使用。",
    );
    let enabled = ui.confirm("单独配置 Vision？", draft.on("VISION_ENABLED", false))?;
    draft.switch("VISION_ENABLED", enabled);
    if !enabled {
        return Ok(());
    }
    let base = ui.ask("Vision Base URL", &draft.configured("VISION_BASE_URL"))?;
    draft.set("VISION_BASE_URL", &base);
    secret(ui, draft, "Vision API Key", "VISION_API_KEY")?;
    let model = ui.ask("Vision 模型名", &draft.configured("VISION_MODEL"))?;
    draft.set("VISION_MODEL", &model);
    absolute("Vision Base URL", &base)
}

/// What is known of the offered plugins. A choice that is not applied yet counts before what the Host has.
fn plugin_states(
    place: &Place,
    offers: &[plugins::Offer],
    saved: Option<&[u8]>,
) -> Result<plugins::States, Stop> {
    let chosen = plugins::chosen(saved)?;
    if offers.iter().all(|offer| chosen.contains_key(&offer.id)) {
        return Ok(chosen);
    }
    let mut states = (place.plugins)().map_err(|error| {
        format!(
            "无法读取当前插件批准状态；未执行任何插件状态变更（{error}）。插件状态由运行中的 Bot 给出：先启动它，再在 Bot 容器里运行向导"
        )
    })?;
    states.extend(chosen);
    Ok(states)
}

/// Whether a deployment that is set up runs added plugins where its settings do not say. A Host that ran some before
/// the switch was off by default goes on with them. None where the Host cannot be asked.
fn plugins_kept(place: &Place, draft: &Draft) -> Result<Option<bool>, Stop> {
    let offers = plugins::offered(place.root)?;
    if !draft.values.get(PLUGIN_SWITCH).trim().is_empty() || offers.is_empty() {
        return Ok(Some(false));
    }
    let runs = |states: plugins::States| {
        let on = |offer: &plugins::Offer| states.get(&offer.id).is_some_and(|state| state.enabled);
        offers.iter().any(on)
    };
    Ok((place.plugins)().ok().map(runs))
}

fn plugin(place: &Place, ui: &mut Terminal, draft: &mut Draft) -> Result<(), Stop> {
    ui.info("插件是本地可信代码；必须逐个查看权限并批准。");
    let offers = plugins::offered(place.root)?;
    if draft.runs_plugins.is_none() {
        ui.warning(
            ".env 没有写 PLUGIN_SYSTEM_ENABLED，也读不到 Bot 的插件状态；已有插件可能正在运行，选“否”会把它们关闭",
        );
    }
    let on = draft.on(PLUGIN_SWITCH, draft.runs_plugins.unwrap_or(false));
    let enabled = ui.confirm("启用 Plugin 系统？", on)?;
    draft.switch(PLUGIN_SWITCH, enabled);
    draft.runs_plugins = Some(enabled);
    let first = draft.saved.is_none();
    draft.plugins = None;
    let mut choice = plugins::Choice::from(change::now(place.root, plugins::PENDING)?);
    if !enabled {
        // The added plugins of a deployment that is set up are all switched off.
        if !first && !offers.is_empty() {
            for offer in offers {
                choice.decide(offer, false);
            }
            draft.plugins = Some(choice);
        }
        return Ok(());
    }
    let (valid, invalid) = plugins::found(place.root)?;
    for name in invalid {
        ui.warning(&format!("跳过无效插件目录：{name}"));
    }
    for manifest in &valid {
        if !offers.iter().any(|offer| offer.id == manifest.id) {
            ui.info(&format!(
                "Host 不会列出 plugins/{}：它只运行 data/yuki.toml 的 [[plugins]] 声明的插件",
                manifest.id
            ));
        }
    }
    if offers.is_empty() {
        ui.disabled("没有发现可批准的插件");
        return Ok(());
    }
    let states = if first {
        plugins::States::new()
    } else {
        plugin_states(place, &offers, choice.before.as_deref())?
    };
    for offer in offers {
        let state = states.get(&offer.id);
        let holds = state.is_some_and(|state| state.holds(&offer.permissions));
        let requested: Vec<&str> = offer.permissions.iter().map(String::as_str).collect();
        let permissions = if requested.is_empty() {
            "无额外权限".to_owned()
        } else {
            requested.join(", ")
        };
        let known = valid.iter().find(|manifest| manifest.id == offer.id);
        ui.line(&match known {
            Some(manifest) => format!(
                "插件：{} {} ({})",
                manifest.name, manifest.version, manifest.id
            ),
            None => format!("插件：{}", offer.id),
        });
        ui.line(&format!("  请求权限：{permissions}"));
        ui.line(if holds {
            "  当前状态：已批准并启用"
        } else {
            "  当前状态：关闭"
        });
        if !holds && state.is_some_and(|state| state.enabled) {
            ui.warning("插件权限或 Manifest 已变化；旧批准不会沿用，需重新批准。");
        }
        let choices = [
            ("keep", "保持当前状态"),
            ("enable", "批准当前权限并启用"),
            ("disable", "关闭"),
        ];
        let chosen = ui.choose("  本次处理", &choices, "keep")?;
        choice.decide(offer, chosen == 1 || chosen == 0 && holds);
    }
    draft.plugins = Some(choice);
    Ok(())
}

fn automation(ui: &mut Terminal, draft: &mut Draft) -> Result<(), Stop> {
    ui.info("Automation 支持提醒和周期任务，不会自动创建任务。");
    let enabled = ui.confirm("启用 Automation？", draft.on("AUTOMATION_ENABLED", true))?;
    draft.switch("AUTOMATION_ENABLED", enabled);
    if !enabled {
        return Ok(());
    }
    let known = match draft.values.get("DEFAULT_TIMEZONE") {
        "" => "Asia/Shanghai".to_owned(),
        value => value.to_owned(),
    };
    let zone = ui.ask("默认 IANA 时区", &known)?;
    // The core decides at the end. This names it on its own page where the zones are installed.
    let written = zone.split('/').all(|part| {
        !part.is_empty()
            && part
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b"_+-".contains(&b))
    });
    let zones = Path::new(ZONES);
    if !written || zones.is_dir() && !zones.join(&zone).is_file() {
        return Err("默认时区不是有效的 IANA 时区".into());
    }
    draft.set("DEFAULT_TIMEZONE", &zone);
    Ok(())
}

pub(super) fn profiles(values: &Values) -> BTreeSet<String> {
    let names = values.get("COMPOSE_PROFILES").split(',');
    names
        .map(|name| name.trim().to_lowercase())
        .filter(|name| !name.is_empty())
        .collect()
}

/// The profiles setup does not manage stay.
fn with_gateway(values: &Values, snowluma: bool) -> String {
    let mut names = profiles(values);
    names.remove("snowluma");
    names.remove("speech");
    let first = snowluma.then(|| "snowluma".to_owned());
    first.into_iter().chain(names).collect::<Vec<_>>().join(",")
}

/// What the bundled SnowLuma's containers need, checked before they are started with it.
pub(super) fn check_gateway(values: &Values) -> Result<(), Error> {
    let or = |name: &str, unset: &str| match values.get(name).trim() {
        "" => unset.to_owned(),
        value => value.to_owned(),
    };
    // Digits alone, as the original and the start script take it: the parser would accept a sign.
    let whole = |text: &str| {
        let digits = text.bytes().all(|byte| byte.is_ascii_digit());
        text.parse::<u64>().ok().filter(|_| digits)
    };
    for name in ["SNOWLUMA_IMAGE", "SNOWLUMA_VNC_PASSWORD"] {
        if configured(values.get(name)).is_empty() {
            return Err(format!("SnowLuma 模式必须配置 {name}").into());
        }
    }
    if values.get("SNOWLUMA_VNC_PASSWORD").trim().chars().count() < 8 {
        return Err("SNOWLUMA_VNC_PASSWORD 至少需要 8 个字符".into());
    }
    for name in ["SNOWLUMA_UID", "SNOWLUMA_GID"] {
        if whole(&or(name, "1000")).is_none_or(|id| id > 2_147_483_647) {
            return Err(format!("{name} 必须是有效的非负整数").into());
        }
    }
    if whole(&or("SNOWLUMA_WEBUI_HOST_PORT", "5099")).is_none_or(|p| !(1..=65535).contains(&p)) {
        return Err("SNOWLUMA_WEBUI_HOST_PORT 必须是 1 到 65535 之间的端口".into());
    }
    let mut homes = BTreeSet::new();
    let listed = values.get("SNOWLUMA_EXTRA_QQ_HOMES");
    for home in listed.split(|c: char| c.is_whitespace() || c == ',') {
        if home.is_empty() {
            continue;
        }
        if !homes.insert(home) {
            return Err("SNOWLUMA_EXTRA_QQ_HOMES 不能包含重复目录".into());
        }
        let below = home.strip_prefix("/app/qq-accounts/").unwrap_or_default();
        if below.trim_matches('/').is_empty() || below.split('/').any(|part| part == "..") {
            return Err("SnowLuma 额外 QQ HOME 必须位于 /app/qq-accounts 下".into());
        }
    }
    let limit = or("SNOWLUMA_MEMORY_LIMIT", "0");
    let digits = limit.strip_suffix(|c: char| "bBkKmMgG".contains(c));
    let digits = digits.unwrap_or(&limit);
    if digits.is_empty() || !digits.bytes().all(|b| b.is_ascii_digit()) {
        return Err("SNOWLUMA_MEMORY_LIMIT 必须是有效的 Docker 内存值（如 4g 或 0）".into());
    }
    for name in [
        "SNOWLUMA_MEMORY_SOFT_LIMIT_MIB",
        "SNOWLUMA_RESTART_QUIET_SECONDS",
        "SNOWLUMA_RESTART_COOLDOWN_SECONDS",
    ] {
        if whole(&or(name, "0")).is_none() {
            return Err(format!("{name} 必须是非负整数").into());
        }
    }
    let hours = or("SNOWLUMA_RESTART_INTERVAL_HOURS", "0").parse::<f64>();
    if !hours.is_ok_and(|hours| hours.is_finite() && hours >= 0.0) {
        return Err("SNOWLUMA_RESTART_INTERVAL_HOURS 必须是非负数字".into());
    }
    if whole(&or("SNOWLUMA_ONEBOT_RECONNECT_INTERVAL_MS", "5000")).is_none_or(|ms| ms < 1000) {
        return Err("SNOWLUMA_ONEBOT_RECONNECT_INTERVAL_MS 必须是 >= 1000 的整数".into());
    }
    Ok(())
}

fn gateway(root: &Path, ui: &mut Terminal, draft: &mut Draft) -> Result<(), Stop> {
    // The template's profile and image are nobody's choice.
    let saved = draft.saved.is_some();
    let used = saved && profiles(&draft.values).contains("snowluma");
    if ui.confirm("启用附带的 SnowLuma QQ Gateway（需自备镜像）？", used)? {
        ui.info("SnowLuma 上游已停止维护，Yuki 不提供镜像；请填写你自己能拉取的镜像。");
        let image = if saved {
            draft.configured("SNOWLUMA_IMAGE")
        } else {
            String::new()
        };
        let image = ui.ask("SnowLuma 镜像", &image)?;
        draft.set("COMPOSE_PROFILES", &with_gateway(&draft.values, true));
        draft.set("SNOWLUMA_IMAGE", &image);
        draft.set("SNOWLUMA_VNC_HOST", "snowluma");
        for name in ["ONEBOT_ACCESS_TOKEN", "SNOWLUMA_VNC_PASSWORD"] {
            if draft.configured(name).is_empty() {
                draft.set(name, &desktop::hex(&desktop::random::<32>()?));
            }
        }
        check_gateway(&draft.values)?;
        ui.info("SnowLuma 启动后，在 Yuki Desktop 的电脑窗口选择「QQ 登入」扫码登录。");
        ui.info("同一 QQ 已连接其他 Provider 时，新连接会被 Yuki 拒绝。");
    } else {
        draft.set("COMPOSE_PROFILES", &with_gateway(&draft.values, false));
        if draft.values.get("SNOWLUMA_VNC_HOST") == "snowluma" {
            draft.set("SNOWLUMA_VNC_HOST", "");
        }
    }
    draft.platforms = credentials(root, ui)?;
    Ok(())
}

/// A platform's credential: a new one, or `None` for the one that is saved.
fn credential(
    ui: &mut Terminal,
    saved: &platforms::Pair,
    label: &str,
    name: &'static str,
) -> Result<Option<(&'static str, String)>, Stop> {
    let value = ui.ask_secret(label, saved.has_key(name))?;
    if value.is_empty() && !saved.has_key(name) {
        return Err(format!("{label} 未填写").into());
    }
    Ok((!value.is_empty()).then_some((name, value)))
}

fn credentials(
    root: &Path,
    ui: &mut Terminal,
) -> Result<BTreeMap<&'static str, platforms::Change>, Stop> {
    let saved = platforms::Pair::load(root)?;
    let on = |settings, secret| platforms::Change {
        enabled: true,
        settings,
        secret,
    };
    let off = platforms::Change {
        enabled: false,
        settings: Vec::new(),
        secret: None,
    };
    let text = toml::Value::String;
    let mut changes = BTreeMap::new();
    ui.info(&format!(
        "以下平台凭据保存在 {}/platforms.toml 与私有 secrets 文件，不写入 .env。",
        saved.folder()
    ));
    ui.info("每项都可跳过，之后在 Yuki Desktop「设置 → 平台」填写。");
    if ui.confirm("启用 Telegram Bot？", saved.enabled("telegram"))? {
        let label = "Telegram Bot Token（BotFather 提供）";
        let token = credential(ui, &saved, label, "TELEGRAM_BOT_TOKEN")?;
        changes.insert("telegram", on(Vec::new(), token));
    } else if saved.enabled("telegram") {
        changes.insert("telegram", off.clone());
    }
    let choices = [
        ("skip", "跳过"),
        ("feishu", "飞书（open.feishu.cn）"),
        ("lark", "Lark（open.larksuite.com）"),
    ];
    let current = ["feishu", "lark"]
        .into_iter()
        .find(|name| saved.enabled(name));
    let selected = ui.choose(
        "飞书 / Lark 企业自建应用机器人：",
        &choices,
        current.unwrap_or("skip"),
    )?;
    for (place, platform, label, key) in [
        (1, "feishu", "飞书", "FEISHU_APP_SECRET"),
        (2, "lark", "Lark", "LARK_APP_SECRET"),
    ] {
        if place == selected {
            let app = ui.ask(&format!("{label} App ID"), saved.app_id(platform))?;
            let secret = credential(ui, &saved, &format!("{label} App Secret"), key)?;
            changes.insert(platform, on(vec![("app_id", text(app))], secret));
        } else if saved.enabled(platform) {
            changes.insert(platform, off.clone());
        }
    }
    if ui.confirm("启用 QQ 官方 Bot？", saved.enabled("qq_official"))? {
        let app = ui.ask("QQ 官方 Bot AppID", saved.app_id("qq_official"))?;
        let label = "QQ 官方 Bot AppSecret";
        let secret = credential(ui, &saved, label, "QQ_OFFICIAL_APP_SECRET")?;
        let sandbox = saved.flag("qq_official", "sandbox");
        let sandbox = ui.confirm("QQ 官方 Bot 使用沙箱环境？", sandbox)?;
        let settings = vec![
            ("app_id", text(app)),
            ("sandbox", toml::Value::Boolean(sandbox)),
        ];
        changes.insert("qq_official", on(settings, secret));
    } else if saved.enabled("qq_official") {
        changes.insert("qq_official", off);
    }
    Ok(changes)
}

/// As upstream names it where the setting is absent.
fn web_mode(draft: &Draft) -> &str {
    match draft.values.get("WEB_MODE") {
        "" => "disabled",
        mode => mode,
    }
}

/// Whether the Host searches by these settings, by its own rule: an old Tavily mode is off.
fn web_on(draft: &Draft) -> bool {
    match draft.values.get("WEB_MODE").trim().to_lowercase().as_str() {
        "" => draft.on("WEB_ENABLED", true),
        mode => ["native", "both"].contains(&mode),
    }
}

fn summary(ui: &mut Terminal, draft: &Draft) {
    let value = |name| match draft.values.get(name) {
        "" => "未配置",
        value => value,
    };
    let embedding = draft.on("MEMORY_EMBEDDING_ENABLED", false);
    let own_vision = draft.own_vision.is_some();
    let vision = draft
        .own_vision
        .unwrap_or(draft.on("VISION_ENABLED", false));
    let web = web_mode(draft);
    let web_on = draft.own_search.unwrap_or_else(|| web_on(draft));
    let (model, key) = match &draft.saved {
        Some(saved) => (saved.model.as_str(), saved.key),
        None => (value("LLM_MODEL"), true),
    };
    let automation = draft.on("AUTOMATION_ENABLED", true);
    ui.line("管理入口：operator CLI；超级管理员资格保存在 Person");
    ui.line(&format!("主模型协议：{}", draft.protocol));
    ui.line(&format!("主模型：{model}"));
    ui.line(if key {
        "主模型 API Key：已配置"
    } else {
        "主模型 API Key：未配置"
    });
    for (on, label, name) in [
        (draft.auxiliary, "辅助任务模型", "LLM_FLASH_MODEL"),
        (embedding, "Embedding", "MEMORY_EMBEDDING_MODEL"),
        (vision, "Vision", "VISION_MODEL"),
    ] {
        // The model file has its own.
        if on && !(own_vision && name == "VISION_MODEL") {
            let gap = if name == "LLM_FLASH_MODEL" {
                ""
            } else {
                " 模型"
            };
            ui.line(&format!("{label}{gap}：{}", value(name)));
            ui.line(&format!("{label} API Key：已配置"));
        }
    }
    for (name, on) in [
        ("Flash", draft.auxiliary),
        ("Embedding", embedding),
        ("Web", web_on && draft.can_search()),
        ("Vision", vision),
        (
            "Plugin",
            draft.on(PLUGIN_SWITCH, draft.runs_plugins.unwrap_or(false)),
        ),
        ("Automation", automation),
    ] {
        let text = format!("{name}：{}", state(on));
        if on {
            ui.success(&text);
        } else {
            ui.disabled(&text);
        }
    }
    ui.line(&format!("Web 模式：{web}"));
    if web_on && !draft.can_search() {
        ui.warning(NO_SEARCH);
    }
    if let Some(choice) = &draft.plugins {
        let selected = choice.selected();
        let selected = if selected.is_empty() {
            "全部关闭".to_owned()
        } else {
            selected.join(", ")
        };
        ui.line(&format!("Plugin 待应用：{selected}"));
    }
    if automation {
        ui.line(&format!("默认时区：{}", value("DEFAULT_TIMEZONE")));
    }
    let gateway = if profiles(&draft.values).contains("snowluma") {
        "snowluma"
    } else {
        "未选择附带网关"
    };
    ui.line(&format!("QQ Gateway：{gateway}"));
}

/// One text request, if the person agrees to it. The end of the input is no agreement.
fn try_model(place: &Place, ui: &mut Terminal, connection: &Value) {
    if ui.confirm("现在向主模型发送一次纯文字请求？可能计费", false) != Ok(true)
    {
        ui.info("本次没有发起任何计费请求");
        return;
    }
    ui.info("正在向主模型发送一次纯文字请求，可能计费……");
    let facts = (place.check)(connection);
    if facts["answered"] == true {
        ui.success("主模型已返回文字");
    } else {
        let named = |name: &&str| name.bytes().all(|b| b.is_ascii_alphanumeric());
        let reason = facts["error"].as_str().filter(named);
        let reason = reason.map_or_else(String::new, |name| format!("（{name}）"));
        ui.warning(&format!("未收到主模型的文字回复{reason}，仍可保存配置。"));
    }
    let used = facts["total_tokens"].as_u64();
    let used = used.map_or_else(|| "未知".to_owned(), |used| used.to_string());
    ui.line(&format!("本次总用量（token）：{used}"));
    ui.line("主会话声明使用工具。本次未验证工具、图片、视频、向量检索和语音。");
}

/// `operators` says whether the policy was made here, and which settings hold its credentials.
fn next_steps(ui: &mut Terminal, policy: &str, operators: (bool, Vec<String>), pending: bool) {
    ui.info("新部署先显式初始化角色和数据库（将角色名称替换为自己的名称）：");
    ui.info("docker compose run --rm --entrypoint yuki bot init-db --character-name \"角色名称\"");
    ui.info("普通启动和重复迁移不重命名已有角色；再启动 Bot，operator 入口使用现有 HTTP 服务。");
    ui.info(&format!("operator policy：{policy}"));
    let (made, names) = operators;
    ui.info(if made {
        "凭据保存在 .env 的 YUKI_CONTROL_OPERATOR_TOKEN；向导不显示凭据。"
    } else {
        "已保留现有 operator policy 和凭据。"
    });
    for name in &names {
        ui.info(&format!(
            "operator 服务端凭据引用：{name}；管理 CLI 使用同一值的环境引用。"
        ));
    }
    let credential = match names.as_slice() {
        [name] => Some(format!("YUKI_CONTROL_CREDENTIAL=\"${{{name}}}\"")),
        _ => None,
    };
    if let Some(credential) = &credential {
        ui.info(&format!(
            "容器内运行管理 CLI：docker compose exec bot sh -c '{credential} yuki admin health'"
        ));
    }
    ui.info("依次运行 admin person create --display-name 名称、admin person show <Person ID>，");
    ui.info("再运行 admin person superuser grant <Person ID> --revision <当前 revision>。");
    ui.info("通过 admin client pair --person <Person ID> 配对 App/ACP；管理不需要 QQ 账号。");
    if pending {
        ui.info(&match &credential {
            Some(credential) => format!(
                "Bot 完成迁移后应用插件选择：docker compose exec bot sh -c '{credential} yuki setup apply-pending'"
            ),
            None => "将 YUKI_CONTROL_CREDENTIAL 设为上述有 control.plugin.mutate 权限的 operator token_env 对应值，再运行 docker compose exec bot yuki setup apply-pending。".to_owned(),
        });
    }
    ui.warning("路径文件工具和终端还需要 Linux 宿主的持久环境 Manager，默认 Compose 不安装它。");
    ui.info("按 docs/operations/persistent-environment.md 准备宿主依赖并连接当前部署目录。");
    ui.info(
        "启动后检查沙箱：docker compose exec --user 10001:10001 bot yuki setup environment-check",
    );
}

fn other_platforms(ui: &mut Terminal, platforms: &platforms::Pair) {
    let names = platforms.names().join(", ");
    ui.line(&format!(
        "其他聊天平台：{}",
        if names.is_empty() {
            "未启用"
        } else {
            names.as_str()
        }
    ));
}

const CONTRACT: &str = "Settings、模型路由和本地配置合同有效";
const PERSONA: &str =
    "人格原件：character/SOUL.md；已存在则保留，缺失时在确认后从 config/SOUL.md 初始化。";

/// The choice of plugins as `apply-pending` finds it, in place of the one its page began with.
fn chosen(choice: &plugins::Choice) -> Result<change::File, Error> {
    Ok(change::File {
        name: plugins::PENDING.into(),
        before: choice.before.clone(),
        after: choice.pending()?.into_bytes(),
        mode: 0o644,
        backed: true,
    })
}

/// The last page of a change. Up to its last yes nothing is written, and after it either all of it is, or the
/// next setup finishes it.
fn amend(
    place: &Place,
    ui: &mut Terminal,
    document: &Document,
    draft: &Draft,
) -> Result<i32, Stop> {
    let root = place.root;
    let _held = lock(root)?;
    if change::left(root)? || !document.current(&root.join(".env")) {
        return Err(Stop::Failed(
            ".env 已被其他入口修改，本次没有写入任何配置；请重新运行向导".into(),
        ));
    }
    let mut platforms = platforms::Pair::load(root)?;
    for (name, change) in &draft.platforms {
        platforms.change(name, change)?;
    }
    let mut files = platforms.files(root)?;
    // A deployment without its model file gets one, as a first installation does.
    let models = desktop::Models {
        made: answers(draft)
            .ok()
            .map(|answers| answers.models(draft.auxiliary)),
        search: draft.search,
    };
    let revision = desktop::revise(root, document, &draft.values, models, place.verify)?;
    if profiles(&revision.values).contains("snowluma") {
        check_gateway(&revision.values)?;
    }
    if let Some(choice) = &draft.plugins {
        files.push(chosen(choice)?);
    }
    if revision.restarts() {
        files.push(change::File {
            name: plugins::RESTART.into(),
            before: change::now(root, plugins::RESTART)?,
            after: b"configuration-changed\n".to_vec(),
            mode: 0o644,
            backed: false,
        });
    }
    ui.success(CONTRACT);
    ui.info(if revision.made {
        "这个部署没有模型配置文件，将按 .env 新建；写入前不会发起任何计费请求"
    } else {
        "主模型连接没有改动，本次没有发起任何计费请求"
    });
    ui.info(PERSONA);
    summary(ui, draft);
    other_platforms(ui, &platforms);
    if !ui.confirm("确认写入以上配置？", false)? {
        ui.disabled("用户取消，未写入任何配置");
        return Ok(2);
    }
    let (operators, policy) = (
        revision.operators(),
        revision.values.get("CONTROL_OPERATORS_FILE").to_owned(),
    );
    if revision.made {
        try_model(place, ui, &revision.connection);
    }
    let failed = |error: Error| Stop::Failed(error.to_string());
    change::directories(root, &PERSISTENT).map_err(failed)?;
    files.extend(revision.files);
    let backup = change::commit(root, &files).map_err(|trouble| match trouble {
        change::Trouble::Failed(reason) => Stop::Failed(reason),
        // Its page was answered from it.
        change::Trouble::Moved(name) if name == plugins::PENDING => Stop::Failed(format!(
            "{name} 已被其他入口修改，本次没有写入任何配置；请重新运行向导"
        )),
        // Asked again, from what is there now.
        change::Trouble::Moved(name) => {
            let name = if name.ends_with("model_profiles.toml") {
                "模型配置"
            } else {
                name.as_str()
            };
            Stop::Invalid(format!(
                "{name}已被其他入口修改，本次没有写入任何配置；确认时将按最新内容重新校验"
            ))
        }
    })?;
    if let Some(backup) = backup {
        ui.info(&format!("原配置已备份到 {backup}"));
    }
    ui.success("配置写入完成");
    ui.info("Bot 正在运行时，改动在重启后生效：docker compose up -d --force-recreate bot");
    next_steps(ui, &policy, operators, draft.plugins.is_some());
    Ok(0)
}

fn review(
    place: &Place,
    ui: &mut Terminal,
    document: &Document,
    draft: &Draft,
) -> Result<i32, Stop> {
    let root = place.root;
    let _held = lock(root)?;
    // The questions were asked without the lock.
    if change::left(root)? || taken(&root.join(".env"))? {
        return Err(Stop::Failed(
            "这个目录刚被另一次 yuki setup 配置过，本次没有写入任何配置；请重新运行向导".into(),
        ));
    }
    let answers = answers(draft)?;
    let models = answers.models(draft.auxiliary);
    let connection = answers.connection();
    let fixed: Vec<&str> = draft.decided.iter().copied().collect();
    let installation = desktop::prepare(
        root,
        document,
        &draft.values,
        &fixed,
        (models, connection.clone()),
        place.verify,
    )?;
    let mut platforms = platforms::Pair::load(root)?;
    for (name, change) in &draft.platforms {
        platforms.change(name, change)?;
    }
    let mut more = platforms.files(root)?;
    // Without a choice an earlier one stays, as upstream leaves it.
    if let Some(choice) = &draft.plugins {
        more.push(chosen(choice)?);
    }
    ui.success(CONTRACT);
    ui.info(PERSONA);
    if let Some(name) = installation.models_kept() {
        ui.warning(&format!(
            "已有的 {name} 会保留；辅助任务模型以它的设置为准。"
        ));
    }
    summary(ui, draft);
    other_platforms(ui, &platforms);
    if !ui.confirm("确认写入以上配置？", false)? {
        ui.disabled("用户取消，未写入任何配置");
        return Ok(2);
    }
    // Before anything is written: a setup that is stopped while it waits for the model is one that never was.
    try_model(place, ui, &connection);
    change::directories(root, &PERSISTENT)
        .and_then(|()| installation.write(root, more))
        .map_err(|error| Stop::Failed(error.to_string()))?;
    ui.success("配置写入完成");
    let policy = installation.values.get("CONTROL_OPERATORS_FILE");
    next_steps(
        ui,
        policy,
        installation.operators(),
        draft.plugins.is_some(),
    );
    Ok(0)
}

/// What a deployment that is set up lets one choose. The auxiliary model is in its model file.
fn sections(ui: &mut Terminal, draft: &Draft) -> Result<Vec<Page>, Stop> {
    ui.title("选择要修改的配置区块");
    ui.info("检测到现有部署；默认不修改任何区块。");
    ui.navigation_hint();
    let switch = |label: &str, name: &str, unset: bool| {
        format!("{label}（{}）", state(draft.on(name, unset)))
    };
    let gateway = if profiles(&draft.values).contains("snowluma") {
        "snowluma"
    } else {
        "未选择附带网关"
    };
    let offered = [
        (
            Page::Basic,
            "basic",
            "基础配置与主模型（已配置）".to_owned(),
        ),
        (
            Page::Embedding,
            "embedding",
            switch("Embedding", "MEMORY_EMBEDDING_ENABLED", false),
        ),
        (Page::Web, "web", format!("Web（{}）", web_mode(draft))),
        (
            Page::Vision,
            "vision",
            switch("Vision", "VISION_ENABLED", false),
        ),
        (
            Page::Plugin,
            "plugin",
            match draft.runs_plugins {
                None => "Plugin（未设置，读不到 Bot 的状态）".to_owned(),
                Some(on) => switch("Plugin", PLUGIN_SWITCH, on),
            },
        ),
        (
            Page::Automation,
            "automation",
            switch("Automation", "AUTOMATION_ENABLED", true),
        ),
        (
            Page::Gateway,
            "gateway",
            format!("聊天平台（QQ：{gateway}；Telegram、飞书/Lark、QQ 官方 Bot）"),
        ),
    ];
    let choices: Vec<(&str, &str)> = offered
        .iter()
        .map(|(_, name, label)| (*name, label.as_str()))
        .collect();
    let chosen = ui.choose_many("配置区块：", &choices)?;
    Ok(chosen.into_iter().map(|place| offered[place].0).collect())
}

/// Look at a deployment that is set up, and refuse one that setup would harm. The answers begin with what it has;
/// whether its main model has all it needs comes with them.
fn standing(root: &Path, document: &Document) -> Result<(Draft, bool), Stop> {
    let data = root.join("data");
    let python = taken(&data.join("yuki.db"))? && !taken(&data.join(".python-upgrade.json"))?;
    if python || unfinished(&data)? {
        return Err("这个部署还没有完成升级；未做任何修改。先用新版本启动一次，等它升级完，再运行 yuki setup".into());
    }
    // Replacing it must not part it from another name.
    change::now(root, ".env")?;
    let settings = document.settings();
    let mut draft = Draft::new(document.values());
    if settings.get("MODEL_PROFILES_FILE").trim().is_empty() {
        draft.set("MODEL_PROFILES_FILE", desktop::MODELS);
    } else {
        desktop::known_models(root, &settings)?;
    }
    let found = desktop::standing(root, &settings)?;
    draft.auxiliary = found.auxiliary;
    draft.searches = found.searches;
    draft.own_search = found.search;
    draft.own_vision = found.vision;
    let connection = found.connection.unwrap_or_default();
    let named = |name: &str| connection[name].as_str().map(str::trim).unwrap_or_default();
    if !named("protocol").is_empty() {
        draft.protocol = named("protocol").to_owned();
    }
    let in_env = ["LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL"]
        .into_iter()
        .all(|name| !draft.configured(name).is_empty());
    let in_file = ["base_url", "api_key", "model"]
        .into_iter()
        .all(|name| !configured(named(name)).is_empty());
    let model = match named("model") {
        "" => draft.configured("LLM_MODEL"),
        model => model.to_owned(),
    };
    let key = if connection.is_null() {
        draft.configured("LLM_API_KEY")
    } else {
        configured(named("api_key")).to_owned()
    };
    draft.saved = Some(Saved {
        model,
        key: !key.is_empty(),
    });
    Ok((draft, in_env || in_file))
}

fn configure(place: &Place, ui: &mut Terminal) -> Result<i32, Stop> {
    let root = place.root;
    ui.title(&format!("Yuki {RELEASE} Guided Setup"));
    ui.step(1, 1, "检查部署目录");
    if !root.is_dir() {
        return Err("部署目录不存在".into());
    }
    if !root.join(".env.example").is_file() {
        return Err("部署目录不是完整的 Yuki Release 部署包".into());
    }
    if tempfile::tempfile_in(root).is_err() {
        return Err("部署目录不可写".into());
    }
    desktop::migrated(root)?;
    ui.success("部署目录可写，配置模板存在");
    let new = !taken(&root.join(".env"))?;
    let left = {
        let _held = lock(root)?;
        change::finish(root)?
    };
    if let Some(theirs) = left {
        ui.success("上一次确认过、但被中断的修改已经写完");
        for name in theirs {
            ui.warning(&format!(
                "{name} 在中断后又被改动过，已保留现在的内容；请核对"
            ));
        }
        // That was the first installation, which is what an installer waits for.
        if new && taken(&root.join(".env"))? {
            ui.info("首次安装已完成。要修改设置，请再运行一次 yuki setup。");
            return Ok(0);
        }
    }
    let first = !taken(&root.join(".env"))?;
    let document = Document::load(root)?;
    let mut complete = true;
    let mut draft = if first {
        let mut draft = Draft::new(document.values());
        draft.set("MODEL_PROFILES_FILE", desktop::MODELS);
        // Left by an installation that did not come to its end.
        let found = desktop::standing(root, &document.settings())?;
        draft.auxiliary = found.auxiliary;
        draft.kept = found.found.then_some(found.auxiliary);
        draft.own_search = found.search;
        draft.own_vision = found.vision;
        draft
    } else {
        let (mut draft, whole) = standing(root, &document)?;
        complete = whole;
        draft.runs_plugins = plugins_kept(place, &draft)?;
        draft
    };
    draft.set("YUKI_VERSION", RELEASE);
    // The same file under the name it has in the container stays as it is written.
    if first || draft.values.get("SOUL_FILE").strip_prefix("/app/") != Some(desktop::SOUL) {
        draft.set("SOUL_FILE", desktop::SOUL);
    }
    if !complete {
        ui.warning("现有基础配置不完整，已自动加入“基础配置”修复页面");
    }
    loop {
        let mut pages = PAGES.to_vec();
        if !first {
            let chosen = sections(ui, &draft)?;
            pages.retain(|(page, _)| chosen.contains(page) || !complete && *page == Page::Basic);
        }
        if pages.is_empty() {
            ui.disabled("未选择任何配置区块，未写入配置");
            return Ok(2);
        }
        if let Some(code) = walk(place, ui, &document, &draft, &pages)? {
            return Ok(code);
        }
    }
}

/// Go through the pages and the review. None when the person went back from the first page to the choice of
/// pages; the answers are then as they were.
fn walk(
    place: &Place,
    ui: &mut Terminal,
    document: &Document,
    answers: &Draft,
    pages: &[(Page, &str)],
) -> Result<Option<i32>, Stop> {
    let mut draft = answers.clone();
    let total = pages.len() + 1;
    let mut index = 0;
    // The answers as they were when the present page was reached.
    let mut entry: Option<Draft> = None;
    loop {
        entry.get_or_insert_with(|| draft.clone());
        let title = pages.get(index).map_or("验证、摘要与确认", |page| page.1);
        ui.step(index + 1, total, title);
        ui.navigation_hint();
        let done = match pages.get(index).map(|page| page.0) {
            Some(Page::Basic) => basic(ui, &mut draft),
            Some(Page::Auxiliary) => auxiliary(ui, &mut draft),
            Some(Page::Embedding) => embedding(ui, &mut draft),
            Some(Page::Web) => web(ui, &mut draft),
            Some(Page::Vision) => vision(ui, &mut draft),
            Some(Page::Plugin) => plugin(place, ui, &mut draft),
            Some(Page::Automation) => automation(ui, &mut draft),
            Some(Page::Gateway) => gateway(place.root, ui, &mut draft),
            None => {
                let last = if draft.saved.is_some() { amend } else { review };
                match last(place, ui, document, &draft) {
                    Ok(code) => return Ok(Some(code)),
                    Err(stop) => Err(stop),
                }
            }
        };
        match done {
            Ok(()) => {
                index += 1;
                entry = None;
            }
            Err(Stop::Back) => {
                draft = entry.take().unwrap_or(draft);
                if index == 0 && draft.saved.is_some() {
                    return Ok(None);
                }
                if index == 0 {
                    ui.warning("当前已经是第一个配置页面");
                } else {
                    index -= 1;
                }
            }
            Err(Stop::Invalid(reason)) => {
                ui.error(&reason);
                if index == pages.len() {
                    index -= 1;
                    entry = None;
                }
                ui.warning("本页没有通过验证，尚未保存；接下来会重新显示本页。");
                ui.warning("可以修正后重试，或输入 :back 返回、输入 :quit 退出；两个命令都必须带开头的英文冒号“:”。");
            }
            Err(stop) => return Err(stop),
        }
    }
}

/// The exit code: 0 written, 1 refused or failed, 2 left by the person.
pub(super) fn run(place: &Place, ui: &mut Terminal) -> i32 {
    match configure(place, ui) {
        Ok(code) => code,
        Err(Stop::Quit) => {
            ui.disabled("用户退出，未写入任何配置");
            2
        }
        Err(Stop::Back) => {
            ui.warning("当前页面已经是向导起点");
            2
        }
        Err(Stop::Invalid(reason) | Stop::Failed(reason)) => {
            ui.error(&reason);
            1
        }
    }
}

#[cfg(test)]
mod tests {
    use super::super::terminal::tests::Script;
    use super::*;
    use serde_json::json;
    use std::{cell::Cell, fs};

    const TEMPLATE: &str = "# note\nCOMPOSE_PROFILES=external\nONEBOT_ACCESS_TOKEN=replace-with-a-token\nLLM_PROVIDER=openai\nLLM_BASE_URL=\nLLM_API_KEY=replace-with-api-key\nLLM_MODEL=replace-with-model-name\nMEMORY_EMBEDDING_ENABLED=true\nPLUGIN_SYSTEM_ENABLED=false\nAUTOMATION_ENABLED=true\nWEB_MODE=native\n";
    /// Up to the platforms: everything that can be off is off.
    const PLAIN: [&str; 10] = [
        "openai_compatible",
        "https://api.example.com/v1",
        "test-model",
        "n",
        "n",
        "disabled",
        "n",
        "n",
        "n",
        "n",
    ];

    fn deployment() -> tempfile::TempDir {
        let work = tempfile::tempdir().unwrap();
        fs::write(work.path().join(".env.example"), TEMPLATE).unwrap();
        fs::create_dir(work.path().join("config")).unwrap();
        fs::write(work.path().join("config/SOUL.md"), "persona\n").unwrap();
        work
    }

    /// A deployment as the first installation leaves it.
    fn set_up() -> tempfile::TempDir {
        let work = deployment();
        let done = told(work.path(), &with(&["", "", "", "y"]));
        assert_eq!(done.code, 0, "{}", done.output);
        work
    }

    fn read(root: &Path, name: &str) -> String {
        fs::read_to_string(root.join(name)).unwrap()
    }

    fn backups(root: &Path) -> Vec<std::path::PathBuf> {
        let items = fs::read_dir(root.join(".yuki/backups"));
        let mut found: Vec<_> = items
            .into_iter()
            .flatten()
            .map(|item| item.unwrap().path())
            .collect();
        found.sort();
        found
    }

    struct Told {
        code: i32,
        output: String,
        prompts: Vec<String>,
        requests: usize,
    }

    fn told(root: &Path, answers: &[&'static str]) -> Told {
        let mut script = Script {
            answers: answers.iter().copied().collect(),
            secrets: vec![
                ("Telegram", "123:telegram-secret"),
                ("Lark", "lark-secret"),
                ("QQ 官方", "official-secret"),
            ],
            ..Script::default()
        };
        let mut output = Vec::new();
        let requests = Cell::new(0);
        let place = Place {
            root,
            check: &|_| {
                requests.set(requests.get() + 1);
                json!({"answered":true,"total_tokens":7,"error":null})
            },
            verify: &|_, _, _| Ok(json!({"ok":true})),
            plugins: &|| {
                plugins::known(&|_, _, _| {
                    let row = json!({"plugin_id":"monitor","status":"running","enabled":true,
                        "approved_permissions":["web.read"]});
                    Ok((200, json!({"data":[row]})))
                })
            },
        };
        let code = run(&place, &mut Terminal::new(false, &mut script, &mut output));
        Told {
            code,
            output: String::from_utf8(output).unwrap(),
            prompts: script.prompts,
            requests: requests.get(),
        }
    }

    fn with(more: &[&'static str]) -> Vec<&'static str> {
        PLAIN.iter().chain(more).copied().collect()
    }

    // Upstream: test_new_setup_writes_selected_profiles_and_private_operator_credentials.
    #[test]
    fn a_first_installation_is_written_after_the_last_yes_and_asks_no_model() {
        let work = deployment();
        let root = work.path();
        let done = told(root, &with(&["", "", "", "y"]));
        assert_eq!((done.code, done.requests), (0, 0), "{}", done.output);
        let env = Document::load(root).unwrap().values();
        assert_eq!(env.get("COMPOSE_PROFILES"), "external");
        assert_eq!(env.get("ONEBOT_ACCESS_TOKEN"), "replace-with-a-token");
        assert_eq!(env.get("LLM_API_KEY"), "test-api-key");
        assert_eq!(env.get("MEMORY_EMBEDDING_ENABLED"), "false");
        assert_eq!(env.get("SOUL_FILE"), "character/SOUL.md");
        let soul = fs::read(root.join("character/SOUL.md")).unwrap();
        assert_eq!(soul, b"persona\n");
        let token = env.get("YUKI_CONTROL_OPERATOR_TOKEN");
        assert!(token.len() >= 32);
        for hidden in [token, "test-api-key"] {
            assert!(!done.output.contains(hidden));
            assert!(!done.prompts.iter().any(|prompt| prompt.contains(hidden)));
        }
        for absent in [plugins::PENDING, plugins::RESTART, "data/platforms.toml"] {
            assert!(!root.join(absent).exists(), "{absent}");
        }
        assert!(!done.output.contains("Tavily"));

        // As upstream: the next run only asks what to change, and by default that is nothing.
        let before = fs::read(root.join(".env")).unwrap();
        let again = told(root, &[""]);
        assert_eq!((again.code, again.prompts.len()), (2, 1));
        assert!(again.output.contains("○ 未选择任何配置区块，未写入配置"));
        assert_eq!(fs::read(root.join(".env")).unwrap(), before);
        assert!(!root.join(".yuki").exists());
    }

    // Upstream: test_config_change_preserves_unknown_environment_and_backs_up_originals.
    #[test]
    fn a_change_keeps_what_it_is_not_about_and_backs_up_the_originals() {
        let work = set_up();
        let root = work.path();
        let mine = "# operator extension\nEXTENSION_TOKEN=private-extension\nVISION_API_KEY=${LLM_API_KEY}\nVISION_MODEL=eye # mine\nMEMORY_EMBEDDING_MODEL=${VISION_MODEL}\n";
        let env = read(root, ".env") + mine;
        fs::write(root.join(".env"), &env).unwrap();
        let models = read(root, desktop::MODELS) + "# my note\n";
        fs::write(root.join(desktop::MODELS), &models).unwrap();
        // Vision keeps its key and its model, and gets an address. The key that is typed is the one it has.
        let answers = ["9,vision", "4", "y", "https://eye.example/v1", "", "y"];
        let done = told(root, &answers);
        assert_eq!((done.code, done.requests), (0, 0), "{}", done.output);
        assert!(done.output.contains("  2. Embedding（关闭）"));
        assert!(done.output.contains("× 选择无效，请输入页面中显示的编号"));
        assert!(done.output.contains("主模型连接没有改动"));
        assert!(!done.output.contains("private-extension"));
        let saved = read(root, ".env");
        assert!(saved.contains("# operator extension\nEXTENSION_TOKEN=private-extension\n"));
        assert!(
            saved.contains("VISION_MODEL=eye # mine\nMEMORY_EMBEDDING_MODEL=${VISION_MODEL}\n")
        );
        assert!(saved.contains("VISION_API_KEY=${LLM_API_KEY}\n"));
        assert!(saved.contains("VISION_BASE_URL=https://eye.example/v1\n"));
        assert!(saved.starts_with("# note\nCOMPOSE_PROFILES=external\n"));
        assert_eq!(read(root, desktop::MODELS), models);
        assert_eq!(read(root, plugins::RESTART), "configuration-changed\n");
        assert!(!root.join(plugins::PENDING).exists());
        let kept = backups(root);
        assert_eq!(kept.len(), 1);
        assert_eq!(read(&kept[0], ".env"), env);
        assert!(!kept[0].join(desktop::MODELS).exists());
        assert!(done.output.contains("原配置已备份到 .yuki/backups/"));
    }

    // Upstream: test_existing_setup_native_selection_replaces_old_tavily_inheritance.
    #[test]
    fn a_search_that_used_tavily_goes_to_the_model_in_both_files() {
        let work = set_up();
        let root = work.path();
        let env = read(root, ".env").replace("WEB_MODE=disabled", "WEB_MODE=tavily");
        fs::write(root.join(".env"), env + "WEB_SEARCH_BACKEND=tavily\n").unwrap();
        let models = format!(
            "search_backend = \"tavily\"\n{}",
            read(root, desktop::MODELS)
        );
        fs::write(root.join(desktop::MODELS), &models).unwrap();
        // Back from the first page is the choice again; the end before the last yes changes nothing.
        let left = told(root, &["web", ":back", "web", "native", "n"]);
        assert_eq!(left.code, 2, "{}", left.output);
        assert_eq!(read(root, desktop::MODELS), models);
        assert!(!root.join(".yuki").exists());
        let done = told(root, &["web", "native", "y"]);
        assert_eq!((done.code, done.requests), (0, 0), "{}", done.output);
        let values = Document::load(root).unwrap().values();
        assert_eq!(values.get("WEB_MODE"), "native");
        assert_eq!(values.get("WEB_SEARCH_BACKEND"), "model");
        assert_eq!(
            read(root, desktop::MODELS),
            models.replace("\"tavily\"", "\"model\"")
        );
        assert_eq!(read(&backups(root)[0], desktop::MODELS), models);
    }

    // Upstream: test_gateway_page_preserves_unselected_and_extension_profiles and
    // test_snowluma_selection_prepares_only_its_real_credentials.
    #[test]
    fn enter_on_the_platforms_page_keeps_the_gateway_as_it_is() {
        for (profiles, image) in [
            ("custom-a,custom-b", ""),
            ("snowluma,external", "own/snowluma:kept"),
        ] {
            let work = set_up();
            let root = work.path();
            let env = read(root, ".env").replace(
                "COMPOSE_PROFILES=external",
                &format!("COMPOSE_PROFILES={profiles}"),
            );
            fs::write(root.join(".env"), format!("{env}SNOWLUMA_IMAGE={image}\n")).unwrap();
            let mut answers = vec!["gateway"];
            answers.extend(if image.is_empty() {
                vec!["", "", "", "", "y"]
            } else {
                vec!["", "", "", "", "", "y"]
            });
            let done = told(root, &answers);
            assert_eq!(done.code, 0, "{}", done.output);
            let values = Document::load(root).unwrap().values();
            assert_eq!(values.get("COMPOSE_PROFILES"), profiles);
            assert_eq!(values.get("SNOWLUMA_IMAGE"), image);
            let made = !configured(values.get("ONEBOT_ACCESS_TOKEN")).is_empty();
            assert_eq!(made, !image.is_empty());
            assert!(!root.join("data/platforms.toml").exists());
        }
    }

    #[test]
    fn a_plugin_that_is_on_stays_on_and_the_system_switches_all_of_them_off() {
        let work = set_up();
        let root = work.path();
        let folder = root.join("plugins/monitor");
        fs::create_dir_all(&folder).unwrap();
        let manifest = "id = \"monitor\"\nname = \"Monitor\"\nversion = \"1.0.0\"\ndescription = \"d\"\nentrypoint = \"m:P\"\nplugin_api = \"10.0\"\nyuki_requires = \">=4.0.0,<5.0\"\npermissions = [\"web.read\"]\n";
        fs::write(folder.join("plugin.toml"), manifest).unwrap();
        let settings = read(root, "data/yuki.toml");
        let declare = |grants: &str| {
            let declared = format!(
                "{settings}\n[[plugins]]\nid = \"monitor\"\nnamespace = \"mine.monitor\"\nprogram = \"p\"\ngrants = {grants}\n"
            );
            fs::write(root.join("data/yuki.toml"), declared).unwrap();
        };
        // The Host runs no folder that its settings do not name, so there is nothing to approve.
        let done = told(root, &["plugin", "y", "y"]);
        assert_eq!(done.code, 0, "{}", done.output);
        assert!(done.output.contains("Host 不会列出 plugins/monitor"));
        assert!(!root.join(plugins::PENDING).exists());
        declare("[\"web.read\"]");
        let pending = || -> Value { serde_json::from_str(&read(root, plugins::PENDING)).unwrap() };
        let done = told(root, &["plugin", "y", "", "y"]);
        assert_eq!(done.code, 0, "{}", done.output);
        assert!(done.output.contains("  当前状态：已批准并启用"));
        assert_eq!(pending()["selected_plugins"], json!(["monitor"]));
        let done = told(root, &["plugin", "n", "y"]);
        assert_eq!(done.code, 0, "{}", done.output);
        assert!(done.output.contains("Plugin 待应用：全部关闭"));
        assert_eq!(pending()["selected_plugins"], json!([]));

        // The Host approved less than the manifest asks for now.
        fs::remove_file(root.join(plugins::PENDING)).unwrap();
        declare("[\"web.read\", \"web.search\"]");
        let done = told(root, &["plugin", "y", "", "y"]);
        assert!(done.output.contains("! 插件权限或 Manifest 已变化"));
        assert_eq!(pending()["selected_plugins"], json!([]));
    }

    #[test]
    fn a_deployment_that_a_change_would_harm_is_refused_before_any_question() {
        let refused = |root: &Path, word: &str| {
            let done = told(root, &[]);
            assert_eq!((done.code, done.prompts.len()), (1, 0));
            assert!(done.output.contains(word), "{}", done.output);
        };
        let work = set_up();
        let root = work.path();
        fs::write(root.join("data/yuki.db"), "python").unwrap();
        refused(root, "还没有完成升级");
        fs::write(root.join("data/.python-upgrade.json"), "{}").unwrap();
        assert_eq!(told(root, &[""]).code, 2);
        let env = read(root, ".env");
        let elsewhere = env.replace(desktop::MODELS, "mine/models.toml");
        fs::write(root.join(".env"), elsewhere).unwrap();
        refused(root, "MODEL_PROFILES_FILE 仍指向旧路径");
        fs::write(root.join(".env"), env).unwrap();
        #[cfg(unix)]
        {
            fs::hard_link(root.join(".env"), root.join("other")).unwrap();
            refused(root, "别的硬链接");
        }
    }

    #[test]
    fn an_upgraded_deployment_changes_the_model_file_its_host_reads() {
        let work = set_up();
        let root = work.path();
        let converted = "webui-config/yuki-core/model_profiles.toml";
        fs::create_dir(root.join("webui-config/yuki-core")).unwrap();
        let models = read(root, desktop::MODELS);
        fs::write(root.join(converted), &models).unwrap();
        let done = told(root, &["web", "native", "y"]);
        assert_eq!(done.code, 0, "{}", done.output);
        assert_eq!(read(root, desktop::MODELS), models);
        assert!(read(root, converted).contains("\nsearch_backend = \"model\"\n"));
        assert_eq!(read(&backups(root)[0], converted), models);
    }

    // Upstream: test_setup_cancel_does_not_initialize_the_user_soul.
    #[test]
    fn nothing_is_written_without_the_last_yes() {
        for last in ["n", "", ":quit"] {
            let work = deployment();
            let done = told(work.path(), &with(&["", "", "", last]));
            assert_eq!((done.code, done.requests), (2, 0));
            let left: BTreeSet<_> = fs::read_dir(work.path())
                .unwrap()
                .map(|item| item.unwrap().file_name().into_string().unwrap())
                .collect();
            assert_eq!(
                left,
                BTreeSet::from([".env.example", "config"].map(String::from))
            );
        }
    }

    /// Run the setup with something that happens after its last yes, while the model is asked.
    fn meanwhile(root: &Path, act: &dyn Fn()) -> Told {
        let mut script = Script {
            answers: with(&["y", "", "", "y", "y"]).into_iter().collect(),
            ..Script::default()
        };
        let mut output = Vec::new();
        let place = Place {
            root,
            check: &|_| {
                act();
                Value::Null
            },
            verify: &|_, _, _| Ok(json!({"ok":true})),
            plugins: &|| Err("not asked".into()),
        };
        let code = run(&place, &mut Terminal::new(false, &mut script, &mut output));
        Told {
            code,
            output: String::from_utf8(output).unwrap(),
            prompts: script.prompts,
            requests: 0,
        }
    }

    #[test]
    fn what_another_setup_wrote_meanwhile_is_not_overwritten() {
        for name in [".env", "data/platforms.secrets.json"] {
            let work = deployment();
            let root = work.path();
            let done = meanwhile(root, &|| {
                fs::create_dir_all(root.join("data")).unwrap();
                fs::write(root.join(name), "{}").unwrap();
                #[cfg(unix)]
                {
                    use std::os::unix::fs::PermissionsExt;
                    let private = fs::Permissions::from_mode(0o600);
                    fs::set_permissions(root.join(name), private).unwrap();
                }
            });
            assert_eq!(done.code, 1, "{}", done.output);
            assert_eq!(read(root, name), "{}");
            // Nothing of the pair, the persona or the model file without .env.
            for other in ["data/platforms.toml", "character/SOUL.md", desktop::MODELS] {
                assert!(!root.join(other).exists(), "{name}: {other}");
            }
        }
    }

    #[test]
    fn a_first_installation_that_was_stopped_is_finished_without_a_question() {
        let work = deployment();
        let root = work.path();
        let new = |name: &str, after: &str| change::File {
            name: name.into(),
            before: None,
            after: after.into(),
            mode: 0o600,
            backed: false,
        };
        let files = [new(desktop::MODELS, "models"), new(".env", "KEY=new\n")];
        change::stopped(root, &files);
        let done = told(root, &[]);
        assert_eq!((done.code, done.prompts.len()), (0, 0), "{}", done.output);
        assert_eq!(read(root, ".env"), "KEY=new\n");
        assert_eq!(read(root, desktop::MODELS), "models");
    }

    // Upstream: model_profiles_use_flash gives the first answer of the page.
    #[test]
    fn a_model_file_that_is_kept_decides_about_the_auxiliary_model() {
        let work = deployment();
        let root = work.path();
        let mut answers = vec![
            "openai_compatible",
            "https://api.example.com/v1",
            "test-model",
            "y",
            "y",
            "small",
        ];
        let rest = PLAIN[4..].iter().copied().chain(["", "", "", "y"]);
        answers.extend(rest.clone());
        assert_eq!(told(root, &answers).code, 0);
        fs::remove_file(root.join(".env")).unwrap();
        // The first answer is refused, the second is the one that Enter gives.
        let mut again = answers[..3].to_vec();
        again.extend(["n", "", "y", "small"]);
        again.extend(rest);
        let done = told(root, &again);
        assert_eq!(done.code, 0, "{}", done.output);
        assert!(done.output.contains("它的辅助任务模型是开启的"));
        let env = Document::load(root).unwrap().values();
        assert_eq!(env.get("LLM_FLASH_MODEL"), "small");
    }

    #[test]
    fn a_search_that_finds_no_address_is_not_shown_as_on() {
        for (provider, on) in [("groq", false), ("deepseek", true)] {
            let work = deployment();
            let mut answers = with(&["", "", "", "y"]);
            answers[0] = provider;
            answers[5] = "native";
            let done = told(work.path(), &answers);
            assert_eq!(done.code, 0, "{}", done.output);
            assert_eq!(done.output.contains("✓ Web：开启"), on, "{provider}");
            assert_eq!(done.output.contains(NO_SEARCH), !on, "{provider}");
        }
    }

    #[test]
    fn the_search_is_shown_as_the_host_has_it() {
        let work = set_up();
        let root = work.path();
        let env = read(root, ".env");
        assert!(env.contains("WEB_MODE=disabled\n") && env.contains("WEB_ENABLED=false\n"));
        // The Host searches where neither setting is there.
        for (mode, enabled, shown) in [
            ("WEB_MODE=tavily\n", "WEB_ENABLED=true\n", "○ Web：关闭"),
            ("", "WEB_ENABLED=false\n", "○ Web：关闭"),
            ("", "", "✓ Web：开启"),
        ] {
            let set = env
                .replace("WEB_MODE=disabled\n", mode)
                .replace("WEB_ENABLED=false\n", enabled);
            fs::write(root.join(".env"), set).unwrap();
            let done = told(root, &["plugin", "y", "n"]);
            assert_eq!(done.code, 2, "{}", done.output);
            assert!(done.output.contains(shown), "{}", done.output);
        }
    }

    #[test]
    fn a_model_that_was_not_filled_in_is_named_as_upstream_names_it() {
        let work = deployment();
        let mut answers = vec![
            "openai_compatible",
            "https://api.example.com/v1",
            "replace-with-model-name",
        ];
        answers.extend(with(&["", "", "", "y"]));
        let done = told(work.path(), &answers);
        assert_eq!(done.code, 0, "{}", done.output);
        assert!(done.output.contains("× 基础配置不完整：LLM_MODEL"));
    }

    #[test]
    fn a_choice_of_plugins_that_is_there_stays_when_none_is_made() {
        let work = deployment();
        let root = work.path();
        fs::create_dir_all(root.join("data/setup")).unwrap();
        fs::write(root.join(plugins::PENDING), "theirs").unwrap();
        let done = told(root, &with(&["", "", "", "y"]));
        assert_eq!(done.code, 0, "{}", done.output);
        assert_eq!(read(root, plugins::PENDING), "theirs");
    }

    // The original's Compose file names this pair, and the Host reads no other while it is there.
    #[test]
    fn a_first_installation_changes_the_platform_pair_its_host_reads() {
        let work = deployment();
        let root = work.path();
        fs::write(root.join("docker-compose.yml"), "services: {}\n").unwrap();
        fs::create_dir(root.join("webui-config")).unwrap();
        fs::write(
            root.join("webui-config/platforms.toml"),
            "[telegram]\nenabled = true\n",
        )
        .unwrap();
        let done = told(root, &with(&["n", "", "", "y"]));
        assert_eq!(done.code, 0, "{}", done.output);
        let saved: Value = toml::from_str(&read(root, "webui-config/platforms.toml")).unwrap();
        assert_eq!(saved, json!({"telegram":{"enabled":false}}));
        assert!(!root.join("data/platforms.toml").exists());
    }

    #[test]
    fn the_model_is_asked_once_and_only_after_its_own_yes() {
        let work = deployment();
        let done = told(work.path(), &with(&["", "", "", "y", "y"]));
        assert_eq!((done.code, done.requests), (0, 1));
        assert!(done.output.contains("本次总用量（token）：7"));
    }

    // Upstream: test_new_setup_writes_platform_credentials_to_the_platform_document.
    #[test]
    fn platform_credentials_go_to_their_own_private_pair() {
        let work = deployment();
        let root = work.path();
        let more = ["y", "lark", "cli_lark_setup", "y", "102000002", "y", "y"];
        let done = told(root, &with(&more));
        assert_eq!(done.code, 0, "{}", done.output);
        let env = fs::read_to_string(root.join(".env")).unwrap();
        let saved = fs::read_to_string(root.join("data/platforms.toml")).unwrap();
        let sections: Value = toml::from_str(&saved).unwrap();
        assert_eq!(
            sections,
            json!({"telegram":{"enabled":true},"lark":{"enabled":true,"app_id":"cli_lark_setup"},
                "qq_official":{"enabled":true,"app_id":"102000002","sandbox":true}})
        );
        let path = root.join("data/platforms.secrets.json");
        let keys: Value = serde_json::from_slice(&fs::read(&path).unwrap()).unwrap();
        assert_eq!(
            keys["keys"],
            json!({"TELEGRAM_BOT_TOKEN":"123:telegram-secret","LARK_APP_SECRET":"lark-secret",
                "QQ_OFFICIAL_APP_SECRET":"official-secret"})
        );
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let mode = fs::metadata(&path).unwrap().permissions().mode();
            assert_eq!(mode & 0o777, 0o600);
        }
        for secret in ["123:telegram-secret", "lark-secret", "official-secret"] {
            assert!(!env.contains(secret) && !done.output.contains(secret));
        }
    }

    #[test]
    fn back_restores_the_page_and_a_wrong_answer_repeats_it() {
        let work = deployment();
        let mut answers = vec!["openai_compatible", "ftp://nowhere", "test-model"];
        answers.extend(PLAIN[..3].iter().copied());
        // The auxiliary page is left again, and the first page offers what it was told.
        answers.extend([":back", "", "", ""]);
        answers.extend(PLAIN[3..].iter().copied());
        answers.extend(["", "", "", "y"]);
        let done = told(work.path(), &answers);
        assert_eq!(done.code, 0, "{}", done.output);
        assert!(
            done.output
                .contains("× 主模型 Base URL 必须是绝对 HTTP(S) 地址")
        );
        assert!(done.prompts.contains(&"主模型名称 [test-model]: ".into()));
        let env = Document::load(work.path()).unwrap().values();
        assert_eq!(env.get("LLM_BASE_URL"), "https://api.example.com/v1");
    }

    // Upstream: test_new_install_selecting_snowluma_requires_the_users_own_image and
    // test_gateway_profile_changes_retain_extensions.
    #[test]
    fn snowluma_needs_the_persons_own_image_and_keeps_other_profiles() {
        let work = deployment();
        let mut answers = PLAIN.to_vec();
        answers.pop();
        answers.extend(["y", "", "registry.example/me/snowluma:1", "", "", "", "y"]);
        let done = told(work.path(), &answers);
        assert_eq!(done.code, 0, "{}", done.output);
        assert!(done.output.contains("× SnowLuma 镜像不能为空"));
        let env = Document::load(work.path()).unwrap().values();
        assert_eq!(env.get("COMPOSE_PROFILES"), "snowluma,external");
        assert_eq!(env.get("SNOWLUMA_IMAGE"), "registry.example/me/snowluma:1");
        assert_eq!(env.get("SNOWLUMA_VNC_HOST"), "snowluma");
        for name in ["ONEBOT_ACCESS_TOKEN", "SNOWLUMA_VNC_PASSWORD"] {
            assert!(env.get(name).len() >= 32 && !done.output.contains(env.get(name)));
        }
    }

    // Upstream: test_snowluma_port_validation_uses_current_listeners.
    #[test]
    fn a_gateway_setting_its_container_cannot_use_is_named() {
        let given = |name: &str, value: &str| {
            let mut values = Values::default();
            values.set("SNOWLUMA_IMAGE", "own/snowluma:1");
            values.set("SNOWLUMA_VNC_PASSWORD", "long-enough");
            values.set(name, value);
            check_gateway(&values).map_err(Stop::from)
        };
        assert_eq!(given("SNOWLUMA_MEMORY_LIMIT", "4g"), Ok(()));
        for (name, value) in [
            ("SNOWLUMA_IMAGE", "replace-with-image"),
            ("SNOWLUMA_VNC_PASSWORD", "short"),
            ("SNOWLUMA_WEBUI_HOST_PORT", "70000"),
            ("SNOWLUMA_UID", "-1"),
            ("SNOWLUMA_UID", "+1"),
            ("SNOWLUMA_EXTRA_QQ_HOMES", "/root"),
            ("SNOWLUMA_EXTRA_QQ_HOMES", "/app/qq-accounts/../x"),
            ("SNOWLUMA_MEMORY_LIMIT", "much"),
            ("SNOWLUMA_RESTART_INTERVAL_HOURS", "inf"),
            ("SNOWLUMA_ONEBOT_RECONNECT_INTERVAL_MS", "10"),
        ] {
            assert!(given(name, value).is_err(), "{name}={value}");
        }
    }

    #[test]
    fn a_chosen_plugin_and_models_of_their_own_are_recorded() {
        let work = deployment();
        let root = work.path();
        let folder = root.join("plugins/monitor");
        fs::create_dir_all(&folder).unwrap();
        fs::write(
            folder.join("plugin.toml"),
            "id = \"monitor\"\nname = \"Monitor\"\nversion = \"1.0.0\"\ndescription = \"d\"\nentrypoint = \"m:P\"\nplugin_api = \"10.0\"\nyuki_requires = \">=4.0.0,<5.0\"\npermissions = [\"web.read\"]\n",
        )
        .unwrap();
        fs::create_dir(root.join("data")).unwrap();
        fs::write(
            root.join("data/yuki.toml"),
            "[[plugins]]\nid = \"monitor\"\nnamespace = \"mine.monitor\"\nprogram = \"p\"\ngrants = [\"web.read\"]\n",
        )
        .unwrap();
        let answers = [
            "qwen", "", "main", "y", "y", "small", "y", "", "", "native", "n", "y", "enable", "y",
            "UTC", "n", "", "", "", "y",
        ];
        let done = told(root, &answers);
        assert_eq!(done.code, 0, "{}", done.output);
        assert!(done.output.contains("  请求权限：web.read"));
        assert!(done.output.contains("yuki setup apply-pending"));
        let pending: Value =
            serde_json::from_slice(&fs::read(root.join(plugins::PENDING)).unwrap()).unwrap();
        assert_eq!(pending["schema_version"], 1);
        assert_eq!(pending["selected_plugins"], json!(["monitor"]));
        let reviewed = &pending["reviewed"]["monitor"];
        assert_eq!(reviewed["permissions"], json!(["web.read"]));
        assert_eq!(reviewed["manifest"].as_str().map(str::len), Some(64));
        let env = Document::load(root).unwrap().values();
        for (name, value) in [
            (
                "LLM_FLASH_BASE_URL",
                "https://dashscope.aliyuncs.com/compatible-mode/v1",
            ),
            ("LLM_FLASH_MODEL", "small"),
            ("MEMORY_EMBEDDING_MODEL", "qwen3.7-text-embedding"),
            ("WEB_SEARCH_BACKEND", "model"),
            ("DEFAULT_TIMEZONE", "UTC"),
            ("PLUGIN_SYSTEM_ENABLED", "true"),
        ] {
            assert_eq!(env.get(name), value, "{name}");
        }
        let models = fs::read_to_string(root.join(desktop::MODELS)).unwrap();
        assert!(models.contains("memory_dream = \"background_tasks\""));
    }

    #[test]
    fn plugins_a_host_kept_on_without_the_switch_stay_on() {
        let work = deployment();
        let root = work.path();
        let done = told(root, &with(&["", "", "", "y"]));
        assert_eq!(done.code, 0, "{}", done.output);
        let settings = root.join("data/yuki.toml");
        let mut text = fs::read_to_string(&settings).unwrap();
        text += "\n[[plugins]]\nid = \"monitor\"\nnamespace = \"mine.monitor\"\nprogram = \"p\"\ngrants = [\"web.read\"]\n";
        fs::write(&settings, text).unwrap();
        let env = fs::read_to_string(root.join(".env")).unwrap();
        let unset = env.replace("PLUGIN_SYSTEM_ENABLED=false\n", "");
        assert_ne!(unset, env);
        fs::write(root.join(".env"), unset).unwrap();
        let left = told(root, &[""]);
        assert!(left.output.contains("Plugin（开启）"), "{}", left.output);
        let done = told(root, &["5", "", "", "y"]);
        assert_eq!(done.code, 0, "{}", done.output);
        assert!(done.output.contains("Plugin：开启"), "{}", done.output);
        let env = Document::load(root).unwrap().values();
        assert_eq!(env.get("PLUGIN_SYSTEM_ENABLED"), "true");
        let pending: Value =
            serde_json::from_slice(&fs::read(root.join(plugins::PENDING)).unwrap()).unwrap();
        assert_eq!(pending["selected_plugins"], json!(["monitor"]));
    }

    #[test]
    fn a_directory_that_is_no_new_deployment_is_refused_before_any_question() {
        let work = tempfile::tempdir().unwrap();
        let refused = |root: &Path, word: &str| {
            let done = told(root, &[]);
            assert_eq!((done.code, done.prompts.len()), (1, 0));
            assert!(done.output.contains(word), "{}", done.output);
        };
        refused(&work.path().join("none"), "部署目录不存在");
        refused(work.path(), "完整的 Yuki Release 部署包");
        let old = deployment();
        fs::write(old.path().join("config/model_profiles.toml"), "").unwrap();
        refused(old.path(), "发现旧 config/model_profiles.toml");
    }
}
