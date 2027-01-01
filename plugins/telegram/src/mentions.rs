//! Whom a text names. The Host hands their accounts over by pages, and each name goes to Telegram as a link to its own
//! account, as upstream's `telegram_social.py` sends it.
use crate::Error;
use base64::{Engine, engine::general_purpose::STANDARD};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use yuki_plugin_sdk::Id;

const PAGE: usize = 12_288;
const LIMIT: usize = 16 * 1024 * 1024;

pub struct Mention {
    pub start: usize,
    pub end: usize,
    /// Its Telegram user, when its account is one.
    user: Option<u64>,
}

/// The names of this text, in order, each a whole `@name` of it.
pub fn read(arguments: &Value, text: &str) -> Result<Vec<Mention>, Error> {
    let Some(given) = arguments.get("mentions") else {
        return Ok(Vec::new());
    };
    let mut last = 0;
    let mut found = Vec::new();
    for mention in given.as_array().ok_or("invalid mentions")? {
        let place = |field: &str| {
            mention[field]
                .as_u64()
                .and_then(|at| usize::try_from(at).ok())
                .ok_or("invalid mention place")
        };
        let (start, end) = (place("start")?, place("end")?);
        if start < last
            || !text
                .get(start..end)
                .is_some_and(|name| name.starts_with('@'))
        {
            return Err("a mention is not where it was".into());
        }
        let native = mention["native"]
            .as_str()
            .ok_or("missing mentioned account")?;
        let user = native
            .parse()
            .ok()
            .filter(|user: &u64| *user > 0 && user.to_string() == native);
        found.push(Mention { start, end, user });
        last = end;
    }
    Ok(found)
}

fn escape(text: &str) -> String {
    text.replace('&', "&amp;")
        .replace('<', "&lt;")
        .replace('>', "&gt;")
        .replace('"', "&quot;")
}

/// The text for `parse_mode` HTML. Everything of it is escaped, so the only links are these.
pub fn html(text: &str, mentions: &[Mention]) -> String {
    let mut out = String::new();
    let mut last = 0;
    for mention in mentions {
        out.push_str(&escape(&text[last..mention.start]));
        let name = escape(&text[mention.start..mention.end]);
        match mention.user {
            Some(user) => out.push_str(&format!("<a href=\"tg://user?id={user}\">{name}</a>")),
            None => out.push_str(&name),
        }
        last = mention.end;
    }
    out.push_str(&escape(&text[last..]));
    out
}

/// The text in pieces of at most `first` and then `most` characters. A name is cut only when it is longer than a piece.
pub fn pieces<'t>(text: &'t str, mentions: &[Mention], first: usize, most: usize) -> Vec<&'t str> {
    let (mut start, mut limit, mut found) = (0, first, Vec::new());
    while let Some((length, _)) = text[start..].char_indices().nth(limit) {
        let mut end = start + length;
        if let Some(cut) = mentions
            .iter()
            .find(|mention| start < mention.start && mention.start < end && end < mention.end)
        {
            end = cut.start;
        }
        found.push(&text[start..end]);
        (start, limit) = (end, most);
    }
    found.push(&text[start..]);
    found
}

/// The accounts of one call, on their way from the Host.
pub struct Reading {
    pub id: Id,
    params: Value,
    handle: String,
    size: usize,
    digest: String,
    bytes: Vec<u8>,
}

impl Reading {
    /// Whether this call has to read first whom it names.
    pub fn wanted(params: &Value) -> bool {
        params["arguments"].get("mentions_source").is_some()
    }

    pub fn new(id: Id, params: Value) -> Result<Self, Error> {
        let source = &params["arguments"]["mentions_source"];
        let size = source["bytes"]
            .as_u64()
            .and_then(|size| usize::try_from(size).ok())
            .filter(|size| (1..=LIMIT).contains(size))
            .ok_or("invalid size of the mentions")?;
        let digest = source["sha256"]
            .as_str()
            .ok_or("missing digest of the mentions")?
            .to_owned();
        let handle = params["handle"]
            .as_str()
            .filter(|handle| !handle.is_empty())
            .ok_or("missing bound handle")?
            .to_owned();
        Ok(Self {
            id,
            params,
            handle,
            size,
            digest,
            bytes: Vec::new(),
        })
    }

    pub fn next(&self) -> Value {
        json!({"handle":self.handle,"offset":self.bytes.len(),"length":PAGE})
    }

