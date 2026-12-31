//! Policy preflight for the trusted management adapter. Never accepts a token or executes effects.
//! The owner checks the subject and revision again when applying the operation.
use crate::{Error, archive::sha256};
use serde::Deserialize;
use serde_json::{Value, json};
use std::io::{self,Read};

const CATALOG:&str=include_str!("../inputs/management.json");

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Query {
    command:String,
    actor:String,
    target:String,
    entry:String,
    work:String,
    revision:u64,
    generation:u64,
    operator:bool,
    private:bool,
    original:Option<u64>,
    config:Option<String>,
    scope:Option<String>,
    value:Option<Value>,
    payload_hash:String,
}

fn setting(catalog:&Value, name:&str, scope:&str, write:bool, value:Option<&Value>) -> Result<Value,Error> {
    let folded=name.trim().to_lowercase();
    let (key,spec)=catalog["config"].as_object().ok_or("missing catalog")?.iter()
        .find(|(key,v)| **key==folded || v["aliases"].as_array().is_some_and(|aliases|
            aliases.iter().any(|alias|alias.as_str().is_some_and(|a|a.to_lowercase()==folded))))
        .ok_or("unknown configuration")?;
    if !spec["allowed_scopes"].as_array().is_some_and(|scopes| scopes.iter().any(|s|s==scope)) {
        return Err("invalid setting scope".into());
    }
    if write && (spec["sensitive"]==true || matches!(spec["apply_mode"].as_str(),Some("immutable"|"secret"))) {
        return Err("protected configuration".into());
    }
    if let Some(v)=value {
        let valid=match spec["value_type"].as_str() {
            Some("integer")=>v.as_i64().is_some(),
            Some("number")=>v.as_f64().is_some_and(f64::is_finite),
            Some("boolean")=>v.is_boolean(),
            Some("string")=>v.is_string(),
            Some("enum")=>spec["choices"].as_array().is_some_and(|options|options.contains(v)),
            _=>false,
        };
        if !valid {return Err("invalid configuration value".into());}
    }
    Ok(json!({"key":key,"scope":scope,"apply_mode":spec["apply_mode"],"sensitive":spec["sensitive"]}))
}

fn check(q:Query) -> Result<Value,Error> {
    if q.actor.is_empty()||q.entry.is_empty()||q.target.is_empty()||q.work.is_empty()||q.generation==0||
        !crate::archive::valid_digest(&q.payload_hash) {
        return Err("missing original authority".into());
    }
    let catalog:Value=serde_json::from_str(CATALOG)?;
    // These alias targets include display arguments absent from the policy keys.
    let name=match catalog["aliases"][&q.command].as_str() {
        Some("/ai admin group current enable") => "/ai admin group <current|Space ID> enable",
        Some("/ai admin group current disable") => "/ai admin group <current|Space ID> disable",
        Some("/ai admin operation show <id>") => "/ai admin operation show",
        Some(key) => key,
        None => q.command.as_str(),
    };
    let spec=&catalog["commands"][name];
    if !spec.is_object() {return Err("unregistered operation".into());}
    let own=name.starts_with("/ai memory ")||name.starts_with("/ai preference ")||name.starts_with("/ai automation ");
    let secret=name.starts_with("/ai secret ");
    let public_read=matches!(spec["who"].as_str(),Some("everyone"|"self"));
    if (!q.operator && (!own && !public_read || q.target!=q.actor)) || (own && q.actor!=q.target) {
        return Err("wrong authority".into());
    }
    if (own || secret || spec["private"]==true) && !q.private {
        return Err("private source required".into());
    }
    let changes=spec["changes"].as_bool().unwrap_or_else(|| !own || !matches!(name.split_whitespace().last(),
        Some("show"|"list"|"evidence"|"history"|"diff"|"conflicts"|"explain"|"status"|"completed")));
    let irreversible=spec["irreversible"]==true;
    if (changes || irreversible || secret || spec["requires_message"]==true || spec["message_only"]==true)
        && q.original.is_none_or(|v|v==0) {
        return Err("original message required".into());
    }
    let mut config=Value::Null;
    if name.starts_with("/ai admin config ") {
        if name.ends_with(" set") && q.value.is_none() {
            return Err("configuration value required".into());
        }
        if let Some(key)=q.config.as_deref() {
            let scope=q.scope.as_deref().unwrap_or("global");
            if scope=="user" && q.actor!=q.target && !q.operator {
                return Err("wrong setting owner".into());
            }
            config=setting(&catalog,key,scope,changes,q.value.as_ref())?;
        } else if (changes && !name.ends_with(" rollback")) || name.ends_with(" get") {
            return Err("configuration key required".into());
        }
    } else if q.config.is_some() || q.scope.is_some() || q.value.is_some() {
        return Err("unexpected configuration".into());
    }
    let binding=json!([name,q.actor,q.target,q.entry,q.work,q.generation,q.revision,q.original,
                       config,q.value,q.payload_hash]);
    Ok(json!({"command":name,"confirmation":irreversible,"changes":changes,"config":config,
              "binding":sha256(binding.to_string().as_bytes())}))
}

pub(crate) fn run() -> Result<(),Error> {
    let mut bytes=Vec::new();
    io::stdin().take(65537).read_to_end(&mut bytes)?;
    if bytes.len()>65536 {return Err("management envelope too large".into());}
    let request=serde_json::from_slice(&bytes).map_err(|_|"invalid management envelope")?;
    println!("{}",check(request)?);
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn display_aliases_preserve_authority_and_binding() {
        let request=|command:&str,operator:bool,original:Option<u64>| check(Query {
            command:command.into(),actor:"alice".into(),target:"alice".into(),
            entry:"qq".into(),work:"work".into(),revision:1,generation:1,
            operator,private:false,original,config:None,scope:None,value:None,
            payload_hash:"a".repeat(64),
        });
        for (alias,key,changes) in [
            ("/ai on","/ai admin group <current|Space ID> enable",true),
            ("/ai off","/ai admin group <current|Space ID> disable",true),
            ("/ai admin operation <id>","/ai admin operation show",false),
        ] {
            let result=request(alias,true,Some(1)).unwrap();
            assert_eq!(result,request(key,true,Some(1)).unwrap());
            assert_eq!(result["changes"],changes);
            assert_eq!(request(alias,false,Some(1)).unwrap_err().to_string(),"wrong authority");
            if changes {
                assert_eq!(request(alias,true,None).unwrap_err().to_string(),"original message required");
            } else {
                assert!(request(alias,true,None).is_ok());
            }
        }
    }

    #[test]
    fn every_registered_key_and_alias_has_exact_scope_and_apply_mode() {
        let catalog:Value=serde_json::from_str(CATALOG).unwrap();
        let settings=catalog["config"].as_object().unwrap();
        assert_eq!(settings.len(),148);
        assert_eq!(catalog["operations"].as_array().unwrap().len(),45);
        for (name,spec) in settings {
            let scopes=spec["allowed_scopes"].as_array().unwrap();
            for scope in ["global","group","user"] {
                let result=setting(&catalog,name,scope,false,None);
                assert_eq!(result.is_ok(),scopes.iter().any(|s|s==scope),"{name} {scope}");
                if let Ok(item)=result { assert_eq!(item["apply_mode"],spec["apply_mode"]); }
            }
            for alias in spec["aliases"].as_array().unwrap() {
                assert_eq!(setting(&catalog,alias.as_str().unwrap(),scopes[0].as_str().unwrap(),false,None).unwrap()["key"],*name);
            }
        }
    }
}
