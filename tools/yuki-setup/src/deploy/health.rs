//! `verify`: wait for the Bot's own health report, then hold it to this release.
use super::{RELEASE, environment::Values, terminal::Terminal, wizard};
use crate::Error;
use serde_json::Value;
use std::{
    io, thread,
    time::{Duration, Instant},
};

/// Ask until the Bot says ok or `limit` is over. `ask` gives one reply's status and body.
fn wait(
    limit: Duration,
    pause: Duration,
    ask: &dyn Fn() -> io::Result<(u16, Vec<u8>)>,
) -> Result<Value, Error> {
    let begun = Instant::now();
    let mut last = "unavailable";
    while begun.elapsed() < limit {
        let report = ask()
            .ok()
            .filter(|(status, _)| (200..300).contains(status))
            .and_then(|(_, body)| serde_json::from_slice::<Value>(&body).ok());
        match report {
            Some(report) if report["status"] == "ok" => return Ok(report),
            Some(_) => last = "unhealthy",
            None => last = "unavailable",
        }
        thread::sleep(pause);
    }
    Err(format!("Bot 健康检查超时（{last}）").into())
}

fn matches_release(report: &Value) -> Result<(), Error> {
    if report["version"].is_null() {
        return Err("Bot 的健康报告没有 version，无法确认运行的版本".into());
    }
    if report["version"] != RELEASE || report["database"] != "ok" {
        return Err("Bot 版本或数据库健康状态与当前部署不一致".into());
    }
    Ok(())
}

/// Upstream's list of what runs. `auxiliary` and `values` are the deployment's; the rest is the Bot's own report.
pub(super) fn show(ui: &mut Terminal, report: &Value, auxiliary: bool, values: &Values) {
    let told = |name: &str| report[name].as_str().unwrap_or("unknown").to_owned();
    ui.title("Yuki 部署状态");
    ui.success(&format!("Yuki 版本：{}", told("version")));
    ui.success(&format!("Bot 状态：{}", told("status")));
    ui.success(&format!("数据库：{}", told("database")));
    let mut enabled = if auxiliary { vec!["Flash"] } else { Vec::new() };
    for (name, label) in [
        ("memory_embedding_enabled", "Embedding"),
        ("web_configured", "Web"),
        ("vision_configured", "Vision"),
        ("plugin_system_enabled", "Plugin"),
        ("automation_enabled", "Automation"),
    ] {
        if report[name] == true {
            enabled.push(label);
        }
    }
    let enabled = if enabled.is_empty() {
        "仅基础功能".to_owned()
    } else {
        enabled.join(", ")
    };
    ui.info(&format!("已启用功能：{enabled}"));
    if wizard::profiles(values).contains("snowluma") {
        let port = match values.get("SNOWLUMA_WEBUI_HOST_PORT").trim() {
            "" => "5099",
            port => port,
        };
        ui.info(&format!("SnowLuma WebUI：http://127.0.0.1:{port}"));
        ui.info("QQ 登录扫码：在 Yuki Desktop 的电脑窗口选择「QQ 登入」。");
    }
}

pub(super) fn verify(url: &str, limit: Duration) -> Result<Value, Error> {
    if !url.starts_with("http://") && !url.starts_with("https://") {
        return Err("--health-url 只支持 http 或 https 地址".into());
    }
    let report = wait(limit, Duration::from_secs(2), &|| {
        let request = super::http::Request {
            method: "GET",
            url,
            bearer: None,
            body: None,
        };
        super::http::send(&request, Duration::from_secs(3))
    })?;
    matches_release(&report)?;
    Ok(report)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;
    use std::cell::RefCell;

    #[test]
    fn waiting_ends_with_the_first_ok_or_names_what_was_last_seen() {
        let ok = || Ok((200, br#"{"status":"ok"}"#.to_vec()));
        let degraded = || Ok((200, br#"{"status":"degraded"}"#.to_vec()));
        let answers = RefCell::new(vec![ok(), degraded(), Err(io::ErrorKind::TimedOut.into())]);
        let pause = Duration::from_millis(1);
        let report = wait(Duration::from_secs(5), pause, &|| {
            answers.borrow_mut().pop().unwrap()
        });
        assert_eq!(report.unwrap()["status"], "ok");
        let short = Duration::from_millis(20);
        let error = wait(short, pause, &degraded).unwrap_err().to_string();
        assert!(error.contains("unhealthy"));
        let error = wait(short, pause, &|| Ok((503, b"{\"status\":\"ok\"}".to_vec())))
            .unwrap_err()
            .to_string();
        assert!(error.contains("unavailable"));
    }

    #[test]
    fn the_list_names_what_is_on_and_how_qq_signs_in() {
        let shown = |report: &Value, auxiliary: bool, values: &Values| {
            let mut script = super::super::terminal::tests::Script::default();
            let mut output = Vec::new();
            let mut ui = Terminal::new(false, &mut script, &mut output);
            show(&mut ui, report, auxiliary, values);
            String::from_utf8(output).unwrap()
        };
        let mut report = json!({"status":"ok","version":RELEASE,"database":"ok"});
        let mut values = Values::default();
        assert_eq!(
            shown(&report, false, &values),
            "Yuki 部署状态\n✓ Yuki 版本：4.2.1\n✓ Bot 状态：ok\n✓ 数据库：ok\ni 已启用功能：仅基础功能\n"
        );
        report["web_configured"] = json!(true);
        report["vision_configured"] = json!(false);
        report["automation_enabled"] = json!(true);
        values.set("COMPOSE_PROFILES", "external,snowluma");
        let list = shown(&report, true, &values);
        assert!(list.contains("i 已启用功能：Flash, Web, Automation\n"));
        assert!(list.contains("SnowLuma WebUI：http://127.0.0.1:5099\n"));
        assert!(list.ends_with("选择「QQ 登入」。\n"));
    }

    #[test]
    fn only_this_release_with_a_working_database_passes() {
        let report = json!({"status":"ok","version":RELEASE,"database":"ok"});
        assert!(matches_release(&report).is_ok());
        for (key, value) in [
            ("version", json!("4.2.0")),
            ("version", Value::Null),
            ("database", json!("unavailable")),
        ] {
            let mut wrong = report.clone();
            wrong[key] = value;
            assert!(matches_release(&wrong).is_err());
        }
    }
}
