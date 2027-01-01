//! Resolve only Telegram's original file_id, using the authenticated Bot API.
//! The Host owns event/slot authorization. Files are fetched beside the gateway's loop, a few at a time, and each
//! page is answered when it is there: a slow file holds up neither a message nor another file.
use crate::{Error, PATIENCE, result, touched, transport};
use base64::{Engine, engine::general_purpose::STANDARD};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::time::{Duration, Instant};
use yuki_plugin_sdk::Id;

const MAX: usize = 16 * 1024 * 1024;
const PAGE: usize = 24576;
const IDLE: Duration = Duration::from_secs(30);
/// Files being fetched or read at once, and all that may be asked for.
const ACTIVE: usize = 4;
const ASKED: usize = 32;
const LOCATE_SECONDS: u32 = 10;
const FETCH_SECONDS: u32 = 40;

enum Stage {
    Queued,
    Locating(transport::Request),
    Fetching(transport::Request, Option<u64>),
    Held {
        data: Vec<u8>,
        digest: String,
        next: usize,
    },
}

struct Transfer {
    key: Value,
    stage: Stage,
    /// The question for the first page, until the file is there.
    asked: Option<(Id, usize)>,
    touched: Instant,
}

/// Every place is taken, and nothing was asked of Telegram. The same question may be put again.
#[derive(Debug)]
pub struct Busy;
impl std::fmt::Display for Busy {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("too many Telegram files at once")
    }
}
impl std::error::Error for Busy {}

/// What became of a question that was answered later.
pub type Answered = (Id, Result<Value, Error>);

#[derive(Default)]
pub struct Media(Vec<Transfer>);

fn file_path(path: &str) -> Result<String, Error> {
    if path.len() > 4096
        || path.contains(['\\', ':'])
        || path.chars().any(char::is_control)
        || path.split('/').any(|s| matches!(s, "" | "." | ".."))
    {
        return Err("unsafe Telegram file path".into());
    }
    let mut out = String::new();
    for b in path.bytes() {
        if b.is_ascii_alphanumeric() || b"-._~/".contains(&b) {
            out.push(b as char);
        } else {
            use std::fmt::Write;
            write!(out, "%{b:02X}")?;
        }
    }
    Ok(out)
}

fn locate(base: &str, token: &str, key: &Value) -> Result<Stage, Error> {
    let request = transport::start_with_timeout(
        &format!("{base}/bot{token}/getFile"),
        Some(&json!({"file_id":key["reference"]})),
        128 * 1024,
        LOCATE_SECONDS,
    )?;
    Ok(Stage::Locating(request))
}

fn fetch(base: &str, token: &str, located: transport::Request) -> Result<Stage, Error> {
    let meta = result(located.finish()?)?;
    let declared = if let Some(size) = meta.get("file_size") {
        Some(
            size.as_u64()
                .filter(|n| (1..=MAX as u64).contains(n))
                .ok_or("invalid Telegram size")?,
        )
    } else {
        None
    };
    let path = file_path(meta["file_path"].as_str().ok_or("missing Telegram file")?)?;
    let url = format!("{base}/file/bot{token}/{path}");
    let request = transport::start_with_timeout(&url, None, MAX, FETCH_SECONDS)?;
    Ok(Stage::Fetching(request, declared))
}

fn hold(fetched: transport::Request, declared: Option<u64>) -> Result<Stage, Error> {
    let data = fetched.finish()?;
    if data.is_empty() || declared.is_some_and(|n| n != data.len() as u64) {
        return Err("incomplete Telegram download".into());
    }
    let digest = format!("{:x}", Sha256::digest(&data));
    Ok(Stage::Held {
        data,
        digest,
        next: 0,
    })
}

impl Transfer {
    /// The page at `offset`, only in order and only once the file is there.
    fn read(&mut self, offset: usize, length: usize) -> Result<Value, Error> {
        let Stage::Held { data, digest, next } = &mut self.stage else {
            return Err("transfer still on its way".into());
        };
        if *next != offset {
            return Err("transfer mismatch".into());
        }
        let size = data.len();
        let end = (offset + length).min(size);
        let page = json!({"transfer":self.key["transfer"], "offset":offset, "size":size, "sha256":digest,
            "data":STANDARD.encode(&data[offset..end])});
        *next = end;
        self.touched = Instant::now();
        Ok(page)
    }
    fn read_whole(&self) -> bool {
        matches!(&self.stage, Stage::Held { data, next, .. } if *next == data.len())
    }
    /// One step without waiting. True when the file is there.
    fn step(&mut self, base: &str, token: &str) -> Result<bool, Error> {
        if self.asked.is_some() && self.touched.elapsed() >= PATIENCE {
            return Err(match self.stage {
                Stage::Queued => Busy.into(),
                _ => "Telegram file took too long".into(),
            });
        }
        let ready = match &mut self.stage {
            Stage::Queued => true,
            Stage::Locating(request) | Stage::Fetching(request, _) => request.ready()?,
            Stage::Held { .. } => false,
        };
        if !ready {
            return Ok(false);
        }
        self.stage = match std::mem::replace(&mut self.stage, Stage::Queued) {
            Stage::Queued => locate(base, token, &self.key)?,
            Stage::Locating(request) => fetch(base, token, request)?,
            Stage::Fetching(request, declared) => hold(request, declared)?,
            held => held,
        };
        Ok(matches!(self.stage, Stage::Held { .. }))
    }
}

impl Media {
    pub fn expire(&mut self) {
        self.0
            .retain(|v| v.asked.is_some() || v.touched.elapsed() < IDLE);
    }

