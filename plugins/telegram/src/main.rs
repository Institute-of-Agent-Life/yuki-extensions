mod activity;
mod attachment;
mod ingress;
mod media;
mod mentions;
mod receipts;
mod social;
mod transport;

use serde_json::{Value, json};
use std::{
    collections::VecDeque,
    env, fs,
    io::{self, Write},
    path::{Path, PathBuf},
    sync::mpsc::{self, Receiver, RecvTimeoutError},
    thread,
    time::{Duration, Instant},
};
use yuki_plugin_sdk::{
    Binding, Id, Peer, Received,
    host::{Calls, Incoming},
    read_frame,
};

type Error = Box<dyn std::error::Error>;

fn emit(out: &mut impl Write, msg: &Value) -> Result<(), Error> {
    writeln!(out, "{msg}")?;
    Ok(out.flush()?)
}

/// Frames of the Host's, each with when it came: the time a question may take runs from there, whatever the loop is
/// doing then.
type HostInput = Receiver<(Instant, io::Result<Vec<u8>>)>;

/// More than the questions the Host has open at once, so that none waits unseen in the pipe.
const FRAMES: usize = 256;

fn host_input() -> HostInput {
    frames(io::BufReader::new(io::stdin()))
}

fn frames(mut input: impl io::BufRead + Send + 'static) -> HostInput {
    let (tx, rx) = mpsc::sync_channel(FRAMES);
    thread::spawn(move || {
        loop {
            match read_frame(&mut input) {
                Ok(Some(frame)) => {
                    if tx.send((Instant::now(), Ok(frame))).is_err() {
                        break;
                    }
                }
                Ok(None) => break,
                Err(error) => {
                    let _ = tx.send((Instant::now(), Err(error)));
                    break;
                }
            }
        }
    });
    rx
}

fn frame(input: &HostInput) -> Result<Vec<u8>, Error> {
    Ok(input.recv()?.1?)
}

/// What this installation may do with this Host.
struct Allowed {
    media: bool,
    send: bool,
    activity: bool,
    recall: bool,
    mentions: bool,
}

fn initialize(
    input: &HostInput,
    out: &mut impl Write,
) -> Result<(Calls, String, Allowed), Error> {
    let binding: Binding = serde_json::from_str(&env::var("YUKI_PLUGIN_BINDING")?)?;
    let namespace = binding.namespace.clone();
    let media_grant = binding.grants.iter().any(|g| g == "gateway.media");
    let recall_grant = binding.grants.iter().any(|g| g == "gateway.recall");
    let send_grant = binding.grants.iter().any(|g| g == "gateway.send");
    // The Host hands over whom a text names only to a gateway that can be asked to forget them.
    let erasure_grant = binding.grants.iter().any(|g| g == "forget.owner");
    let activity_grant = binding.grants.iter().any(|g| g == "gateway.activity");
    let offer = binding.offer();
    let mut peer = Peer::new(binding)?;
    emit(out, &peer.request(Id::Number(1), offer)?)?;
    loop {
        let raw = frame(input)?;
        match peer.receive(&raw)? {
            Received::Reply(reply) => emit(out, &reply)?,
            Received::Response { result: Ok(_), .. } => {
                let reply: Value = serde_json::from_slice(&raw)?;
                let init = &reply["result"];
                let media = media_grant
                    && init["method_revisions"].as_array().is_some_and(|ms| {
                        ms.iter()
                            .any(|m| m["name"] == "gateway.media" && m["revision"] == 1)
                    });
                let send = send_grant
                    && ["gateway.plan_send", "gateway.dispatch_part"]
                        .iter()
                        .all(|method| {
                            init["method_revisions"].as_array().is_some_and(|ms| {
                                ms.iter()
                                    .any(|m| m["name"] == *method && m["revision"] == 1)
                            })
                        });
                let activity = activity_grant
                    && init["method_revisions"].as_array().is_some_and(|ms| {
                        ms.iter()
                            .any(|m| m["name"] == "gateway.activity" && m["revision"] == 1)
                    });
                let recall = recall_grant && init["method_revisions"].as_array().is_some_and(|ms| {
                    ms.iter().any(|m| m["name"] == "gateway.recall" && m["revision"] == 1)
                });
                let mentions = send && erasure_grant && init["method_revisions"].as_array().is_some_and(|ms| {
                    ms.iter().any(|m| m["name"] == "gateway.read_mentions" && m["revision"] == 1)
                });
                let allowed = Allowed { media, send, activity, recall, mentions };
                return Ok((Calls::negotiated(init)?, namespace, allowed));
            }
            Received::Response { result: Err(_), .. } => return Err("initialize refused".into()),
            Received::Notification => {}
        }
    }
}

