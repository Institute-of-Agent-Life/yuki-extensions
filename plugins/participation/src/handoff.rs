//! Offline handoff of a trusted, quiesced participation export. This process has no Host transport.
use serde_json::{Value, json};
use std::{collections::BTreeSet, env, fs, io::Write, path::Path};

type Result<T> = std::result::Result<T,Box<dyn std::error::Error>>;

fn number(value:&Value, minimum:u64) -> Result<u64> {
    value.as_u64().filter(|v| *v>=minimum).ok_or_else(||"invalid participation counter".into())
}

fn project(mut value:Value) -> Result<Value> {
    let stamp = value["snapshot_at"].as_str().filter(|s| !s.is_empty()).ok_or("missing export time")?.to_owned();
    let mut known=BTreeSet::new();
    let bindings=value["autonomy_bindings"].as_array_mut().ok_or("missing autonomy bindings")?;
    for row in bindings {
        let identity = row["conversation_id"].as_str().filter(|v| !v.is_empty()).ok_or("missing conversation")?.to_owned();
        if !known.insert((identity,number(&row["generation"],1)?)) {
            return Err("ambiguous conversation generation".into());
        }
        let epoch=number(&row["controller_epoch"],0)?;
        let revision=number(&row["revision"],1)?;
        let master=row["master_enabled"].as_bool().ok_or("invalid master switch")?;
        let external=row["external_enabled"].as_bool().ok_or("invalid semantic switch")?;
        match row["effective_owner"].as_str() {
            Some("legacy") => {
                row["effective_owner"]=json!("off");
                row["controller_epoch"]=json!(epoch.checked_add(1).ok_or("epoch overflow")?);
                row["revision"]=json!(revision.checked_add(1).ok_or("revision overflow")?);
                row["fallback_reason"]=Value::Null;
                row["updated_at"]=json!(stamp);
            }
            Some("semantic") if master && external => (),
            Some("off") => (),
            _ => return Err("unauthorized participation owner".into()),
        }
    }
    let overrides=value["runtime_config_overrides"].as_array_mut().ok_or("missing override list")?;
    if overrides.iter().any(|r| !r["config_key"].is_string()) {
        return Err("invalid configuration key".into());
    }
    overrides.retain(|row| !matches!(row["config_key"].as_str(),Some(
        "conversation.autonomous_admission_threshold" |
        "conversation.autonomous_batch_limit" |
        "conversation.autonomous_presence_window_seconds"
    )));
    let runs=value["autonomy_initiative_runs"].as_array().ok_or("missing accepted run history")?;
    let mut ids=BTreeSet::new();
    for run in runs {
        let id=run["id"].as_str().filter(|s| !s.is_empty()).ok_or("missing run identity")?;
        if !ids.insert(id) || !matches!(run["owner"].as_str(),Some("timer"|"legacy"|"semantic")) {
            return Err("invalid accepted run".into());
        }
        number(&run["generation"],1)?;
        number(&run["controller_epoch"],0)?;
        number(&run["feedback_sequence"],0)?;
    }
    // A private timer wake has no Space. It does not acquire a binding on transfer.
    value["participation_revision"]=json!("0186");
    Ok(value)
}

fn main() -> Result<()> {
    let argv:Vec<_>=env::args_os().skip(1).collect();
    let [input,output]=argv.as_slice() else {return Err("expected export.json destination.json".into());};
    let projection=project(serde_json::from_slice(&fs::read(input)?)?)?;
    let path=Path::new(output);
    if path.try_exists()? {
        let previous:Value=serde_json::from_slice(&fs::read(path)?)?;
        if previous!=projection {return Err("destination differs from this handoff".into());}
        return Ok(());
    }
    let mut options=fs::OpenOptions::new();
    options.create_new(true).write(true);
    #[cfg(unix)]
    std::os::unix::fs::OpenOptionsExt::mode(&mut options,0o600);
    let mut file=options.open(path)?;
    writeln!(file,"{projection}")?;
    file.sync_all()?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn legacy_stays_off_across_adjacent_generations_and_repeat_import() {
        let old=json!({"conversation_id":"one","generation":5,"controller_epoch":1,"revision":4,
            "master_enabled":true,"external_enabled":false,"effective_owner":"legacy","seed":72});
        let mut current=old.clone();
        current["generation"]=json!(6);
        current["external_enabled"]=json!(true);
        current["effective_owner"]=json!("semantic");
        let data=json!({"snapshot_at":"2026-12-27T00:00:00Z","autonomy_bindings":[old,current],
              "autonomy_initiative_runs":[{"id":"private","space_id":null,"owner":"timer","generation":3,
                "feedback_sequence":4,"controller_epoch":0}],
              "runtime_config_overrides":[{"config_key":"conversation.autonomous_batch_limit"},{"config_key":"live"}]});
        let result=project(data.clone()).unwrap();
        assert_eq!(result["autonomy_bindings"][0]["effective_owner"],"off");
        assert_eq!(result["autonomy_bindings"][0]["controller_epoch"],2);
        assert_eq!(result["autonomy_bindings"][0]["revision"],5);
        assert_eq!(result["autonomy_bindings"][1],current);
        assert_eq!(result["autonomy_initiative_runs"],data["autonomy_initiative_runs"]);
        assert_eq!(result["runtime_config_overrides"],json!([{"config_key":"live"}]));
        assert_eq!(project(result.clone()).unwrap(),result);
        let mut inactive=data;
        inactive["autonomy_bindings"][1]["master_enabled"]=json!(false);
        assert!(project(inactive).is_err());
    }
}