    /// Drops the files and transfers of forgotten messages. The questions still open are the caller's to answer.
    pub fn forget(&mut self, forgotten: &Value) -> Vec<Id> {
        let mut open = Vec::new();
        self.0.retain_mut(|v| {
            let goes = touched(&json!([v.key["source_event"]]), forgotten);
            if goes {
                open.extend(v.asked.take().map(|(id, _)| id));
            }
            !goes
        });
        open
    }

    /// Moves every fetch on and returns the questions that now have an answer.
    pub fn poll(&mut self, base: &str, token: &str) -> Vec<Answered> {
        self.expire();
        let mut answered = Vec::new();
        let mut free = ACTIVE.saturating_sub(
            self.0
                .iter()
                .filter(|v| !matches!(v.stage, Stage::Queued))
                .count(),
        );
        self.0.retain_mut(|transfer| {
            let late = transfer.touched.elapsed() >= PATIENCE;
            if matches!(transfer.stage, Stage::Queued) && !late {
                if free == 0 {
                    return true;
                }
                free -= 1;
            }
            let answer = match transfer.step(base, token) {
                Ok(false) => return true,
                Ok(true) => {
                    let Some((id, length)) = transfer.asked.take() else {
                        return false;
                    };
                    (id, transfer.read(0, length))
                }
                Err(error) => {
                    let Some((id, _)) = transfer.asked.take() else {
                        return false;
                    };
                    (id, Err(error))
                }
            };
            let keep = answer.1.is_ok() && !transfer.read_whole();
            answered.push(answer);
            keep
        });
        answered
    }

    /// Answers a page that is there, or notes the question for a file that is not yet: None.
    pub fn page(
        &mut self,
        id: &Id,
        namespace: &str,
        bot: i64,
        params: &Value,
        since: Instant,
    ) -> Result<Option<Value>, Error> {
        self.expire();
        let mut key = params.clone();
        let p = key.as_object_mut().ok_or("missing media parameters")?;
        let offset = p
            .remove("offset")
            .and_then(|v| v.as_u64())
            .filter(|n| *n < MAX as u64)
            .ok_or("invalid offset")? as usize;
        let length = p
            .remove("length")
            .and_then(|v| v.as_u64())
            .filter(|n| (1..=PAGE as u64).contains(n))
            .ok_or("invalid length")? as usize;
        params["transfer"]
            .as_str()
            .filter(|s| !s.is_empty() && s.len() <= 128)
            .ok_or("invalid transfer")?;
        params["reference"]
            .as_str()
            .filter(|s| !s.is_empty() && s.len() <= 4096)
            .ok_or("invalid file_id")?;
        if params["namespace"] != namespace
            || params["platform"] != "telegram"
            || params["media_identity"] != json!({"application":bot.to_string()})
        {
            return Err("wrong original Telegram installation".into());
        }
        let known = self
            .0
            .iter()
            .position(|v| v.key["transfer"] == key["transfer"]);
        let Some(index) = known else {
            if offset != 0 {
                return Err("no such transfer".into());
            }
            if self.0.len() >= ASKED {
                return Err(Busy.into());
            }
            self.0.push(Transfer {
                key,
                stage: Stage::Queued,
                asked: Some((id.clone(), length)),
                touched: since,
            });
            return Ok(None);
        };
        if self.0[index].key != key {
            return Err("transfer mismatch".into());
        }
        let page = self.0[index].read(offset, length)?;
        if self.0[index].read_whole() {
            self.0.remove(index);
        }
        Ok(Some(page))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn platform_path_is_always_relative_to_the_same_bot() {
        assert_eq!(
            file_path("documents/雪 #%?.png").unwrap(),
            "documents/%E9%9B%AA%20%23%25%3F.png"
        );
        for path in [
            "../x",
            "folder/../file",
            "/etc/passwd",
            "https://other/file",
            "a\\b",
            "a//b",
            "x\ny",
        ] {
            assert!(file_path(path).is_err(), "{path}");
        }
    }

    #[test]
    fn a_question_that_waited_too_long_to_be_seen_is_not_begun() {
        let mut media = Media::default();
        let asked = json!({"namespace":"n","platform":"telegram","media_identity":{"application":"7"},
            "transfer":"t","reference":"r","offset":0,"length":1});
        let since = Instant::now().checked_sub(PATIENCE).unwrap();
        assert!(media.page(&Id::Number(1), "n", 7, &asked, since).unwrap().is_none());
        let answered = media.poll("http://127.0.0.1:1", "7:x");
        assert!(answered.iter().all(|(_, page)| page.as_ref().is_err_and(|why| why.is::<Busy>())));
        assert_eq!((answered.len(), media.0.len()), (1, 0));
    }

    #[test]
    fn forgetting_takes_only_the_files_of_the_forgotten_messages() {
        let mut media = Media::default();
        for source in [1, 2, 3] {
            media.0.push(Transfer {
                key: json!({"source_event":source}),
                stage: Stage::Queued,
                asked: Some((Id::Number(source), 1)),
                touched: Instant::now(),
            });
        }
        assert_eq!(media.forget(&json!([2, 9])), [Id::Number(2)]);
        assert_eq!(media.0.len(), 2);
        // One that does not say which messages is every one of them.
        assert_eq!(media.forget(&Value::Null).len(), 2);
    }

    #[test]
    fn abandoned_transfer_releases_its_bytes_without_another_download() {
        let mut media = Media(vec![Transfer {
            key: json!({}),
            stage: Stage::Held {
                data: vec![7; 1024],
                digest: String::new(),
                next: 1,
            },
            asked: None,
            touched: Instant::now() - IDLE,
        }]);
        media.expire();
        assert!(media.0.is_empty());
    }
}
