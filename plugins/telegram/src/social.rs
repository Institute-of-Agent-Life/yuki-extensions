//! Original Telegram delivery, the text as it is and with links to whom it names. The Host owns each operation and its retry policy.
use crate::{Error, mentions, transport};
use serde_json::{Value, json};
use yuki_plugin_sdk::Id;

const TEXT_LIMIT: usize = 4096;
const CAPTION_LIMIT: usize = 1024;

pub(crate) fn route(arguments: &Value, bot: i64) -> Result<(&str, Option<i64>), Error> {
    let route = &arguments["route"];
    if route["bot"].as_str() != Some(bot.to_string().as_str()) {
        return Err("wrong original Telegram bot".into());
    }
    let chat = route["chat"].as_str().ok_or("missing original chat")?;
    if chat.parse::<i64>()?.to_string() != chat || chat == "0" {
        return Err("invalid Telegram chat".into());
    }
    let topic = match route.get("topic") {
        None | Some(Value::Null) => None,
        Some(v) => {
            let value = v.as_str().ok_or("invalid topic")?;
            let parsed: i64 = value.parse()?;
            if parsed <= 0 || parsed.to_string() != value {
                return Err("invalid Telegram topic".into());
            }
            Some(parsed)
        }
    };
    Ok((chat, topic))
}

fn plain_text(value: &Value) -> Result<&str, Error> {
    let fields = value.as_object().ok_or("missing Telegram message")?;
    if fields.len() != 1 {
        return Err("unsupported Telegram message fields".into());
    }
    fields
        .get("text")
        .and_then(Value::as_str)
        .filter(|s| !s.is_empty())
        .ok_or_else(|| "missing text".into())
}

pub fn plan(arguments: &Value, bot: i64) -> Result<Value, Error> {
    route(arguments, bot)?;
    bound_reply(arguments)?;
    let reply = arguments.get("reply");
    if arguments["message"]
        .get("reply_to_event_id")
        .filter(|v| !v.is_null())
        != reply.map(|r| &r["event_id"])
    {
        return Err("original reply event mismatch".into());
    }
    let mut plain = arguments.clone();
    if let Some(message) = plain["message"].as_object_mut() {
        message.remove("reply_to_event_id");
    }
    let mut planned = plan_parts(&plain)?;
    if let Some(reply) = reply {
        planned["parts"][0]["reply"] = reply.clone();
    }
    Ok(planned)
}

fn bound_reply(arguments: &Value) -> Result<Option<i64>, Error> {
    let Some(reply) = arguments.get("reply") else {
        return Ok(None);
    };
    if reply.as_object().is_none_or(|r| r.len() != 2)
        || reply["event_id"].as_i64().is_none_or(|id| id <= 0)
    {
        return Err("invalid original reply".into());
    }
    native_message(&reply["native_id"], &arguments["route"]["chat"]).map(Some)
}

fn native_message(native: &Value, original_chat: &Value) -> Result<i64, Error> {
    let (chat, message) = native
        .as_str()
        .and_then(|id| id.split_once(':'))
        .ok_or("invalid original native ID")?;
    let id: i64 = message.parse()?;
    if Some(chat) != original_chat.as_str() || id <= 0 || id.to_string() != message {
        return Err("native message outside original chat".into());
    }
    Ok(id)
}

fn part_reply(arguments: &Value) -> Result<Option<i64>, Error> {
    let message = bound_reply(arguments)?;
    if arguments.get("reply") != arguments["part"].get("reply")
        || (message.is_some() && arguments["part_ordinal"] != 0)
    {
        return Err("reply changed between planning and dispatch".into());
    }
    Ok(message)
}

fn without_reply(part: &Value) -> Value {
    let mut plain = part.clone();
    if let Some(fields) = plain.as_object_mut() {
        fields.remove("reply");
    }
    plain
}

