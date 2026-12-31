//! `desktop-pair`: the owner's Person, their administrator right and one code for Yuki Desktop.
//! The caller chooses the request ids and sends the same ones again after a lost reply. The Host
//! keeps a receipt for each, so a repeated step returns its first result. It shows a code only once:
//! when the reply that held it was lost, a new code is asked for, and the lost one just expires.
use super::desktop::uuid4;
use crate::Error;
use serde::Deserialize;
use serde_json::{Value, json};
use std::io;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Pairing {
    display_name: String,
    person_request_id: String,
    #[serde(default)]
    superuser_request_id: Option<String>,
    pair_request_id: String,
    #[serde(default)]
    person_id: Option<String>,
}

/// Sends one Admin request: method, path under /admin/v1/ and body; gives status and reply.
pub(super) type Admin<'a> = &'a dyn Fn(&str, &str, Option<&Value>) -> io::Result<(u16, Value)>;

fn identifier(value: &str) -> Result<String, Error> {
    let value = value.to_ascii_lowercase();
    let valid = value.len() == 36
        && value.bytes().enumerate().all(|(at, b)| match at {
            8 | 13 | 18 | 23 => b == b'-',
            _ => b.is_ascii_hexdigit(),
        });
    if valid {
        Ok(value)
    } else {
        Err("配对请求无效：标识必须是 UUID".into())
    }
}

fn data(path: &str, status: u16, reply: &Value) -> Result<Value, Error> {
    if (200..300).contains(&status) && !reply["data"].is_null() {
        return Ok(reply["data"].clone());
    }
    let code = reply["problem"]["code"]
        .as_str()
        .filter(|code| {
            code.len() <= 64
                && code
                    .bytes()
                    .all(|b| b.is_ascii_alphanumeric() || b"_.-".contains(&b))
        })
        .unwrap_or("no reason given");
    Err(format!("管理接口拒绝 {path}：HTTP {status}（{code}）").into())
}

pub(super) fn read(admin: Admin, path: &str) -> Result<Value, Error> {
    let (status, reply) = admin("GET", path, None).map_err(|_| "Bot 管理接口没有响应")?;
    data(path, status, &reply)
}

pub(super) fn change(admin: Admin, path: &str, id: &str, mut body: Value) -> Result<Value, Error> {
    body["request_id"] = json!(id);
    match admin("POST", path, Some(&body)) {
        Ok((status, reply)) if status < 500 => data(path, status, &reply),
        _ => Err(format!("request {id} unconfirmed; query `admin operation {id}`").into()),
    }
}

fn confirmed(result: Value, id: &str) -> Result<Value, Error> {
    if result["success"] == true {
        Ok(result)
    } else {
        Err(format!("request remains unconfirmed; query `admin operation {id}`").into())
    }
}