    pub fn request_id(&self) -> Id {
        Id::Text(format!("mentions:{}:{}", self.handle, self.bytes.len()))
    }

    /// Whether this was the last page.
    pub fn receive(&mut self, page: &Value) -> Result<bool, Error> {
        let piece = STANDARD.decode(page["bytes"].as_str().ok_or("no bytes of the mentions")?)?;
        if page["offset"].as_u64() != Some(self.bytes.len() as u64)
            || page["total"].as_u64() != Some(self.size as u64)
            || page["sha256"].as_str() != Some(self.digest.as_str())
            || piece.is_empty()
            || piece.len() > PAGE
            || self.bytes.len() + piece.len() > self.size
        {
            return Err("inconsistent page of the mentions".into());
        }
        self.bytes.extend(piece);
        let done = self.bytes.len() == self.size;
        if page["done"].as_bool() != Some(done)
            || (done && format!("{:x}", Sha256::digest(&self.bytes)) != self.digest)
        {
            return Err("incomplete mentions".into());
        }
        Ok(done)
    }

    /// The call as it was asked, with whom it names.
    pub fn finish(mut self) -> Result<Value, Error> {
        let mentions: Value = serde_json::from_slice(&self.bytes)?;
        let arguments = self.params["arguments"]
            .as_object_mut()
            .ok_or("missing arguments")?;
        arguments.remove("mentions_source");
        arguments.insert("mentions".into(), mentions);
        Ok(self.params)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn named(text: &str, names: &[(&str, &str)]) -> Vec<Mention> {
        let places: Vec<_> = names
            .iter()
            .map(|(name, native)| {
                let start = text.find(name).unwrap();
                json!({"start":start,"end":start+name.len(),"native":native})
            })
            .collect();
        read(&json!({ "mentions": places }), text).unwrap()
    }

    #[test]
    fn only_a_named_account_is_a_link_and_no_text_makes_its_own() {
        let text = "😀 <a href=\"x\">@A</a><&\"</a> & @小雪 @bot";
        let mentions = named(
            text,
            &[("@A</a><&\"", "42"), ("@小雪", "-7"), ("@bot", "042")],
        );
        assert_eq!(
            html(text, &mentions),
            "😀 &lt;a href=&quot;x&quot;&gt;<a href=\"tg://user?id=42\">@A&lt;/a&gt;&lt;&amp;&quot;</a>\
             &lt;/a&gt; &amp; @小雪 @bot"
        );
        for (start, end) in [(1, 9), (0, 4), (5, 99)] {
            assert!(
                read(
                    &json!({"mentions":[{"start":start,"end":end,"native":"42"}]}),
                    text
                )
                .is_err()
            );
        }
    }

    #[test]
    fn a_name_is_not_cut_in_two() {
        let text = "雪雪@Ice 好";
        let mentions = named(text, &[("@Ice", "42")]);
        assert_eq!(pieces(text, &mentions, 4, 4), ["雪雪", "@Ice", " 好"]);
        assert_eq!(pieces(text, &mentions, 6, 4), ["雪雪@Ice", " 好"]);
        assert_eq!(pieces(text, &[], 4, 3), ["雪雪@I", "ce ", "好"]);
        assert_eq!(pieces(text, &mentions, 2, 2).concat(), text);
        assert_eq!(pieces("", &[], 4, 4), [""]);
    }

    #[test]
    fn pages_are_the_ones_the_host_named() {
        let bytes = br#"[{"start":0,"end":2,"native":"42"}]"#;
        let digest = format!("{:x}", Sha256::digest(bytes));
        let params = json!({"handle":"h","arguments":{"part":{"text":"@A"},
            "mentions_source":{"bytes":bytes.len(),"sha256":digest}}});
        assert!(Reading::wanted(&params));
        let page = json!({"offset":0,"total":bytes.len(),"sha256":digest,"bytes":STANDARD.encode(bytes),"done":true});
        for field in ["offset", "total", "sha256", "bytes", "done"] {
            let mut changed = page.clone();
            changed[field] = Value::Null;
            let mut reading = Reading::new(Id::Number(1), params.clone()).unwrap();
            assert!(reading.receive(&changed).is_err(), "{field}");
        }
        let mut reading = Reading::new(Id::Number(1), params).unwrap();
        assert!(reading.receive(&page).unwrap());
        let call = reading.finish().unwrap();
        assert!(!Reading::wanted(&call));
        assert_eq!(read(&call["arguments"], "@A").unwrap().len(), 1);
    }
}