fn request(
    base: &str,
    token: &str,
    method: &str,
    params: &Value,
) -> Result<transport::Request, Error> {
    transport::start(
        &format!("{base}/bot{token}/{method}"),
        Some(params),
        16 * 1024 * 1024,
    )
}

fn api(base: &str, token: &str, method: &str, params: &Value) -> Result<Value, Error> {
    result(request(base, token, method, params)?.finish()?)
}

fn result(raw: Vec<u8>) -> Result<Value, Error> {
    let response: Value = serde_json::from_slice(&raw)?;
    if response["ok"] != true {
        return Err("Telegram API rejected call".into());
    }
    Ok(response["result"].clone())
}

fn commit_cursor(dir: &Path, cursor: &Path, offset: i64) -> Result<(), Error> {
    let tmp = cursor.with_extension("next");
    let mut f = fs::File::create(&tmp)?;
    writeln!(f, "{offset}")?;
    f.sync_all()?;
    drop(f);
    fs::rename(tmp, cursor)?;
    #[cfg(unix)]
    fs::File::open(dir)?.sync_all()?;
    #[cfg(not(unix))]
    let _ = dir;
    Ok(())
}

/// Deliveries under way at once, and those that wait for one of them to end.
const DELIVERING: usize = 4;
const WAITING: usize = 32;
/// All that one question of the Host's may take, its wait for a turn, the file's pages and Telegram together. The Host
/// counts a gateway as lost after sixty seconds without the answer, so it has one before.
const PATIENCE: Duration = Duration::from_secs(50);
/// With less than this left a request to Telegram is not begun, and the answer says so.
const LEAST: Duration = Duration::from_secs(5);

/// The seconds left for Telegram, if they are enough to begin.
fn left(since: Instant) -> Option<u32> {
    let left = PATIENCE.saturating_sub(since.elapsed());
    (left >= LEAST).then(|| u32::try_from(left.as_secs()).unwrap_or_default())
}

/// Whether that time is over, also for what is with Telegram already.
fn spent(since: Instant) -> bool {
    since.elapsed() >= PATIENCE
}

/// Whether what depends on the messages `own` goes when `forgotten` do. Where either is not said, it does.
fn touched(own: &Value, forgotten: &Value) -> bool {
    match (own.as_array(), forgotten.as_array()) {
        (Some(own), Some(forgotten)) => own.iter().any(|source| forgotten.contains(source)),
        _ => true,
    }
}

/// One operation of the Host's under its durable claim.
struct Delivery {
    claim: receipts::Claim,
    stage: Stage,
    since: Instant,
    sources: Value,
}
enum Stage {
    /// The Host is handing over whom the text names.
    Naming(mentions::Reading),
    /// The Host is handing over the file's pages.
    Reading(attachment::Read),
    /// Telegram has the request.
    Sending(social::Pending),
}
impl Stage {
    /// Asks the Host for the next page of what this stage reads.
    fn ask(&self, calls: &mut Calls, out: &mut impl Write) -> Result<(), Error> {
        let request = match self {
            Self::Naming(reading) => {
                calls.request(reading.request_id(), "gateway.read_mentions", reading.next())?
            }
            Self::Reading(read) => calls.request(read.request_id(), "media.open", read.next())?,
            Self::Sending(_) => return Ok(()),
        };
        emit(out, &request)
    }
}
/// A plan that waits for whom its text names.
struct Planning {
    reading: mentions::Reading,
    since: Instant,
    sources: Value,
}
struct Waiting {
    id: Id,
    method: String,
    params: Value,
    since: Instant,
    /// The messages it depends on, null when the Host does not say.
    sources: Value,
}

