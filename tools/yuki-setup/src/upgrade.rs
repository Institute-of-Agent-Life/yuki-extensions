//! Validate a public release against the pin supplied by the protected installation.
//! Never interpret archive paths or initiate deployment from a chat request.
use crate::{Error,archive::{checked_input,valid_digest,sha256}};
use serde_json::{Value,json};
use std::{collections::BTreeMap,fs,path::Path};

fn files(dir:&Path,pin:&str)->Result<(),Error> {
    let read=|name:&str| -> Result<std::path::PathBuf,Error> {
        let path=dir.join(name);
        if !fs::symlink_metadata(&path)?.file_type().is_file() {return Err("not a release file".into());}
        Ok(path)
    };
    let raw=checked_input(&read("yuki-release.json")?,pin)?;
    let m:Value=serde_json::from_slice(&raw)?;
    if m["version"]!="4.2.1" || m["revision"]!="704dd0bb48d25cd2997aa7cb1deb61aa456221d8"
        || m["schema"]!="0187" || m["pluginApi"]!="10.0" || m["apiRevision"]!=21
        || m["connectorProtocol"]!=5 || m["minConnectorProtocol"]!=5
        || m["packagedConnectorProtocol"]!=5 || m["connectorVersion"]!="0.10.14" {
        return Err("outdated release metadata".into());
    }
    let names=["install.sh","install.ps1","docker-compose.yml","Yuki-4.2.1-Upgrade.md",
               "default.env.example","yuki-4.2.1-deploy.zip","yuki-4.2.1-deploy.tar.gz"];
    if m["sha256"].as_object().is_none_or(|obj| obj.len()!=names.len()) {
        return Err("release membership differs".into());
    }
    let mut sums=BTreeMap::new();
    sums.insert("yuki-release.json",pin);
    for name in names {
        let expected=m["sha256"][name].as_str().filter(|s|valid_digest(s)).ok_or("invalid digest")?;
        checked_input(&read(name)?,expected)?;
        sums.insert(name,expected);
    }
    let expected:String=sums.into_iter().map(|(file,digest)|format!("{digest}  {file}\n")).collect();
    checked_input(&read("SHA256SUMS")?,&sha256(expected.as_bytes()))?;
    Ok(())
}

pub(crate) fn verify(dir:&Path,pin:&str)->Result<(),Error>{
    if !valid_digest(pin) {return Err("private installation release pin required".into());}
    files(dir,pin)?;
    println!("{}",json!({"release":"4.2.1","schema":"0187","digest":pin,"services":["bot","manager"]}));
    Ok(())
}