fn plan_parts(arguments: &Value) -> Result<Value, Error> {
    let message = &arguments["message"];
    if !arguments["media"].is_null() {
        let text = match message.get("text") {
            None => "",
            Some(text) => text.as_str().ok_or("invalid attachment caption")?,
        };
        let named = mentions::read(arguments, text)?;
        let pieces = mentions::pieces(text, &named, CAPTION_LIMIT, TEXT_LIMIT);
        let mut first = arguments.clone();
        first["message"]["text"] = json!(pieces[0]);
        let mut parts = vec![crate::attachment::part(&first)?];
        parts.extend(pieces[1..].iter().map(|text| json!({ "text": text })));
        return Ok(json!({"parts":parts}));
    }
    let text = plain_text(message)?;
    let named = mentions::read(arguments, text)?;
    let parts: Vec<_> = mentions::pieces(text, &named, TEXT_LIMIT, TEXT_LIMIT)
        .iter()
        .map(|text| json!({ "text": text }))
        .collect();
    Ok(json!({"parts":parts}))
}

/// The Bot API method and upload field that keep what is sent as it is.
fn native(
    kind: Option<&str>,
    sticker: bool,
    mime: &str,
) -> Result<(&'static str, &'static str), Error> {
    Ok(match (kind, mime) {
        _ if sticker && crate::attachment::STICKER.contains(&mime) => ("sendSticker", "sticker"),
        (Some("file"), _) if !sticker => ("sendDocument", "document"),
        (_, "image/gif") => ("sendAnimation", "animation"),
        (Some("image"), m) if m.starts_with("image/") => ("sendPhoto", "photo"),
        _ => return Err("unsupported attachment type".into()),
    })
}

pub struct Pending {
    pub id: Id,
    receipt: Receipt,
    transfer: transport::Request,
}

enum Receipt {
    Message {
        bot: i64,
        chat: String,
        topic: Option<i64>,
        kind: &'static str,
        reply: Option<i64>,
    },
    Recall,
}

fn recall_payload(arguments: &Value, bot: i64) -> Result<Value, Error> {
    let (chat, _) = route(arguments, bot)?;
    let original = &arguments["original"];
    if original["event_id"].as_i64().is_none_or(|id| id <= 0)
        || ["execution", "operation"]
            .iter()
            .any(|key| original[key].as_str().is_none_or(str::is_empty))
    {
        return Err("missing original recall identity".into());
    }
    let message = native_message(&original["native_id"], &arguments["route"]["chat"])?;
    Ok(json!({"chat_id":chat,"message_id":message}))
}

impl Pending {
    pub fn recall(
        id: Id,
        arguments: &Value,
        bot: i64,
        base: &str,
        token: &str,
        seconds: u32,
    ) -> Result<Self, Value> {
        let payload = recall_payload(arguments, bot).map_err(|_| json!({"state":"failed"}))?;
        let url = format!("{base}/bot{token}/deleteMessage");
        let transfer = transport::start_with_timeout(&url, Some(&payload), 128 * 1024, seconds)
            .map_err(|_| json!({"state":"unknown"}))?;
        Ok(Self {
            id,
            receipt: Receipt::Recall,
            transfer,
        })
    }

    pub fn start(
        id: Id,
        arguments: &Value,
        bot: i64,
        base: &str,
        token: &str,
        seconds: u32,
    ) -> Result<Self, Value> {
        let failed = || json!({"state":"failed"});
        let (chat, topic) = route(arguments, bot).map_err(|_| failed())?;
        let reply = part_reply(arguments).map_err(|_| failed())?;
        let part = without_reply(&arguments["part"]);
        let text = plain_text(&part).map_err(|_| failed())?;
        if text.chars().count() > TEXT_LIMIT || arguments["part_ordinal"].as_u64().is_none() {
            return Err(failed());
        }
        let named = mentions::read(arguments, text).map_err(|_| failed())?;
        // Plain text has no parse_mode. Telegram displays the original literal characters.
        let mut payload = json!({"chat_id":chat, "text":text});
        if !named.is_empty() {
            payload["text"] = json!(mentions::html(text, &named));
            payload["parse_mode"] = json!("HTML");
        }
        if let Some(topic) = topic {
            payload["message_thread_id"] = topic.into();
        }
        if let Some(message) = reply {
            payload["reply_parameters"] =
                json!({"message_id":message,"allow_sending_without_reply":false});
        }
        let url = format!("{base}/bot{token}/sendMessage");
        let transfer = transport::start_with_timeout(&url, Some(&payload), 128 * 1024, seconds)
            .map_err(|_| json!({"state":"unknown"}))?;
        Ok(Self {
            id,
            receipt: Receipt::Message {
                bot,
                chat: chat.into(),
                topic,
                kind: "text",
                reply,
            },
            transfer,
        })
    }

