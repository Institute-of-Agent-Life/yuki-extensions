//! The Host handle binds one physical operation. A lost native reply consumes that handle.
use crate::Error;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{fs, io::Write, path::{Path,PathBuf}};

pub struct Claim {
    path: PathBuf,
    fingerprint: String,
}
fn hash(value: &Value) -> String {
    format!("{:x}", Sha256::digest(value.to_string().as_bytes()))
}

impl Claim {
    pub fn begin(dir: &Path, namespace: &str, bot: i64, method: &str, params: &Value, busy: bool) -> Result<Result<Self,Value>,Error> {
        let args = &params["arguments"];
        if crate::social::route(args,bot).is_err() {
            return Ok(Err(json!({"state":"failed"})));
        }
        let Some(handle) = params["handle"].as_str().filter(|s| !s.is_empty()) else {
            return Ok(Err(json!({"state":"failed"})));
        };
        let identity = if method=="gateway.recall" {
            json!([namespace,bot,method,args["original"]["execution"],args["original"]["operation"]])
        } else {
            json!([namespace,bot,method,handle])
        };
        let claim = Self { path:dir.join(format!("{bot}-{}.receipt",hash(&identity))), fingerprint:hash(args) };
        match fs::read(&claim.path) {
            Ok(bytes) => {
                let saved:Value = serde_json::from_slice(&bytes)?;
                let result = if saved["fingerprint"] == claim.fingerprint {
                    saved["result"].clone()
                } else {
                    json!({"state":"failed"})
                };
                return Ok(Err(result));
            }
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => (),
            Err(error) => return Err(error.into()),
        }
        // A second invocation of the in-flight key must read the durable
        // unknown above. Only a genuinely new operation needs a free slot: null says it waits for one.
        if busy {
            return Ok(Err(Value::Null));
        }
        // The per-bot process lock covers this transition and every cursor update.
        claim.save(&json!({"state":"unknown"}))?;
        Ok(Ok(claim))
    }

    pub fn save(&self, result: &Value) -> Result<(), Error> {
        let tmp = self.path.with_extension("writing");
        let mut file = fs::File::create(&tmp)?;
        let value = json!({"fingerprint":self.fingerprint,"result":result});
        writeln!(file, "{value}")?;
        file.sync_all()?;
        drop(file);
        fs::rename(tmp,&self.path)?;
        #[cfg(unix)]
        fs::File::open(self.path.parent().ok_or("missing receipt directory")?)?.sync_all()?;
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn claim_survives_a_lost_response_and_separates_original_bots() {
        let dir = std::env::temp_dir().join(format!("tg-receipts-{}",std::process::id()));
        fs::create_dir(&dir).unwrap();
        let mut params=json!({"handle":"one","arguments":{"route":{"chat":"-12","bot":"101"},"part":{"text":"private"}}});
        let begin = |bot,p:&Value| Claim::begin(&dir,"fixture",bot,"gateway.dispatch_part",p,false).unwrap();
        let first = begin(101,&params).unwrap();
        assert_eq!(begin(101,&params).err().unwrap()["state"],"unknown");
        let sent = json!({"state":"confirmed","locator":"-12:99"});
        first.save(&sent).unwrap();
        assert_eq!(begin(101,&params).err().unwrap(),sent);
        assert!(!fs::read_to_string(&first.path).unwrap().contains("private"));
        assert_eq!(begin(102,&params).err().unwrap()["state"],"failed");
        // One that finds no free slot is not a failure and leaves no receipt.
        let mut other = params.clone();
        other["handle"] = json!("two");
        for _ in 0..2 {
            let waits = Claim::begin(&dir,"fixture",101,"gateway.dispatch_part",&other,true).unwrap();
            assert!(waits.err().unwrap().is_null());
        }
        assert_eq!(fs::read_dir(&dir).unwrap().count(),1);
        params["arguments"]["route"]["bot"] = json!("102");
        let second = begin(102,&params).unwrap();
        assert_ne!(first.path,second.path);
        fs::remove_file(first.path).unwrap();
        fs::remove_file(second.path).unwrap();
        fs::remove_dir(dir).unwrap();
    }
}