pub(super) fn pair(input: &str, admin: Admin) -> Result<Value, Error> {
    // The parser's message may quote a submitted value.
    let body: Pairing = serde_json::from_str(input).map_err(|_| "配对请求无效")?;
    let creation = identifier(&body.person_request_id)?;
    let pairing = identifier(&body.pair_request_id)?;
    let grant = body
        .superuser_request_id
        .as_deref()
        .map(identifier)
        .transpose()?;
    let person = match &body.person_id {
        Some(person) => identifier(person)?,
        None => {
            let wanted = json!({"expected_revision":0,"display_name":body.display_name});
            let created = change(admin, "persons", &creation, wanted)?;
            identifier(
                confirmed(created, &creation)?["resource_id"]
                    .as_str()
                    .ok_or("管理接口没有返回 Person")?,
            )?
        }
    };
    let current = read(admin, &format!("persons/{person}"))?;
    if let Some(id) = grant {
        // A repeated grant must carry the revision it was first sent with.
        let path = format!("operations/{id}");
        let (status, reply) = admin("GET", &path, None).map_err(|_| "Bot 管理接口没有响应")?;
        let revision = if status == 404 {
            current["revision"].clone()
        } else {
            data(&path, status, &reply)?["expected_revision"].clone()
        };
        let path = format!("persons/{person}/superuser/grant");
        let granted = change(admin, &path, &id, json!({"expected_revision":revision}))?;
        confirmed(granted, &id)?;
    }
    let path = format!("persons/{person}/client-pair");
    let mut issued = change(admin, &path, &pairing, json!({"purpose":"chat"}))?;
    if issued["code"].is_null() {
        issued = change(admin, &path, &uuid4()?, json!({"purpose":"chat"}))?;
    }
    if issued["code"].as_str().is_none_or(str::is_empty) {
        return Err("管理接口没有返回配对码；没有完成配对".into());
    }
    let mut result = json!({"person_id":person});
    for (name, value) in issued.as_object().ok_or("管理接口没有返回配对码")? {
        result[name.as_str()] = value.clone();
    }
    Ok(result)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::{cell::RefCell, collections::BTreeMap};

    const PERSON: &str = "11111111-1111-4111-8111-111111111111";
    const CREATE: &str = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";
    const GRANT: &str = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb";
    const PAIR: &str = "cccccccc-cccc-4ccc-8ccc-cccccccccccc";

    /// The Host's receipts in small: an effect happens once for each request id.
    #[derive(Default)]
    struct Host {
        receipts: BTreeMap<String, (Value, Value)>,
        effects: Vec<String>,
        revision: u64,
        lose: Option<&'static str>,
    }

    impl Host {
        fn answer(
            &mut self,
            method: &str,
            path: &str,
            body: Option<&Value>,
        ) -> io::Result<(u16, Value)> {
            if method == "GET" {
                let Some(id) = path.strip_prefix("operations/") else {
                    return Ok((200, json!({"data":{"revision":self.revision}})));
                };
                return Ok(match self.receipts.get(id) {
                    Some((body, _)) => (
                        200,
                        json!({"data":{"expected_revision":body["expected_revision"]}}),
                    ),
                    None => (404, json!({"problem":{"code":"not_found"}})),
                });
            }
            let body = body.unwrap().clone();
            let id = body["request_id"].as_str().unwrap().to_owned();
            let result = match self.receipts.get(&id) {
                Some((first, _)) if *first != body => {
                    return Ok((409, json!({"problem":{"code":"request_conflict"}})));
                }
                Some((_, result)) => result.clone(),
                None => {
                    self.effects.push(path.to_owned());
                    self.revision += 1;
                    let (result, kept) = if path.ends_with("client-pair") {
                        let made = |code: Value| json!({"code_id":"c","code":code,"replay":false});
                        (made(json!("one-time")), made(Value::Null))
                    } else {
                        let done = json!({"success":true,"resource_id":PERSON});
                        (done.clone(), done)
                    };
                    self.receipts.insert(id, (body, kept));
                    result
                }
            };
            if self.lose.is_some_and(|lost| path.ends_with(lost)) {
                self.lose = None;
                return Err(io::ErrorKind::UnexpectedEof.into());
            }
            Ok((200, json!({"data":result})))
        }
    }

    fn input() -> String {
        json!({"display_name":"Owner","person_request_id":CREATE,"superuser_request_id":GRANT,
            "pair_request_id":PAIR})
        .to_string()
    }

    #[test]
    fn a_rerun_after_any_lost_reply_creates_and_grants_once() {
        for lost in [None, Some("persons"), Some("grant"), Some("client-pair")] {
            let host = RefCell::new(Host {
                lose: lost,
                ..Host::default()
            });
            let admin = |method: &str, path: &str, body: Option<&Value>| {
                host.borrow_mut().answer(method, path, body)
            };
            let first = pair(&input(), &admin);
            if lost.is_some() {
                let error = first.unwrap_err().to_string();
                assert!(error.contains("unconfirmed"), "{error}");
            } else {
                assert_eq!(first.unwrap()["code"], "one-time");
            }
            let again = pair(&input(), &admin).unwrap();
            assert_eq!(again["person_id"], PERSON);
            let effects = host.borrow().effects.clone();
            let mut expected = vec![
                "persons".to_owned(),
                format!("persons/{PERSON}/superuser/grant"),
                format!("persons/{PERSON}/client-pair"),
            ];
            // The first code was shown, or lost with its reply: only another one is of use.
            if matches!(lost, None | Some("client-pair")) {
                expected.push(format!("persons/{PERSON}/client-pair"));
            }
            assert_eq!(again["code"], "one-time");
            assert_eq!(effects, expected);
        }
    }

    #[test]
    fn a_host_that_shows_no_code_is_no_success() {
        let silent = |method: &str, _: &str, _: Option<&Value>| -> io::Result<(u16, Value)> {
            Ok(match method {
                "GET" => (200, json!({"data":{"revision":1,"expected_revision":0}})),
                _ => (
                    200,
                    json!({"data":{"success":true,"resource_id":PERSON,"code":null}}),
                ),
            })
        };
        assert!(pair(&input(), &silent).is_err());
    }

    #[test]
    fn a_known_person_is_not_created_and_a_grant_is_optional() {
        let host = RefCell::new(Host::default());
        let admin = |method: &str, path: &str, body: Option<&Value>| {
            host.borrow_mut().answer(method, path, body)
        };
        let body = json!({"display_name":"Owner","person_request_id":CREATE,"pair_request_id":PAIR,
            "person_id":PERSON});
        assert_eq!(pair(&body.to_string(), &admin).unwrap()["code"], "one-time");
        assert_eq!(host.borrow().effects.len(), 1);
    }

    #[test]
    fn a_refusal_names_the_hosts_reason_and_bad_input_sends_nothing() {
        let refused = |_: &str, _: &str, _: Option<&Value>| -> io::Result<(u16, Value)> {
            Ok((403, json!({"problem":{"code":"forbidden"}})))
        };
        let error = pair(&input(), &refused).unwrap_err().to_string();
        assert!(error.contains("403") && error.contains("forbidden"));
        let unused = |_: &str, _: &str, _: Option<&Value>| -> io::Result<(u16, Value)> {
            panic!("nothing may be sent")
        };
        for body in [
            input().replace(PAIR, "not-an-id"),
            input().replace("display_name", "name"),
        ] {
            assert!(pair(&body, &unused).is_err());
        }
    }
}