    pub fn upload(
        id: Id,
        args: &Value,
        bot: i64,
        base: &str,
        mime: &str,
        bytes: Vec<u8>,
        seconds: u32,
    ) -> Result<Self, Error> {
        let (chat, topic) = route(args, bot)?;
        let reply = part_reply(args)?;
        let part = without_reply(&args["part"]);
        // Validate again at dispatch before passing any name to the native API.
        let mut message = json!({"artifact_id":args["media"]["artifact_id"],"attachment_kind":part["kind"],"name":part["name"]});
        if let Some(caption) = part.get("caption") {
            message["text"] = caption.clone();
        }
        if let Some(sticker) = part.get("sticker") {
            message["sticker"] = sticker.clone();
        }
        let checked = crate::attachment::part(&json!({"media":args["media"],"message":message}))?;
        if checked != part {
            return Err("attachment part changed".into());
        }
        let caption = part["caption"].as_str();
        let named = mentions::read(args, caption.unwrap_or_default())?;
        let linked = caption
            .filter(|_| !named.is_empty())
            .map(|text| mentions::html(text, &named));
        let sticker = part["sticker"].as_str();
        let mime = sticker.unwrap_or(mime);
        let (method, field) = native(part["kind"].as_str(), sticker.is_some(), mime)?;
        let transfer = transport::upload(
            base,
            method,
            field,
            chat,
            topic,
            part["name"].as_str().ok_or("missing name")?,
            mime,
            linked.as_deref().or(caption),
            linked.is_some(),
            reply,
            bytes,
            seconds,
        )?;
        Ok(Self {
            id,
            receipt: Receipt::Message {
                bot,
                chat: chat.into(),
                topic,
                kind: field,
                reply,
            },
            transfer,
        })
    }

    pub fn ready(&mut self) -> bool {
        self.transfer.ready().unwrap_or(true)
    }