struct Gateway<'a> {
    namespace: &'a str,
    bot: i64,
    base: &'a str,
    token: &'a str,
    allowed: Allowed,
    directory: &'a Path,
    activity: activity::Activity,
    deliveries: Vec<Delivery>,
    waiting: VecDeque<Waiting>,
    plans: Vec<Planning>,
    media: media::Media,
}

fn answer(out: &mut impl Write, id: &Id, result: &Value) -> Result<(), Error> {
    emit(out, &json!({"jsonrpc":"2.0","id":id,"result":result}))
}
fn no_media(out: &mut impl Write, id: &Id, why: &Error) -> Result<(), Error> {
    let (code, message) = if why.is::<media::Busy>() {
        (-32005, "Telegram gateway busy")
    } else {
        (-32000, "Telegram media unavailable")
    };
    emit(out, &json!({"jsonrpc":"2.0","id":id,"error":{"code":code,"message":message}}))
}

fn no_plan(out: &mut impl Write, id: &Id) -> Result<(), Error> {
    emit(out, &json!({"jsonrpc":"2.0","id":id,"error":{"code":-32602,"message":"unsupported original Telegram delivery"}}))
}

impl Gateway<'_> {
    /// Takes up one part or recall, now or when another has ended. The same operation again reads its durable
    /// receipt, also while it is under way.
    fn deliver(
        &mut self,
        asked: Waiting,
        calls: &mut Calls,
        out: &mut impl Write,
    ) -> Result<(), Error> {
        let Waiting { id, method, params, since, sources } = asked;
        let full = self.deliveries.len() >= DELIVERING;
        let claim = match receipts::Claim::begin(
            self.directory, self.namespace, self.bot, &method, &params, full,
        )? {
            Ok(claim) => claim,
            Err(result) if result.is_null() => {
                if self.waiting.len() >= WAITING {
                    return answer(out, &id, &json!({"state":"failed"}));
                }
                self.waiting.push_back(Waiting { id, method, params, since, sources });
                return Ok(());
            }
            Err(result) => return answer(out, &id, &result),
        };
        let begun = if method == "gateway.recall" {
            match left(since) {
                Some(seconds) => social::Pending::recall(
                    id.clone(), &params["arguments"], self.bot, self.base, self.token, seconds,
                )
                .map(Stage::Sending),
                None => Err(json!({"state":"failed"})),
            }
        } else {
            self.begin(&id, params, since)
        };
        self.enter(&id, claim, begun, since, sources, calls, out)
    }
    /// The next stage of a part: whom it names, its file's pages, then Telegram.
    fn begin(&self, id: &Id, params: Value, since: Instant) -> Result<Stage, Value> {
        let failed = || json!({"state":"failed"});
        let seconds = left(since).ok_or_else(failed)?;
        if self.allowed.mentions && mentions::Reading::wanted(&params) {
            mentions::Reading::new(id.clone(), params)
                .map(Stage::Naming)
                .map_err(|_| failed())
        } else if !params["arguments"]["media"].is_null() {
            attachment::Read::new(id.clone(), params)
                .map(Stage::Reading)
                .map_err(|_| failed())
        } else {
            social::Pending::start(id.clone(), &params["arguments"], self.bot, self.base, self.token, seconds)
                .map(Stage::Sending)
        }
    }
    #[allow(clippy::too_many_arguments)]
    fn enter(
        &mut self,
        id: &Id,
        claim: receipts::Claim,
        begun: Result<Stage, Value>,
        since: Instant,
        sources: Value,
        calls: &mut Calls,
        out: &mut impl Write,
    ) -> Result<(), Error> {
        match begun {
            Ok(stage) => {
                stage.ask(calls, out)?;
                self.deliveries.push(Delivery { claim, stage, since, sources });
                Ok(())
            }
            Err(result) => {
                claim.save(&result)?;
                answer(out, id, &result)
            }
        }
    }
    /// The next page of whom a part names; after the last one the part goes on.
    fn named(
        &mut self,
        index: usize,
        page: Result<Value, Error>,
        calls: &mut Calls,
        out: &mut impl Write,
    ) -> Result<(), Error> {
        let Delivery { claim, stage, since, sources } = self.deliveries.remove(index);
        let Stage::Naming(mut reading) = stage else {
            return Err("unexpected page of mentions".into());
        };
        let id = reading.id.clone();
        let begun = match page.and_then(|page| reading.receive(&page)) {
            Ok(false) => Ok(Stage::Naming(reading)),
            Ok(true) => reading
                .finish()
                .map_err(|_| json!({"state":"failed"}))
                .and_then(|params| self.begin(&id, params, since)),
            Err(_) => Err(json!({"state":"failed"})),
        };
        self.enter(&id, claim, begun, since, sources, calls, out)
    }
    /// How a text is divided, once it is known whom it names.
    fn plan(&self, id: &Id, params: &Value, out: &mut impl Write) -> Result<(), Error> {
        match social::plan(&params["arguments"], self.bot) {
            Ok(plan) => answer(out, id, &plan),
            Err(_) => no_plan(out, id),
        }
    }
    fn planned(
        &mut self,
        index: usize,
        page: Result<Value, Error>,
        calls: &mut Calls,
        out: &mut impl Write,
    ) -> Result<(), Error> {
        let Planning { mut reading, since, sources } = self.plans.remove(index);
        let id = reading.id.clone();
        match page.and_then(|page| reading.receive(&page)) {
            Ok(false) => {
                let request = calls.request(reading.request_id(), "gateway.read_mentions", reading.next())?;
                emit(out, &request)?;
                self.plans.push(Planning { reading, since, sources });
                Ok(())
            }
            Ok(true) => match reading.finish() {
                Ok(params) => self.plan(&id, &params, out),
                Err(_) => no_plan(out, &id),
            },
            Err(_) => no_plan(out, &id),
        }
    }
    /// The next page of a file on its way out; with the last one it goes to Telegram.
    fn page(
        &mut self,
        index: usize,
        page: Result<Value, Error>,
        calls: &mut Calls,
        out: &mut impl Write,
    ) -> Result<(), Error> {
        let Delivery { claim, stage, since, sources } = self.deliveries.remove(index);
        let Stage::Reading(mut read) = stage else {
            return Err("unexpected attachment page".into());
        };
        let id = read.dispatch.clone();
        match page.and_then(|page| read.receive(page)) {
            Ok(false) => {
                emit(out, &calls.request(read.request_id(), "media.open", read.next())?)?;
                self.deliveries.push(Delivery { claim, stage: Stage::Reading(read), since, sources });
                return Ok(());
            }
            Ok(true) => {
                let (args, mime, bytes) = read.into_upload()?;
                if let Some(seconds) = left(since)
                    && let Ok(request) =
                        social::Pending::upload(id.clone(), &args, self.bot, self.base, &mime, bytes, seconds)
                {
                    self.deliveries.push(Delivery { claim, stage: Stage::Sending(request), since, sources });
                    return Ok(());
                }
            }
            Err(_) => {}
        }
        let failed = json!({"state":"failed"});
        claim.save(&failed)?;
        answer(out, &id, &failed)
    }
    fn callback(
        &mut self,
        incoming: Incoming,
        since: Instant,
        calls: &mut Calls,
        out: &mut impl Write,
    ) -> Result<(), Error> {
        match incoming {
            Incoming::Notification { method, params } => {
                if self.allowed.activity && method == "gateway.activity" {
                    self.activity.receive(&params, self.bot, Instant::now());
                }
                Ok(())
            }
            Incoming::Result { id, method, result } if method == "media.open" => {
                let asked = self.deliveries.iter().position(
                    |d| matches!(&d.stage, Stage::Reading(read) if read.request_id() == id),
                );
                match asked {
                    Some(index) => {
                        let page = result.map_err(|_| "original attachment unavailable".into());
                        self.page(index, page, calls, out)
                    }
                    // Late, for a delivery that was given up.
                    None => Ok(()),
                }
            }
            Incoming::Result { id, method, result } if method == "gateway.read_mentions" => {
                let page = result.map_err(|_| "whom the text names is unavailable".into());
                if let Some(index) = self.plans.iter().position(|p| p.reading.request_id() == id) {
                    return self.planned(index, page, calls, out);
                }
                let asked = self.deliveries.iter().position(
                    |d| matches!(&d.stage, Stage::Naming(reading) if reading.request_id() == id),
                );
                match asked {
                    Some(index) => self.named(index, page, calls, out),
                    // Late, for what was given up.
                    None => Ok(()),
                }
            }
            Incoming::Result { .. } => Err("unexpected gateway receipt".into()),
            Incoming::Call { id, method, mut params } => {
                if method == "forget.request" {
                    // A forgotten source must not leave readable bytes or a live upload, and what does not depend
                    // on it goes on. Dropping a transfer waits for curl and its bounded pipe to close.
                    let forgotten = &params["sources"];
                    for asked in self.media.forget(forgotten) {
                        no_media(out, &asked, &"original message forgotten".into())?;
                    }
                    self.activity.clear();
                    for delivery in std::mem::take(&mut self.deliveries) {
                        if !touched(&delivery.sources, forgotten) {
                            self.deliveries.push(delivery);
                            continue;
                        }
                        let Delivery { claim, stage, .. } = delivery;
                        match stage {
                            Stage::Naming(mentions::Reading { id, .. })
                            | Stage::Reading(attachment::Read { dispatch: id, .. }) => {
                                claim.save(&json!({"state":"failed"}))?;
                                answer(out, &id, &json!({"state":"failed"}))?;
                            }
                            // Its claim already says unknown.
                            Stage::Sending(upload) => {
                                let dispatch = upload.id.clone();
                                drop(upload);
                                answer(out, &dispatch, &json!({"state":"unknown"}))?;
                            }
                        }
                    }
                    for planning in std::mem::take(&mut self.plans) {
                        if touched(&planning.sources, forgotten) {
                            no_plan(out, &planning.reading.id)?;
                        } else {
                            self.plans.push(planning);
                        }
                    }
                    for waiting in std::mem::take(&mut self.waiting) {
                        if touched(&waiting.sources, forgotten) {
                            answer(out, &waiting.id, &json!({"state":"failed"}))?;
                        } else {
                            self.waiting.push_back(waiting);
                        }
                    }
                    return emit(
                        out,
                        &json!({"jsonrpc":"2.0","id":id,"result":{
                        "key":params["key"],"watermark":params["watermark"],
                        "proof":"volatile-media-cleared-and-upload-pipe-closed"}}),
                    );
                }
                if self.allowed.send && method == "gateway.plan_send" {
                    if !self.allowed.mentions || !mentions::Reading::wanted(&params) {
                        return self.plan(&id, &params, out);
                    }
                    let sources = params["arguments"]["sources"].clone();
                    let reading = match mentions::Reading::new(id.clone(), params) {
                        Ok(reading) if self.plans.len() < WAITING => reading,
                        _ => return no_plan(out, &id),
                    };
                    let request = calls.request(reading.request_id(), "gateway.read_mentions", reading.next())?;
                    emit(out, &request)?;
                    self.plans.push(Planning { reading, since, sources });
                    return Ok(());
                }
                if self.allowed.send
                    && matches!(method.as_str(), "gateway.dispatch_part" | "gateway.recall")
                {
                    if method == "gateway.recall" && !self.allowed.recall {
                        return emit(out,&json!({"jsonrpc":"2.0","id":id,"result":{"state":"failed"}}));
                    }
                    // Not part of what is sent, and so not of the fingerprint its receipt is found by.
                    let arguments = params["arguments"].as_object_mut();
                    let sources = arguments.and_then(|a| a.remove("sources")).unwrap_or_default();
                    let asked = Waiting { id, method, params, since, sources };
                    return self.deliver(asked, calls, out);
                }
                if self.allowed.media && method == "gateway.media" {
                    return match self.media.page(&id, self.namespace, self.bot, &params, since) {
                        Ok(Some(page)) => answer(out, &id, &page),
                        Ok(None) => Ok(()),
                        Err(why) => no_media(out, &id, &why),
                    };
                }
                emit(out, &json!({"jsonrpc":"2.0","id":id,"error":{"code":-32601,"message":"method_not_found"}}))
            }
        }
    }
    /// Everything under way beside the loop, one step on and without waiting for any of it.
    fn poll_delivery(&mut self, calls: &mut Calls, out: &mut impl Write) -> Result<(), Error> {
        self.activity.tick(self.base, self.token, Instant::now());
        for (id, page) in self.media.poll(self.base, self.token) {
            match page {
                Ok(page) => answer(out, &id, &page)?,
                Err(why) => no_media(out, &id, &why)?,
            }
        }
        let mut index = 0;
        while index < self.deliveries.len() {
            let Delivery { stage, since, .. } = &mut self.deliveries[index];
            let mut lost = false;
            let ended = match stage {
                Stage::Sending(request) => request.ready() || {
                    lost = spent(*since);
                    lost
                },
                // Pages that do not come in time leave nothing of the send with Telegram.
                Stage::Naming(_) | Stage::Reading(_) => left(*since).is_none(),
            };
            if !ended {
                index += 1;
                continue;
            }
            let Delivery { claim, stage, .. } = self.deliveries.remove(index);
            let (id, result) = match stage {
                Stage::Sending(request) if lost => {
                    // It may have arrived, and its claim already says unknown.
                    let id = request.id.clone();
                    drop(request);
                    answer(out, &id, &json!({"state":"unknown"}))?;
                    continue;
                }
                Stage::Sending(request) => (request.id.clone(), request.finish()),
                Stage::Naming(reading) => (reading.id, json!({"state":"failed"})),
                Stage::Reading(read) => (read.dispatch, json!({"state":"failed"})),
            };
            claim.save(&result)?;
            answer(out, &id, &result)?;
        }
        while let Some(index) = self.plans.iter().position(|p| left(p.since).is_none()) {
            no_plan(out, &self.plans.remove(index).reading.id)?;
        }
        while self.waiting.front().is_some_and(|w| left(w.since).is_none()) {
            if let Some(late) = self.waiting.pop_front() {
                answer(out, &late.id, &json!({"state":"failed"}))?;
            }
        }
        while self.deliveries.len() < DELIVERING
            && let Some(next) = self.waiting.pop_front()
        {
            self.deliver(next, calls, out)?;
        }
        Ok(())
    }
    fn tick(
        &mut self,
        input: &HostInput,
        calls: &mut Calls,
        out: &mut impl Write,
    ) -> Result<bool, Error> {
        self.poll_delivery(calls, out)?;
        match input.recv_timeout(Duration::from_millis(25)) {
            Err(RecvTimeoutError::Disconnected) => Ok(false),
            Err(RecvTimeoutError::Timeout) => Ok(true),
            Ok((since, raw)) => {
                self.callback(calls.receive(&raw?)?, since, calls, out)?;
                Ok(true)
            }
        }
    }
}