    pub fn finish(self) -> Value {
        let Ok((status, bytes)) = self.transfer.response() else {
            return json!({"state":"unknown"});
        };
        let Ok(response) = serde_json::from_slice::<Value>(&bytes) else {
            return json!({"state":"unknown"});
        };
        if (400..500).contains(&status)
            && response["ok"] == false
            && response["error_code"].as_u64() == Some(u64::from(status))
        {
            return json!({"state":"failed"});
        }
        if status != 200 || response["ok"] != true {
            return json!({"state":"unknown"});
        }
        match self.receipt {
            Receipt::Recall if response["result"] == true => json!({"state":"confirmed"}),
            Receipt::Message { bot, chat, topic, kind, reply } => {
                let message = &response["result"];
                // Some Bot API responses omit optional metadata. Never bind a
                // contradictory response to this part, even for the same chat.
                if message.get("from").is_some_and(|sender| sender["id"] != bot)
                    || message.get("message_thread_id").is_some_and(|id| {
                        topic.is_none() || id.as_i64() != topic
                    })
                    || message.get("reply_to_message").is_some_and(|target| {
                        reply.is_some() && target["message_id"].as_i64() != reply
                    })
                    || ["text", "photo", "document", "animation", "sticker", "video", "audio"]
                        .iter()
                        .any(|&field| field != kind && message.get(field).is_some()
                            // Telegram also includes a document for animations.
                            && !(kind == "animation" && field == "document"))
                {
                    return json!({"state":"unknown"});
                }
                if message["chat"]["id"]
                    .as_i64()
                    .is_some_and(|id| id.to_string() == chat)
                    && let Some(id) = message["message_id"].as_i64().filter(|v| *v > 0)
                {
                    return json!({"state":"confirmed","locator":format!("{chat}:{id}")});
                }
                json!({"state":"unknown"})
            }
            Receipt::Recall => json!({"state":"unknown"}),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn recall_keeps_the_original_bot_and_native_message() {
        let original = json!({"event_id":31,"execution":"original-root","operation":"original-part","native_id":"-15:9"});
        let request = json!({"route":{"bot":"101","chat":"-15","topic":"7"},"original":original});
        assert_eq!(
            recall_payload(&request, 101).unwrap(),
            json!({"chat_id":"-15","message_id":9})
        );
        assert!(recall_payload(&request, 102).is_err());
        for native in ["8:9", "-15:0", "-15:09", "-15:9:10"] {
            let mut changed = request.clone();
            changed["original"]["native_id"] = json!(native);
            assert!(recall_payload(&changed, 101).is_err());
        }
        for key in ["event_id", "execution", "operation"] {
            let mut changed = request.clone();
            changed["original"].as_object_mut().unwrap().remove(key);
            assert!(recall_payload(&changed, 101).is_err());
        }
    }
    #[test]
    fn binds_the_original_reply_only_to_the_first_part() {
        let reply = json!({"event_id":31,"native_id":"-15:9"});
        let request = json!({"route":{"bot":"101","chat":"-15","topic":"7"},
            "message":{"text":"雪".repeat(4097),"reply_to_event_id":31},"reply":reply});
        let planned = plan(&request, 101).unwrap();
        assert_eq!(planned["parts"][0]["reply"], reply);
        assert!(planned["parts"][1].get("reply").is_none());
        let mut dispatch = json!({"route":request["route"],"part":planned["parts"][0],"reply":reply,"part_ordinal":0});
        assert_eq!(part_reply(&dispatch).unwrap(), Some(9));
        dispatch["part_ordinal"] = json!(1);
        assert!(part_reply(&dispatch).is_err());
        for native in ["8:9", "-15:0", "-15:09", "-15:9:10"] {
            let mut changed = request.clone();
            changed["reply"]["native_id"] = json!(native);
            assert!(plan(&changed, 101).is_err());
        }
        let mut changed = request.clone();
        changed["message"]["reply_to_event_id"] = json!(32);
        assert!(plan(&changed, 101).is_err());
        assert!(plan(&request, 102).is_err());
        dispatch["part_ordinal"] = json!(0);
        dispatch["part"]["reply"]["native_id"] = json!("-15:10");
        assert!(part_reply(&dispatch).is_err());
    }
    #[test]
    fn preserves_caption_then_text_with_one_immutable_attachment() {
        let text = format!("{}🌨{}", "雪".repeat(1023), "a".repeat(4097));
        let media = json!({"artifact_id":"selected","version":"a".repeat(64)});
        let request = json!({"route":{"bot":"101","chat":"-15","topic":"7"},
            "message":{"artifact_id":"selected","attachment_kind":"file","name":"source.bin","text":text},"media":media});
        let parts = plan(&request, 101).unwrap();
        let parts = parts["parts"].as_array().unwrap();
        assert_eq!(parts.len(), 3);
        assert_eq!(parts[0]["media"], media);
        assert_eq!(parts[0]["caption"].as_str().unwrap().chars().count(), 1024);
        assert_eq!(parts[1]["text"].as_str().unwrap().len(), 4096);
        assert_eq!(parts[2]["text"], "a");
        assert!(parts[1..].iter().all(|part| part.get("media").is_none()));
        let joined = format!(
            "{}{}{}",
            parts[0]["caption"].as_str().unwrap(),
            parts[1]["text"].as_str().unwrap(),
            parts[2]["text"].as_str().unwrap()
        );
        assert_eq!(joined, text);
        assert!(plan(&request, 102).is_err());
    }
    #[test]
    fn a_name_at_the_edge_of_a_message_goes_whole_into_the_next() {
        let text = format!("{}@Ice", "雪".repeat(4094));
        let at = text.find('@').unwrap();
        let named = json!([{"start":at,"end":text.len(),"native":"42"}]);
        let mut asked = json!({"route":{"bot":"101","chat":"-15"},"message":{"text":text},"mentions":named});
        let parts = plan(&asked, 101).unwrap();
        assert_eq!(parts["parts"][1], json!({"text":"@Ice"}));
        asked["mentions"][0]["start"] = json!(at + 1);
        assert!(plan(&asked, 101).is_err());
    }
    #[test]
    fn preserves_unicode_and_rejects_unsupported_parts_before_dispatch() {
        let text = format!("{}🌨&", "雪".repeat(4095));
        let mut a = json!({"route":{"bot":"101","chat":"-15","topic":"7"},"message":{"text":text}});
        let parts = plan(&a, 101).unwrap();
        assert_eq!(
            parts["parts"][0]["text"].as_str().unwrap().chars().count(),
            4096
        );
        assert_eq!(parts["parts"][1]["text"], "&");
        assert!(plan(&a, 102).is_err());
        a["message"]["reply_to_event_id"] = 7.into();
        assert!(plan(&a, 101).is_err());
    }
}