fn main() -> Result<(), Error> {
    let (input, mut out) = (host_input(), io::stdout().lock());
    let (mut calls, namespace, allowed) = initialize(&input, &mut out)?;
    if env::var("YUKI_PLUGIN_START_MODE").as_deref() == Ok("erasure_only") {
        // All retained media bytes and upload pipes belong to the previous process.
        // A cleanup-only instance acknowledges before opening any Bot connection.
        while let Ok((_, raw)) = input.recv() {
            if let Incoming::Call { id, method, params } = calls.receive(&raw?)? {
                if method != "forget.request" {
                    return Err("unsupported cleanup callback".into());
                }
                emit(
                    &mut out,
                    &json!({"jsonrpc":"2.0","id":id,"result":{
                    "key":params["key"],"watermark":params["watermark"],
                    "proof":"volatile-media-cleared-and-upload-pipe-closed"}}),
                )?;
            }
        }
        return Ok(());
    }
    let token = env::var("YUKI_TELEGRAM_TOKEN")?;
    let bot: i64 = env::var("YUKI_TELEGRAM_BOT_ID")?.parse()?;
    let (prefix, secret) = token.split_once(':').ok_or("invalid Telegram credential")?;
    if bot <= 0
        || prefix.parse::<i64>()? != bot
        || secret.is_empty()
        || !secret
            .bytes()
            .all(|c| c.is_ascii_alphanumeric() || c == b'_' || c == b'-')
    {
        return Err("credential identity mismatch".into());
    }
    let base = env::var("YUKI_TELEGRAM_API").unwrap_or_else(|_| "https://api.telegram.org".into());
    if base != "https://api.telegram.org"
        && !base
            .strip_prefix("http://127.0.0.1:")
            .is_some_and(|p| p.parse::<u16>().is_ok())
    {
        return Err("invalid Telegram endpoint".into());
    }
    let me = api(&base, &token, "getMe", &json!({}))?;
    if me["id"].as_i64() != Some(bot) || me["is_bot"] != true {
        return Err("unexpected Telegram bot".into());
    }
    let username = me["username"].as_str().ok_or("missing bot username")?;
    let dir = PathBuf::from(env::var_os("YUKI_TELEGRAM_STATE").ok_or("missing state directory")?);
    fs::create_dir_all(&dir)?;
    let lock = fs::File::options()
        .create(true)
        .truncate(false)
        .read(true)
        .write(true)
        .open(dir.join(format!("{bot}.lock")))?;
    lock.try_lock()?;
    let cursor = dir.join(format!("{bot}.offset"));
    let mut offset = match fs::read_to_string(&cursor) {
        Ok(text) => {
            let saved = text.trim().parse::<i64>()?;
            if saved < 0 {
                // Telegram interprets negative offsets as a request to discard older updates.
                return Err("negative saved Telegram offset".into());
            }
            Some(saved)
        }
        Err(e) if e.kind() == io::ErrorKind::NotFound => None,
        Err(e) => return Err(e.into()),
    };
    let mut gateway = Gateway {
        namespace: &namespace,
        bot,
        base: &base,
        token: &token,
        allowed,
        directory: &dir,
        activity: activity::Activity::default(),
        deliveries: Vec::new(),
        waiting: VecDeque::new(),
        plans: Vec::new(),
        media: media::Media::default(),
    };
    loop {
        let mut params = json!({"timeout":30,"allowed_updates":["message","edited_message"]});
        if let Some(value) = offset {
            params["offset"] = value.into();
        }
        if !gateway.tick(&input, &mut calls, &mut out)? {
            return Ok(());
        }
        let mut poll = request(&base, &token, "getUpdates", &params)?;
        while !poll.ready()? {
            if !gateway.tick(&input, &mut calls, &mut out)? {
                return Ok(());
            }
        }
        let batch = match poll.finish().and_then(result) {
            Ok(v) => v,
            Err(_) => {
                let until = Instant::now() + Duration::from_secs(1);
                while Instant::now() < until {
                    if !gateway.tick(&input, &mut calls, &mut out)? {
                        return Ok(());
                    }
                }
                continue;
            }
        };
        let rows = batch.as_array().ok_or("invalid Telegram batch")?;
        // Validate the entire page before confirming any of it. Telegram IDs can have gaps.
        let mut previous = None;
        for row in rows {
            let id = row["update_id"].as_i64().filter(|v| *v>=0).ok_or("invalid update_id")?;
            if previous.is_some_and(|last| id<=last) {
                return Err("unordered Telegram page".into());
            }
            previous=Some(id);
        }
        for update in rows {
            let id = update["update_id"]
                .as_i64()
                .filter(|id| *id >= 0)
                .ok_or("invalid update_id")?;
            if offset.is_some_and(|next| id < next) {
                continue;
            }
            let next = id.checked_add(1).ok_or("offset overflow")?;
            let mut envelope = ingress::normalize(update, bot, username)?;
            if gateway.allowed.media {
                envelope["media_identity"] = json!({"application":bot.to_string()});
            }
            let request_id = Id::Number(id);
            let request = calls.request(request_id.clone(), "gateway.inbound", envelope)?;
            emit(&mut out, &request)?;
            loop {
                gateway.poll_delivery(&mut calls, &mut out)?;
                let (since, raw) = match input.recv_timeout(Duration::from_millis(50)) {
                    Ok((since, raw)) => (since, raw?),
                    Err(RecvTimeoutError::Timeout) => continue,
                    Err(RecvTimeoutError::Disconnected) => return Ok(()),
                };
                match calls.receive(&raw)? {
                    Incoming::Result {
                        id: returned,
                        result: Ok(value),
                        ..
                    } if returned == request_id => {
                        if (!value["event"].as_u64().is_some_and(|event| event > 0)
                            && value["erased"] != true)
                            || !value["accepted"].is_boolean()
                        {
                            return Err("missing durable gateway receipt".into());
                        }
                        break;
                    }
                    Incoming::Result { id: returned, .. } if returned == request_id => {
                        return Err("gateway admission failed".into());
                    }
                    other => gateway.callback(other, since, &mut calls, &mut out)?,
                }
            }
            commit_cursor(&dir, &cursor, next)?;
            offset = Some(next);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn one_number_covers_the_turn_the_pages_and_the_platform() {
        let ago = |seconds| Instant::now().checked_sub(Duration::from_secs(seconds)).unwrap();
        assert!(left(ago(0)).is_some_and(|seconds| (49..=50).contains(&seconds)));
        assert!(left(ago(30)).is_some_and(|seconds| (19..=20).contains(&seconds)));
        // Too late to begin: nothing of it reaches Telegram.
        assert_eq!(left(ago(46)), None);
        assert_eq!(left(ago(80)), None);
        // What Telegram has by then is given up too.
        assert!(!spent(ago(48)) && spent(ago(50)));
    }

    #[test]
    fn a_question_is_as_old_as_its_arrival_not_as_the_look_at_it() {
        let input = frames(io::Cursor::new(b"{}\n".to_vec()));
        thread::sleep(Duration::from_millis(80));
        let (since, raw) = input.recv().unwrap();
        assert!(raw.is_ok() && since.elapsed() >= Duration::from_millis(50));
    }

    #[test]
    fn only_what_depends_on_a_forgotten_message_goes_with_it() {
        assert!(touched(&json!([1, 2]), &json!([2])));
        assert!(!touched(&json!([1, 2]), &json!([3])));
        assert!(!touched(&json!([]), &json!([3])));
        assert!(touched(&Value::Null, &json!([3])));
        assert!(touched(&json!([1]), &Value::Null));
    }
}
