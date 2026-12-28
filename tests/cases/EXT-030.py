"""EXT-030: the media plugin's optional voice transcription is Python on the published SDK 1.4. A voice's transcript
reaches the first turn and history with its source, and plain text never waits for it.

The run builds the plugin's wheel by EXT-073's path, installs its worker from the wheel and its lock by hash, and checks
it over stdio against the SDK's own peer. It installs FFmpeg from the wheel the plugin's FFmpeg lock pins for this
platform, by hash, into the stage's place, and checks the binary's digest. Then it drives the worker as yuki-core
06ca4df's Host drives a transcript call (tests/peers/asr_host.py, each rule cited to its source line), against a
loopback Chat completions or Gemini provider. No real ASR service is called. A few checks run the installed worker's
own modules in its interpreter, against a Host connection the check holds.

The plugin's own data is asr.sqlite3 in its working folder, its schema version in SQLite's user_version.

Every check runs, and the run fails at the end with each check that failed, so a red run names every failing
condition rather than the first. A check that answers an item of Astra's first review names it in brackets."""

import contextlib
import hashlib
import io
import json
import os
import platform
import signal
import sqlite3
import subprocess
import sys
import time
import tomllib
import types
import wave
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "ci/v4"))
from case_kit import Checks, blob, core, held_slot, write  # noqa: E402

CARD = "EXT-030"
UNIT = "plugins/media"
SDK_WHEEL = "compat/stable-1.4/yuki_plugin_sdk-1.4.0-py3-none-any.whl"
FFMPEG_LOCK = "plugins/media/src/yuki_plugin_media/ffmpeg.lock.json"
CORE_HOST = "yuki-core 06ca4df"
# The most the stage may add to the host: build, worker and FFmpeg environments (FFmpeg is about 80 MB unpacked), the
# FFmpeg wheel in uv's cache (about 30 MB) and the plugin's working folders.
PLANNED = 512 * 1024 * 1024
ROUTE = "asr"
# Round a's plugin named its ASR profile by hand; the manifest decides whether the worker is given it at all.
LEGACY_PROFILE = {"YUKI_MEDIA_ASR_PROFILE": "ASR-fixture"}
MODEL, OTHER_MODEL, GEMINI_MODEL = "fixture-audio", "fixture-audio-next", "fixture-gemini-audio"
STORE = "asr.sqlite3"
QUICK = 2.0  # a call that needs no new transcription is answered within this many seconds
KEY = ("MIME, the original's SHA-256, the route and the installation revision the Host names with each call, which "
       "fixes the route's model and frozen profile")
K00 = {
    "text-not-waiting": "普通文字不等慢 ASR: a turn of plain text asks the plugin nothing; a slow transcription holds "
                        "only its own call, which settles within the Host's deadline, so a transcript done after Main "
                        "stopped waiting still reaches history; every other call is answered at once",
    "no-rebuy": "原語音重投不重購已存回應: the same original voice, by MIME, original hash and the route's revision, "
                "delivered again in another event, another call or after a restart, is answered from the stored "
                "response, and a purchase whose outcome is unclear is never bought again",
    "late-not-indexed": "forget 後遲到結果不索引: a transcript that arrives after its buying source was forgotten is "
                        "never stored, answered or projected; forgetting the last source of a stored transcript "
                        "removes it; forget is acknowledged only once the work is stopped and the store cleared",
    "no-pretend": "服務故障不假裝聽見: a failed, unknown, tool-calling, empty or oversized provider answer, bytes the "
                  "pinned FFmpeg cannot decode, SILK, an FFmpeg that is not the pinned one and a missing route each "
                  "give no transcript",
}
PENDING = [
    {"what": "the native Host binary", "why": "the case drives the worker with a stand-in that keeps the 06ca4df Host's "
     "rules for a transcript call; the root budget, the fallback chain and the paid checkpoint are the Host's and are "
     "proven by its own cards"},
    {"what": "a transcript later than the Host's 12 s call deadline", "why": "06ca4df has no path for it into the "
     "original event's history: the Host stops the worker at the deadline (src/host/process.rs:180-191), keeps a "
     "late receipt aside unprojected (src/host/calls.rs:423-445), and never sends Main's settled operation again "
     "(calls.rs:203-227); the plugin keeps the transcript for the next delivery of the same voice"},
    {"what": "reconciling a purchase whose request the Host refused", "why": "06ca4df answers every refused plugin "
     "request with one generic error (src/host/process.rs:471-473) and has no read-only lookup of a purchase by its "
     "original request across worker generations; such a purchase stays unknown until its buyer is forgotten"},
    {"what": "routes whose profile is chosen at request time", "why": "a route with a profile_task takes its frozen "
     "profile from the profile store as the request is admitted (src/host/aux_model/writer.rs:105-109); the Host names "
     "the installation revision, not that profile, so a profile-store change under one revision is not seen by the "
     "plugin's key"},
    {"what": "SILK conversion", "why": "the pinned FFmpeg has no SILK v3 decoder; the Host asks QQ's receiver for MP3 "
     "(src/media.rs:100), and a SILK original is refused without a transcript"},
    {"what": "real speech quality", "why": "the provider is a loopback fixture; no speech model is called"},
]


def sha(data):
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------- the voices


def wav(seed, frames=1600):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(16000)
        out.writeframes(bytes([seed % 256, (seed * 7 + 1) % 256]) * frames)
    return buf.getvalue()


def amr(seed, frames=25):
    """AMR-NB storage format, mode 0: each 20 ms frame a 0x04 header and 12 payload bytes. Payload bytes of 0x80 and
    over keep it from reading as text, as a recorded voice never does (src/media.rs:202)."""
    return b"#!AMR\n" + (bytes([0x04]) + bytes([0x80 | (seed % 128)]) * 12) * frames


def mp3(seed, frames=12):
    """An empty ID3v2.4 tag and MPEG-1 Layer III frames, 128 kbit/s, 44.1 kHz, mono: each header, 17 bytes of side
    information that code no samples, so the frame decodes to silence, and ancillary bytes naming the seed."""
    frame = bytes([0xFF, 0xFB, 0x90, 0xC4]) + bytes(17) + bytes([0x20 + seed % 90]) * (417 - 4 - 17)
    return b"ID3\x04\x00\x00\x00\x00\x00\x00" + frame * frames


SILK = b"\x02#!SILK_V3" + bytes(range(64))
CORRUPT = b"not audio at all"
# [B7] bytes the old sniffer took for MP3: a bare ID3 marker, a bare frame sync and an ID3 tag cut short with no audio
# after it; and AMR whose every byte is text, which FFmpeg decodes but the Host names text/plain (src/media.rs:202).
ID3_ONLY = b"ID3"
SYNC_ONLY = b"\xff\xe0"
TRUNCATED_ID3 = b"ID3\x04\x00\x00\x00\x00\x08\x00" + bytes(100)
MIME_CONFLICT = b"#!AMR\n" + (b"\x04" + b"A" * 12) * 25
# An ID3 tag and one MPEG frame header with no audio after them: well formed to look at, and nothing FFmpeg decodes.
FAKE_MP3 = b"ID3\x04\x00\x00\x00\x00\x00\x00" + bytes([0xFF, 0xFB, 0x90, 0xC4]) + b"\x01" * 40


# ---------------------------------------------------------------- the run's Host and worker


class Run:
    """The stand-in Host's records, its provider and the worker generations it starts."""

    def __init__(self, ctx, place, worker, ffmpeg):
        import asr_host
        self.ah, self.ctx, self.place, self.worker, self.ffmpeg = asr_host, ctx, place, worker, ffmpeg
        self.provider = asr_host.Provider()
        self.ledger = asr_host.Ledger(self.provider, ROUTE, model=MODEL)
        self.cwd = place.work / "data" / "plugins" / "media"
        self.manifest = tomllib.loads((ctx.root / UNIT / "plugin.toml").read_text(encoding="utf-8"))
        self.config = {"YUKI_MEDIA_ASR_ROUTE": ROUTE, "YUKI_MEDIA_FFMPEG": str(ffmpeg), **LEGACY_PROFILE}
        self.hosts, self.event, self.host = [], 100, None

    def start(self, name, config=None, cwd=None, cleanup=False):
        """A worker generation, given the manifest's allowlisted variables the Host has (process.rs:252-256)."""
        config = self.config if config is None else config
        env = {k: v for k, v in config.items() if k in self.manifest.get("env", [])}
        host = self.ah.Host(self.ctx, self.ledger, self.worker, cwd or self.cwd, env, name, cleanup=cleanup,
                            track=self.place.groups.append)
        self.hosts.append(host)
        return host

    def main(self, name, config=None):
        """The main worker generation started anew. An erasure still pending is asked of it again, as the Host's
        maintenance asks it until it is acknowledged (src/host.rs:650-674)."""
        if self.host is not None and self.host.alive():
            self.host.stop()
        self.host = self.start(name, config)
        for erasure in list(self.ledger.pending.values()):
            self.host.acknowledge(erasure)
        return self.host

    def voice(self, data, segment=None):
        self.event += 1
        self.ledger.add_source(self.event, data, segment=segment)
        return self.event

    def text(self):
        self.event += 1
        return self.event

    def history(self, event):
        with self.ledger.lock:
            return self.ledger.history.get((event, self.ledger.segment(event)))

    def requests_for(self, event):
        with self.ledger.lock:
            return [r for r in self.ledger.requests.values() if r["event"] == event]

    def files_holding(self, text, cwd=None):
        """The files of the plugin's working folder whose bytes hold text."""
        top = cwd or self.cwd
        return sorted(p.relative_to(top).as_posix() for p in top.rglob("*")
                      if p.is_file() and text.encode() in p.read_bytes())

    def record_of(self, data, cwd=None):
        """The plugin's stored record for an original, read without writing: (state, reason) rows."""
        db = sqlite3.connect(f"{((cwd or self.cwd) / STORE).resolve().as_uri()}?mode=ro", uri=True)
        try:
            return db.execute("SELECT state, reason FROM answers WHERE original=?", (sha(data),)).fetchall()
        finally:
            db.close()

    def close(self):
        for host in self.hosts:
            if host.alive():
                host.stop()
        self.provider.close()


def data_of(answer):
    result = (answer or {}).get("result") or {}
    return result.get("data") if isinstance(result.get("data"), dict) else {}


def heard(answer):
    """The transcript a call returned, or None."""
    text = data_of(answer).get("text")
    return text if isinstance(text, str) else None


def error_of(answer):
    result = (answer or {}).get("result") or {}
    return result.get("error") if isinstance(result, dict) else None


def brief(answer):
    return {k: answer.get(k) for k in ("event", "sent", "seconds", "state", "result", "transcript_stored")
            if answer is not None}


def wait_until(predicate, seconds=15.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


def process_rows():
    done = subprocess.run(["ps", "-eo", "pid=,ppid=,stat=,args="], capture_output=True, text=True)
    rows = []
    for line in done.stdout.splitlines():
        parts = line.split(None, 3)
        if len(parts) == 4 and parts[0].isdigit() and parts[1].isdigit():
            rows.append((int(parts[0]), int(parts[1]), parts[2], parts[3]))
    return rows


def running(pid):
    """Whether pid is a process that has not ended: a zombie no parent has reaped yet has ended."""
    return any(p == pid and not stat.startswith("Z") for p, _, stat, _ in process_rows())


# ---------------------------------------------------------------- scenarios


def first_turn(checks, run):
    """A voice's transcript, with its source, for Main's first turn and history; MP3 and WAV as they are, AMR through
    the pinned FFmpeg."""
    h, p, Provider = run.host, run.provider, run.ah.Provider
    found = {}
    v1 = wav(1)
    e1 = run.voice(v1)
    turn = h.main_turn(e1)
    a = turn["task"](30)
    found["wav"] = dict(brief(a), first_turn=turn["first_turn"], waited=turn["waited"])
    data = data_of(a)
    checks.check("a WAV voice's call returns the provider's transcript with its source: the event and slot, the "
                 "original's SHA-256 and the kind transcript", heard(a) == Provider.heard(v1)
                 and data.get("source") == {"event": e1, "slot": 0} and data.get("version") == sha(v1)
                 and data.get("kind") == "transcript", detail=found["wav"], observed=data)
    checks.check("Main's first turn has the voice's transcript, and history keeps it for the source's own segment",
                 turn["first_turn"] == Provider.heard(v1) and run.history(e1) == Provider.heard(v1),
                 detail=found["wav"])
    last = p.calls[-1] if p.calls else {}
    checks.check("the provider heard the original WAV as it is, as input_audio of format wav",
                 last.get("format") == "wav" and last.get("sha256") == sha(v1), detail=last)
    checks.check("a spoken command stays quoted content: it comes back as the transcript's text",
                 heard(a) is not None and heard(a).startswith("/ai admin"), detail=a["result"])
    m = mp3(3)
    em = run.voice(m, segment=1)
    a = h.process_media(em)
    found["mp3"] = brief(a)
    last = p.calls[-1] if p.calls else {}
    checks.check("an MP3 voice, as QQ's receiver gives it, reaches the provider as it is, of format mp3",
                 heard(a) == Provider.heard(m) and last.get("format") == "mp3" and last.get("sha256") == sha(m),
                 detail={"result": a["result"], "provider": last})
    checks.check("[fidelity] the MP3 voice after a caption enters history for its own segment, 1",
                 run.history(em) == Provider.heard(m), detail=sorted(k for k in run.ledger.history if k[0] == em))
    published = len(run.ledger.publishes)
    v = amr(4)
    e = run.voice(v)
    a = h.process_media(e)
    found["amr"] = brief(a)
    last = p.calls[-1] if p.calls else {}
    new = run.ledger.publishes[published:]
    checks.check("an AMR voice reaches the provider as the 16 kHz mono PCM WAV the pinned FFmpeg made, published on "
                 "the call's own handle, and its transcript is what the provider heard in that WAV", len(new) == 1
                 and new[0]["mime"] == "audio/wav" and new[0]["head"] == b"RIFF".hex() and new[0]["event"] == e
                 and last.get("format") == "wav" and last.get("sha256") == new[0]["digest"]
                 and isinstance(heard(a), str) and heard(a).endswith(new[0]["digest"][:16]),
                 detail={"result": a["result"], "provider": last, "published": new})
    checks.equal("the AMR voice's transcript enters history for its source", run.history(e), heard(a))
    return found, {"wav": v1, "wav_event": e1, "amr": v}


def redelivery(checks, run, voices):
    """The same original voice again: another event, another call, after a restart, at once, and on another route
    revision; and a route of the Gemini protocol."""
    p, Provider, ledger = run.provider, run.ah.Provider, run.ledger
    found = {}
    v1, v_amr = voices["wav"], voices["amr"]
    before = p.count()
    e2 = run.voice(v1)
    a = run.host.process_media(e2)
    found["other_event"] = brief(a)
    checks.check("the same voice delivered again in another event, as a second Bot receives it, gets the stored "
                 "transcript and buys nothing", heard(a) == Provider.heard(v1) and p.count() == before,
                 "no-rebuy", detail={"result": a["result"], "provider_calls": p.count() - before})
    checks.equal("the re-delivered voice's transcript enters history for its own event", run.history(e2),
                 Provider.heard(v1), "no-rebuy")
    e1 = voices["wav_event"]
    a = run.host.process_media(e1, operation=f"tool-transcript:{e1}")
    found["other_call"] = brief(a)
    checks.check("another Host call for the same source gets the stored transcript and buys nothing",
                 heard(a) == Provider.heard(v1) and p.count() == before, "no-rebuy",
                 detail={"result": a["result"], "provider_calls": p.count() - before})
    run.main("w2")
    a = run.host.process_media(run.voice(v1))
    found["after_restart"] = brief(a)
    checks.check("after the worker restarts in its working folder, the same voice in a new event gets the stored "
                 "transcript and buys nothing", heard(a) == Provider.heard(v1) and p.count() == before, "no-rebuy",
                 detail={"result": a["result"], "provider_calls": p.count() - before})
    published = len(ledger.publishes)
    a = run.host.process_media(run.voice(v_amr))
    found["amr_again"] = brief(a)
    checks.check("the same AMR voice again is neither transcoded and published nor bought a second time",
                 isinstance(heard(a), str) and p.count() == before and len(ledger.publishes) == published,
                 "no-rebuy", detail={"result": a["result"], "provider_calls": p.count() - before,
                                     "publications": len(ledger.publishes) - published})
    # Two deliveries of one new voice at once, while the provider is slow.
    v = wav(5)
    ea, eb = run.voice(v), run.voice(v)
    p.set("slow")
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(run.host.process_media, ea)
        held = p.held.wait(10)
        second = pool.submit(run.host.process_media, eb)
        time.sleep(0.5)
        p.set("normal")
        answers = [first.result(timeout=30), second.result(timeout=30)]
    found["at_once"] = [brief(x) for x in answers]
    bought = [c for c in p.calls[before:] if c["sha256"] == sha(v)]
    checks.check("two deliveries of the same new voice at once buy it once, and both get its transcript",
                 held and len(bought) == 1 and all(heard(x) == Provider.heard(v) for x in answers), "no-rebuy",
                 detail={"held": held, "bought": len(bought), "answers": [x["result"] for x in answers]})
    # [B6] The route's model changes: the installation is another revision, and the plugin's key follows the Host's.
    before = p.count()
    ledger.set_route(OTHER_MODEL)
    run.main("w3")
    a = run.host.process_media(run.voice(v1))
    found["other_model"] = dict(brief(a), revision=ledger.revision)
    last = p.calls[-1] if p.count() > before else {}
    checks.check("[B6] the same voice on the route once its model changed, a new installation revision, is bought "
                 "anew from that model: no transcript of the old model is given for it",
                 heard(a) == Provider.heard(v1) and p.count() == before + 1 and last.get("model") == OTHER_MODEL,
                 "no-rebuy", detail={"result": a["result"], "provider_calls": p.count() - before, "provider": last})
    ledger.set_route(MODEL)
    run.main("w4")
    a = run.host.process_media(run.voice(v1))
    found["model_back"] = brief(a)
    checks.check("[B6] back on the first model's revision, the voice is answered from that revision's stored "
                 "transcript and buys nothing", heard(a) == Provider.heard(v1) and p.count() == before + 1,
                 "no-rebuy", detail={"result": a["result"], "provider_calls": p.count() - before})
    # [B6] A Gemini route: the Host allows audio on Chat and Gemini routes alone (src/host/aux_model.rs:40-42), and
    # gives a Gemini answer as a text result (src/model/gemini.rs:306-322).
    ledger.set_route(GEMINI_MODEL, "gemini")
    run.main("w5")
    vg = wav(9)
    eg = run.voice(vg)
    a = run.host.process_media(eg)
    found["gemini"] = brief(a)
    last = p.calls[-1] if p.calls else {}
    checks.check("[B6] on a Gemini route the voice's transcript is read from the Host's Gemini text result and "
                 "enters history", heard(a) == Provider.heard(vg) and run.history(eg) == Provider.heard(vg)
                 and last.get("protocol") == "gemini", detail={"result": a["result"], "provider": last})
    ledger.set_route(MODEL)
    run.main("w6")
    return found


def slow(checks, run, voices):
    """[B5] A slow transcription holds only its own call, which settles within the Host's deadline: Main's own 8 s
    wait is the limit that matters, and a transcript done after it still reaches history through the call."""
    h, p, Provider, ah = run.host, run.provider, run.ah.Provider, run.ah
    found = {}
    v = wav(6)
    e = run.voice(v)
    p.set("delay", 7.2)
    turn = h.main_turn(e)
    a = turn["task"](30)
    p.set("normal")
    found["within_main_wait"] = dict(brief(a), waited=turn["waited"], first_turn=turn["first_turn"])
    checks.check("[B5] a voice the provider transcribes in 7.2 s, within Main's 8 s wait, is in Main's first turn "
                 "and in history", turn["first_turn"] == Provider.heard(v) and run.history(e) == Provider.heard(v),
                 "text-not-waiting", detail=found["within_main_wait"])
    v = wav(7)
    e = run.voice(v)
    p.set("delay", 9.5)
    turn = h.main_turn(e)
    a = turn["task"](30)
    p.set("normal")
    sent = [x for x in h.answers if x["event"] == e and x["sent"]]
    found["after_main_wait"] = dict(brief(a), waited=turn["waited"], first_turn=turn["first_turn"],
                                    media_process_sent=len(sent))
    checks.check("[B5] a voice the provider transcribes in 9.5 s is not in Main's first turn, which waited 8 s, but "
                 "the Host call Main left running settles with it inside the Host's 12 s deadline and history has "
                 "it, with no second media.process", turn["first_turn"] is None and turn["waited"] < ah.MAIN_AUDIO_WAIT
                 + 1 and a is not None and heard(a) == Provider.heard(v) and a["seconds"] < ah.DEADLINE
                 and run.history(e) == Provider.heard(v) and len(sent) == 1, "text-not-waiting",
                 detail=found["after_main_wait"])
    checks.equal("the Host never stopped the worker for a call past its deadline", h.stops, [], "text-not-waiting")
    # Slower than the Host's deadline: the call settles not ready in time, and every other turn and call goes on.
    v = wav(8)
    e = run.voice(v)
    stored = run.voice(voices["wav"])
    plain = run.text()
    before = p.count()
    p.set("slow")
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(lambda: h.main_turn(e))
        held = p.held.wait(10)
        text_turn = h.main_turn(plain)
        other = h.process_media(stored)
        unrelated = h.forget([999001])
        turn = pending.result(timeout=30)
        late = turn["task"](30)
    found.update(held=held, text_turn={k: text_turn[k] for k in ("waited", "asked")}, while_held=brief(other),
                 unrelated_forget={k: unrelated[k] for k in ("seconds", "settled")}, slow=brief(late))
    checks.check("[fidelity] while a slow transcription is held, Main prepares a turn of plain text at once and asks "
                 "the plugin nothing (src/runtime/main/audio.rs:25-37)", held and text_turn["asked"] is False
                 and text_turn["waited"] < 0.5, "text-not-waiting", detail=found["text_turn"])
    checks.check("while a slow transcription is held, a voice already transcribed is answered at once with its text",
                 held and heard(other) == Provider.heard(voices["wav"]) and other["seconds"] < QUICK,
                 "text-not-waiting", detail=brief(other))
    checks.check("while a slow transcription is held, an erasure of another source is settled at once",
                 unrelated["settled"] and unrelated["seconds"] < QUICK, "text-not-waiting", detail=unrelated)
    data = data_of(late)
    checks.check("a transcription slower than the Host's deadline has its call answered as not ready before the "
                 "deadline, with no transcript, and nothing enters history", late is not None
                 and late["frame"] is not None and late["seconds"] < ah.DEADLINE
                 and (late["result"] or {}).get("ok") is True and data.get("state") == "not_ready"
                 and heard(late) is None and run.history(e) is None, "text-not-waiting", detail=brief(late))
    checks.equal("the Host never stopped the worker for a call past its deadline, the slowest included", h.stops, [],
                 "text-not-waiting")
    p.set("normal")  # releases the held request
    responded = wait_until(lambda: any(r["state"] == "response" for r in run.requests_for(e)))
    again = h.main_turn(e)
    found["late_original"] = {k: again[k] for k in ("asked", "first_turn")}
    found["late_original"]["sent"] = (again["task"](30) or {}).get("sent") if again["task"] else None
    checks.check("[B5] 06ca4df has no path for a transcript later than the Host's deadline into the original event's "
                 "history: Main's operation for the voice is settled and never sent again (src/host/calls.rs:203-227),"
                 " and the event's history stays without it", responded and found["late_original"]["sent"] is False
                 and run.history(e) is None, "text-not-waiting", detail=found["late_original"])
    a = h.process_media(run.voice(v))
    found["late"] = brief(a)
    checks.check("once the provider answers, the late transcript is kept: the same voice delivered again is answered "
                 "with it and buys nothing", responded and heard(a) == Provider.heard(v)
                 and p.count() == before + 1, "text-not-waiting",
                 detail={"responded": responded, "result": a["result"], "provider_calls": p.count() - before})
    return found


def outcomes(checks, run):
    """[B1][B2] A purchase whose outcome the Host leaves unclear stays the one purchase, with its original request."""
    p, Provider, ledger = run.provider, run.ah.Provider, run.ledger
    found = {}
    # [B1] post: the Host books and sends the request, then refuses the RPC that would return its receipt, an
    # erasure of another source pending by then (src/host/aux_model.rs:147-156, src/host/domain.rs:10-17).
    v = wav(40)
    e = run.voice(v)
    before, asked = p.count(), len(ledger.requests)
    p.set("slow")
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(run.host.process_media, e)
        held = p.held.wait(10)
        erasure = ledger.erase([999002])
        p.set("normal")
        first = pending.result(timeout=30)
        settled = run.host.acknowledge(erasure)
    a = run.host.process_media(run.voice(v))
    found["post"] = {"held": held, "first": brief(first), "erasure_settled": settled["settled"], "again": brief(a),
                     "provider_calls": p.count() - before, "host_requests": len(ledger.requests) - asked}
    checks.check("[B1] a request the Host booked and sent before refusing the RPC is never bought again: the call "
                 "gets no transcript, and the voice delivered again is answered from that original request",
                 held and heard(first) is None and settled["settled"] and heard(a) == Provider.heard(v)
                 and p.count() == before + 1 and len(ledger.requests) == asked + 1, "no-rebuy", detail=found["post"])
    # [B1] 504 and 500: the receipt says rejected with no usage; a gateway timeout may follow a paid acceptance
    # (src/model/attempt.rs:530-554), and the receipt does not say which.
    for mode, seed in (("timeout", 41), ("error", 42)):
        v = wav(seed)
        before, asked = p.count(), len(ledger.requests)
        p.set(mode)
        first = run.host.process_media(run.voice(v))
        p.set("normal")
        a = run.host.process_media(run.voice(v))
        found[mode] = {"first": brief(first), "again": brief(a), "provider_calls": p.count() - before,
                       "host_requests": len(ledger.requests) - asked}
        checks.check(f"[B1] a purchase rejected with no usage (HTTP {504 if mode == 'timeout' else 500}) stays "
                     "unknown: no transcript, and the voice delivered again is not bought again",
                     heard(first) is None and heard(a) is None and error_of(a) == "asr_outcome_unknown"
                     and p.count() == before + 1 and len(ledger.requests) == asked + 1, "no-rebuy",
                     detail=found[mode])
    # [B2] pre: the worker exits after recording its request and before the Host books it; a later worker cannot
    # tell that from a request the Host holds, so it answers unknown and never buys again.
    v = wav(43)
    eb = run.voice(v)
    before, asked = p.count(), len(ledger.requests)
    gate = ledger.hold_complete()
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(run.host.process_media, eb)
        held = gate.held.wait(15)
        run.host.stop()
        gate.release.set()
        pending.result(timeout=30)
    run.main("w-after-pre")
    a = run.host.process_media(run.voice(v))
    record = run.record_of(v)
    found["pre"] = {"held": held, "again": brief(a), "provider_calls": p.count() - before,
                    "host_requests": len(ledger.requests) - asked, "record": record}
    checks.check("[B2] a voice whose request was recorded but never booked, delivered to a later worker, is answered "
                 "asr_outcome_unknown with no Host request and no purchase", held and heard(a) is None
                 and error_of(a) == "asr_outcome_unknown" and p.count() == before
                 and len(ledger.requests) == asked, "no-rebuy", detail=found["pre"])
    checks.check("[B2] its record says it awaits reconciliation", record == [("pending", "awaits_reconciliation")],
                 "no-rebuy", detail=found["pre"])
    cleared = run.host.forget([eb])
    record = run.record_of(v)
    a = run.host.process_media(run.voice(v))
    found["pre_forgotten"] = {"forget": cleared["settled"], "record": record, "again": brief(a)}
    checks.check("[B2] forgetting the source that bought it clears that record, and a later delivery buys the voice "
                 "once", cleared["settled"] and record == [] and heard(a) == Provider.heard(v)
                 and p.count() == before + 1, "no-rebuy", detail=found["pre_forgotten"])
    return found


def forget_late(checks, run, voices):
    """A transcript that arrives after its source was forgotten, purchases shared between sources, and forget's
    acknowledgement."""
    p, Provider, ledger = run.provider, run.ah.Provider, run.ledger
    found = {}
    v = wav(17)
    e = run.voice(v)
    before = p.count()
    p.set("slow")
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(run.host.process_media, e)
        held = p.held.wait(10)
        erased = run.host.forget([e])
        answered = pending.result(timeout=30)
    found.update(held=held, forget={k: erased[k] for k in ("seconds", "settled")}, call=brief(answered))
    checks.check("an erasure of a voice whose transcription is in flight is settled with its key, watermark and a "
                 "proof, at once", held and erased["settled"] and erased["seconds"] < QUICK + 1, "late-not-indexed",
                 detail=erased)
    checks.check("the forgotten voice's call is answered without a transcript", answered["frame"] is not None
                 and heard(answered) is None and answered["seconds"] < run.ah.DEADLINE, "late-not-indexed",
                 detail=brief(answered))
    p.set("normal")
    responded = wait_until(lambda: any(r["state"] in ("response", "unknown") for r in run.requests_for(e)))
    time.sleep(1.0)  # the Host's late answer reaches the worker
    text = Provider.heard(v)
    holding = run.files_holding(text)
    found["late_files"] = holding
    checks.check("the transcript the provider gave after the erasure is in no file of the plugin's working folder",
                 responded and holding == [], "late-not-indexed", detail={"responded": responded, "files": holding})
    checks.check("nothing enters history for the forgotten source", run.history(e) is None, "late-not-indexed",
                 detail=run.history(e))
    a = run.host.process_media(run.voice(v))
    found["redelivered"] = brief(a)
    checks.check("the same voice in another, unforgotten event is bought anew: nothing of the forgotten one was kept",
                 heard(a) == text and p.count() == before + 2, "late-not-indexed",
                 detail={"result": a["result"], "provider_calls": p.count() - before})
    # A result the Host read out before the erasure, reaching the worker only after it.
    v = wav(18)
    e = run.voice(v)
    gate = ledger.hold_results()
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(run.host.process_media, e)
            held = gate.held.wait(10)
            erased = run.host.forget([e])
            gate.release.set()
            answered = pending.result(timeout=30)
    finally:
        ledger.gate = None
        gate.release.set()
    time.sleep(1.0)  # the held page reaches the worker
    holding = run.files_holding(Provider.heard(v))
    found["result_after_forget"] = {"held": held, "forget": {k: erased[k] for k in ("seconds", "settled")},
                                    "call": brief(answered), "files": holding}
    checks.check("a transcript the Host read out before the erasure and the worker received after it is answered to no "
                 "call and kept in no file of the plugin's working folder", held and erased["settled"]
                 and heard(answered) is None and holding == [] and run.history(e) is None,
                 "late-not-indexed", detail=found["result_after_forget"])
    # [fidelity] An erasure deletes the source's transcript from history (migrations/0011_history.sql:24-27).
    v1 = voices["wav"]
    holders = sorted(ev for ev, s in ledger.sources.items() if s[0]["bytes"] == v1 and ev not in ledger.erased)
    in_history = [ev for ev in holders if run.history(ev)]
    first = run.host.forget(holders[:1])
    checks.check("[fidelity] forgetting a source deletes its transcript from history", first["settled"]
                 and in_history[:1] == holders[:1] and run.history(holders[0]) is None, "late-not-indexed",
                 detail={"holders": holders, "in_history": in_history})
    before = p.count()
    a = run.host.process_media(run.voice(v1))
    found["shared"] = {"holders": holders, "forget": first["settled"], "after": brief(a)}
    checks.check("forgetting one of the sources of a stored transcript keeps it for the others: a new delivery buys "
                 "nothing", first["settled"] and heard(a) == Provider.heard(v1) and p.count() == before,
                 "late-not-indexed", detail=found["shared"])
    rest = sorted(ev for ev, s in ledger.sources.items() if s[0]["bytes"] == v1 and ev not in ledger.erased)
    last = run.host.forget(rest)
    holding = run.files_holding(Provider.heard(v1))
    found["shared_last"] = {"forgotten": rest, "settled": last["settled"], "files": holding,
                            "in_history": [ev for ev in rest if run.history(ev)]}
    checks.check("forgetting the last source of a stored transcript removes it from every file of the plugin's "
                 "working folder and from history", last["settled"] and holding == []
                 and found["shared_last"]["in_history"] == [], "late-not-indexed", detail=found["shared_last"])
    a = run.host.process_media(run.voice(v1))
    checks.check("after the last source is forgotten, the same voice is bought anew", heard(a) == Provider.heard(v1)
                 and p.count() == before + 1, "late-not-indexed",
                 detail={"result": a["result"], "provider_calls": p.count() - before})
    found["shared_purchase"] = shared_purchase(checks, run)
    found["cleanup_failure"] = cleanup_failure(checks, run)
    found["worker_dies"] = worker_dies(checks, run)
    return found


def shared_purchase(checks, run):
    """[B3] Source A's purchase, joined by source B while in flight, A forgotten: A's purchase loses its right to
    write, B is answered by a purchase of its own, and a later delivery by B's. Once with A's result read out by the
    Host before the erasure (shared), once with A's answer still at the provider (erased)."""
    p, Provider, ledger = run.provider, run.ah.Provider, run.ledger
    found = {}
    for name, seed in (("shared", 50), ("erased", 51)):
        v = wav(seed)
        ea, eb = run.voice(v), run.voice(v)
        before = p.count()
        gate = ledger.hold_results() if name == "shared" else None
        if gate is None:
            p.set("slow")
        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                first = pool.submit(run.host.process_media, ea)
                held = (gate.held if gate else p.held).wait(10)
                second = pool.submit(run.host.process_media, eb)
                time.sleep(0.5)  # B's call reaches the worker and joins A's purchase
                erased = run.host.forget([ea])
                if gate:
                    ledger.gate = None
                    gate.release.set()
                else:
                    p.set("normal")
                answers = first.result(timeout=30), second.result(timeout=30)
        finally:
            ledger.gate = None
            if gate:
                gate.release.set()
            p.set("normal")
        time.sleep(1.0)  # whatever the Host still sends for A reaches the worker
        mine = [r["id"] for r in run.requests_for(ea)]
        holding = sorted({f for ident in mine for f in run.files_holding(ident)})
        el = run.voice(v)
        later = run.host.process_media(el)
        theirs = [r["id"] for r in run.requests_for(el)]
        found[name] = {"held": held, "forget": erased["settled"], "a": brief(answers[0]), "b": brief(answers[1]),
                       "later": brief(later), "a_requests": mine,
                       "b_requests": [r["id"] for r in run.requests_for(eb)], "later_requests": theirs,
                       "files_with_a": holding, "provider_calls": p.count() - before,
                       "history": {"a": run.history(ea), "b": run.history(eb)}}
        checks.check(f"[B3] {name}: once A, which bought the voice, is forgotten, A's call gets no transcript and "
                     "nothing of A's purchase is kept in any file", held and erased["settled"]
                     and heard(answers[0]) is None and len(mine) == 1 and holding == [], "late-not-indexed",
                     detail=found[name])
        checks.check(f"[B3] {name}: B, which waited on A's purchase, gets nothing of it: its call is answered "
                     "asr_withdrawn, nothing enters B's history, and B bought nothing", heard(answers[1]) is None
                     and error_of(answers[1]) == "asr_withdrawn" and run.history(eb) is None
                     and found[name]["b_requests"] == [], "late-not-indexed", detail=found[name])
        checks.check(f"[B3] {name}: a later delivery of the voice is answered by a purchase of its own, never from "
                     "A's", heard(later) == Provider.heard(v) and len(theirs) == 1
                     and data_of(later).get("request") == theirs[0] and p.count() == before + 2,
                     "late-not-indexed", detail=found[name])
    return found


def cleanup_failure(checks, run):
    """[B4] A forget whose clearing fails is refused, not acknowledged, and settled when the Host asks again."""
    Provider, ledger = run.ah.Provider, run.ledger
    v = wav(60)
    e = run.voice(v)
    a = run.host.process_media(e)
    blocker = run.cwd / (STORE + "-journal")
    blocker.mkdir()  # SQLite cannot start the transaction that deletes the transcript, as root as well
    try:
        erasure = ledger.erase([e])
        refused = run.host.acknowledge(erasure)
        alive = run.host.alive()
        kept = run.files_holding(Provider.heard(v))
    finally:
        blocker.rmdir()
    again = run.host.acknowledge(erasure)  # src/host.rs:669-674 asks again
    holding = run.files_holding(Provider.heard(v))
    found = {"bought": heard(a) is not None, "first": {"settled": refused["settled"], "frame": refused["frame"]},
             "alive": alive, "kept_while_refused": kept, "retry": again["settled"], "files_after": holding}
    if not run.host.alive():
        run.main("w-after-cleanup")
    checks.check("[B4] a forget whose store cannot be cleared is refused with an error, not acknowledged, and the "
                 "worker goes on", heard(a) is not None and not refused["settled"] and refused["frame"] is not None
                 and "error" in refused["frame"] and alive, "late-not-indexed", detail=found)
    checks.check("[B4] the Host's next ask of the same erasure is acknowledged once the store can be cleared, and the "
                 "transcript is then in no file", again["settled"] and holding == [], "late-not-indexed", detail=found)
    return found


def worker_dies(checks, run):
    """[B4] The Host kills the worker alone while its decoder runs (src/host/process.rs:515-525): the decoder does
    not outlive it, no temporary audio is left, and the next worker buys the voice once. The worker is paused while
    the case looks for its decoder, so a decode of a fraction of a second is still found running."""
    p = run.provider
    found = {"tries": []}
    for seed in (70, 71, 72):
        v = amr(seed, frames=8500)  # 170 s of AMR-NB
        e = run.voice(v)
        host = run.host
        worker, caught = host.process.pid, None
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(host.process_media, e)
            end = time.monotonic() + 10
            while caught is None and time.monotonic() < end and host.alive():
                os.kill(worker, signal.SIGSTOP)
                try:
                    caught = next((pid for pid, ppid, _, args in process_rows()
                                   if ppid == worker and str(run.ffmpeg) in args), None)
                    if caught is not None:
                        os.kill(caught, signal.SIGSTOP)
                finally:
                    if caught is None:
                        os.kill(worker, signal.SIGCONT)
                if caught is None:
                    time.sleep(0.005)
            host.stop()
            if caught is not None:
                with contextlib.suppress(ProcessLookupError):
                    os.kill(caught, signal.SIGCONT)
        ended = caught is not None and wait_until(lambda: not running(caught), 3.0)
        left = sorted(f.relative_to(run.cwd).as_posix() for f in run.cwd.rglob("*")
                      if f.is_file() and not f.name.startswith(STORE))
        found["tries"].append({"event": e, "decoder_caught": caught is not None, "decoder_ended": ended,
                               "files_besides_the_store": left})
        run.main(f"w-after-death-{seed}")
        if caught is not None:
            break
    before = p.count()
    a = run.host.process_media(run.voice(v))
    found["again"] = brief(a)
    found["provider_calls"] = p.count() - before
    last = found["tries"][-1]
    checks.check("[B4] a decoder running when the Host kills the worker alone ends with it, and no temporary audio "
                 "is left in the working folder", last["decoder_caught"] and last["decoder_ended"]
                 and last["files_besides_the_store"] == [], "late-not-indexed", detail=found)
    checks.check("[B4] the next worker, given the same voice, buys it once", heard(a) is not None
                 and p.count() == before + 1, "no-rebuy", detail=found)
    return found


def faults(checks, run):
    """Every way a voice is not heard gives no transcript."""
    p, ledger = run.provider, run.ledger
    found = {}

    def none_heard(name, answer, extra=True, **detail):
        found[name] = brief(answer)
        ok = (answer["frame"] is not None and heard(answer) is None and (answer["result"] or {}).get("ok") is False
              and run.history(answer["event"]) is None and extra)
        checks.check(name, ok, "no-pretend", detail=dict(brief(answer), **detail))
        return ok

    for seed, mode, name in [(10, "error", "a provider that fails with HTTP 500 gives no transcript"),
                             (11, "tool", "a provider answer that calls a tool gives no transcript"),
                             (12, "empty", "an empty provider answer gives no transcript")]:
        p.set(mode)
        none_heard(name, run.host.process_media(run.voice(wav(seed))))
    p.set("unknown")
    v = wav(20)
    none_heard("a provider that closes the connection unanswered gives no transcript",
               run.host.process_media(run.voice(v)))
    p.set("normal")
    before = p.count()
    a = run.host.process_media(run.voice(v))
    none_heard("the voice whose purchase is unknown, delivered again, is not bought again and gives no transcript", a,
               p.count() == before, provider_calls=p.count() - before)
    for data, name in [(CORRUPT, "bytes that are no audio give no transcript and no purchase"),
                       (SILK, "a SILK original, which the pinned FFmpeg cannot decode, gives no transcript and no "
                              "purchase"),
                       (ID3_ONLY, "[B7] a bare ID3 marker, which the Host names text, gives no transcript and no "
                                  "purchase"),
                       (SYNC_ONLY, "[B7] a bare MPEG frame sync gives no transcript and no purchase"),
                       (TRUNCATED_ID3, "[B7] an ID3 tag cut short, with no audio after it, gives no transcript and no "
                                       "purchase"),
                       (MIME_CONFLICT, "[B7] AMR whose bytes are all text, which the Host names text/plain, gives no "
                                       "transcript and no purchase"),
                       (FAKE_MP3, "[B7] an ID3 tag and an MPEG frame header with no audio after them, which the pinned "
                                  "FFmpeg cannot decode, give no transcript and no purchase")]:
        before, asked, published = p.count(), len(ledger.requests), len(ledger.publishes)
        a = run.host.process_media(run.voice(data))
        none_heard(name, a, p.count() == before and len(ledger.requests) == asked
                   and len(ledger.publishes) == published, provider_calls=p.count() - before,
                   requests=len(ledger.requests) - asked, publications=len(ledger.publishes) - published)
    # [B8] transcripts past the Host's history limit in UTF-8 bytes, and past the SDK's frame limit.
    for seed, name, said in [
            (101, "[B8] a transcript of 11,000 CJK characters, 33,000 UTF-8 bytes, past history's 32,768", "音" * 11000),
            (102, "[B8] a transcript of 22,000 CJK characters, past the SDK's 65,536-byte frame as well", "音" * 22000),
            (103, "[B8] a transcript within 32,768 UTF-8 bytes whose JSON frame passes 65,536 bytes", "\x01" * 11000)]:
        v = wav(seed)
        p.set("text", text=said)
        a = run.host.process_media(run.voice(v))
        p.set("normal")
        before = p.count()
        again = run.host.process_media(run.voice(v))
        none_heard(name + " is answered with the named failure asr_transcript_limit, and the worker goes on",
                        a, error_of(a) == "asr_transcript_limit" and run.host.alive()
                        and run.host.closed_for == [], closed=run.host.closed_for)
        checks.check(name + ": the voice delivered again is not bought again", heard(again) is None
                     and p.count() == before, "no-rebuy", detail={"again": brief(again),
                                                                  "provider_calls": p.count() - before})
        if not run.host.alive():
            run.main(f"w-after-{seed}")
    # [S1] a media.process whose params are no object.
    frame, seconds = run.host.request("media.process", None, raw={"jsonrpc": "2.0", "method": "media.process",
                                                                   "params": ["not", "an", "object"]})
    found["params_not_object"] = {"frame": frame, "alive": run.host.alive()}
    checks.check("[S1] a media.process whose params are no object is answered invalid_params, and the worker goes on",
                 frame is not None and (frame.get("error") or {}).get("code") == -32602 and run.host.alive(),
                 detail=found["params_not_object"])
    if not run.host.alive():
        run.main("w-after-s1")
    fake = run.place.work / "not-the-pinned-ffmpeg"
    fake.write_text("#!/bin/sh\nexit 0\n")
    fake.chmod(0o755)
    run.main("w7", dict(run.config, YUKI_MEDIA_FFMPEG=str(fake)))
    before, published = p.count(), len(ledger.publishes)
    a = run.host.process_media(run.voice(amr(21)))
    none_heard("an AMR voice with an FFmpeg that is not the pinned one gives no transcript, no publication and no "
               "purchase", a, p.count() == before and len(ledger.publishes) == published,
               provider_calls=p.count() - before)
    run.main("w8", {k: v for k, v in run.config.items() if k != "YUKI_MEDIA_ASR_ROUTE"})
    before = p.count()
    a = run.host.process_media(run.voice(wav(22)))
    none_heard("with no ASR route configured, a voice gives no transcript and no purchase", a, p.count() == before,
               provider_calls=p.count() - before)
    run.main("w9")
    return found


def fixtures(checks, ffmpeg):
    """The case's own voices against the pinned FFmpeg, decoded as raw samples: the ones sent as audio decode without
    an error, the [B7] counter-examples do not."""
    found = {}
    for name, data, container, audio in [("wav", wav(1), "wav", True), ("mp3", mp3(3), "mp3", True),
                                         ("amr", amr(4), "amr", True), ("id3_only", ID3_ONLY, "mp3", False),
                                         ("sync_only", SYNC_ONLY, "mp3", False),
                                         ("truncated_id3", TRUNCATED_ID3, "mp3", False),
                                         ("fake_mp3", FAKE_MP3, "mp3", False), ("text_amr", MIME_CONFLICT, "amr", True)]:
        done = subprocess.run([str(ffmpeg), "-nostdin", "-hide_banner", "-v", "error", "-f", container, "-i",
                               "pipe:0", "-ac", "1", "-ar", "16000", "-f", "s16le", "pipe:1"], input=data,
                              capture_output=True, env={}, timeout=30)
        found[name] = {"exit": done.returncode, "samples": len(done.stdout) // 2,
                       "stderr": done.stderr.decode(errors="replace")[-300:], "audio": audio}
    checks.check("the case's voices decode with the pinned FFmpeg, without an error, the text-only AMR too, and its "
                 "[B7] counter-examples do not", all((f["exit"] == 0 and f["samples"] > 0 and not f["stderr"]) == f["audio"]
                            for f in found.values()), detail=found, observed=found)
    return found


def store_copies(checks, run):
    """[B9] The store on copies: this version reads and clears a copy holding bought, unknown and forgotten
    sources with transcription disabled; it refuses a copy whose columns differ, and a newer version's store."""
    found = {}
    bought = run.voice(wav(92))
    text = heard(run.host.process_media(bought))
    disabled = {k: v for k, v in run.config.items() if k != "YUKI_MEDIA_ASR_ROUTE"}

    def copy(name):
        top = run.place.work / f"data-{name}" / "plugins" / "media"
        top.mkdir(parents=True)
        source = sqlite3.connect(f"{(run.cwd / STORE).resolve().as_uri()}?mode=ro", uri=True)
        target = sqlite3.connect(top / STORE)
        try:
            source.backup(target)
        finally:
            source.close()
            target.close()
        return top
    held = copy("copy")
    db = sqlite3.connect(held / STORE)
    states = dict(db.execute("SELECT state, count(*) FROM answers GROUP BY state").fetchall())
    db.close()
    host = run.start("w-copy", disabled, cwd=held)
    try:
        a = host.process_media(run.voice(wav(90)))
        cleared = host.forget([bought])
    finally:
        host.stop()
    holding = run.files_holding(text, held) if text else None
    found["copy"] = {"states": states, "answer": brief(a), "forget": cleared["settled"], "files": holding}
    checks.check("[B9] a copy of the run's store, with bought, unknown and forgotten sources, is read by this version "
                 "with transcription disabled: a voice buys nothing, and a bought source's forget is acknowledged and "
                 "clears its transcript from the copy", text is not None and states.get("response", 0) > 0
                 and states.get("unknown", 0) + states.get("pending", 0) > 0 and error_of(a) == "asr_not_configured"
                 and cleared["settled"] and holding == [], detail=found["copy"])
    renamed = copy("renamed")
    db = sqlite3.connect(renamed / STORE)
    db.execute("ALTER TABLE holders RENAME COLUMN event TO source")
    db.commit()
    db.close()
    before_bytes, before = (renamed / STORE).read_bytes(), run.provider.count()
    host = run.start("w-renamed", cwd=renamed)
    try:
        a = host.process_media(run.voice(wav(91)))
        refused = host.forget([bought])
        alive = host.alive()
    finally:
        host.stop()
    found["renamed"] = {"answer": brief(a), "forget": {"settled": refused["settled"], "frame": refused["frame"]},
                        "alive": alive, "unchanged": (renamed / STORE).read_bytes() == before_bytes}
    checks.check("[B9] a copy whose holders.event column was renamed is refused: no transcript and no purchase, a "
                 "forget answered with an error and not acknowledged, the worker going on, the file unchanged",
                 heard(a) is None and run.provider.count() == before and not refused["settled"]
                 and refused["frame"] is not None and "error" in refused["frame"] and alive
                 and found["renamed"]["unchanged"], detail=found["renamed"])
    newer = run.place.work / "data-newer" / "plugins" / "media"
    newer.mkdir(parents=True)
    db = sqlite3.connect(newer / STORE)
    db.execute("CREATE TABLE written_by_a_newer_version(x)")
    db.execute("PRAGMA user_version = 2")
    db.commit()
    db.close()
    before_bytes, before = (newer / STORE).read_bytes(), run.provider.count()
    host = run.start("w-newer", cwd=newer)
    try:
        a = host.process_media(run.voice(wav(30)))
    finally:
        host.stop()
    found["newer"] = {"answer": brief(a)}
    checks.check("a store a newer version wrote is kept byte for byte, and the worker makes no new effect for it: no "
                 "purchase, no transcript", (newer / STORE).read_bytes() == before_bytes and heard(a) is None
                 and run.provider.count() == before, detail=found["newer"])
    return found


def erasure_only(checks, run):
    """The cleanup-only entry the Host starts while an erasure is pending (src/host.rs:373-377)."""
    checks.check("the manifest names a cleanup-only entry, which the Host needs to settle an erasure while one is "
                 "pending", isinstance(run.manifest.get("erasure_args"), list), detail=run.manifest)
    host = run.start("w-cleanup", cleanup=True)
    try:
        erased = host.forget([run.voice(wav(31))])
        a = host.process_media(run.voice(wav(32)))
    finally:
        host.stop()
    checks.check("in the cleanup-only entry the worker settles forget.request and serves no transcript",
                 erased["settled"] and heard(a) is None and a["frame"] is not None and "error" in a["frame"],
                 detail={"forget": erased, "process": brief(a)})
    return {"forget": {k: erased[k] for k in ("seconds", "settled")}, "process": brief(a)}


UNITS = r'''
import json, sys, threading, time, wave, io, hashlib, base64, sqlite3, tempfile, uuid
from pathlib import Path
from yuki_plugin_media import asr, store, Refused, Unanswered
ffmpeg, folder = sys.argv[1], Path(sys.argv[2])
out = {}

def voice():
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(16000); w.writeframes(b"\x01\x02" * 1600)
    return buf.getvalue()

class Stuck:
    """A Host connection whose llm.complete answer never comes, and which does not give up when asked to."""
    def __init__(self, data):
        self.data, self.sent, self.free = data, threading.Event(), threading.Event()
    def call(self, method, params, wait, cancel=None):
        if method == "media.open":
            return {"version": hashlib.sha256(self.data).hexdigest(), "mime": "audio/wav", "total": len(self.data),
                    "offset": 0, "bytes": base64.b64encode(self.data).decode(), "done": True}
        if method == "llm.complete":
            self.sent.set()
            self.free.wait(30)
            raise Unanswered(method)
        raise Refused(method)

# [B4] a forget while the work for the source cannot be stopped in time
try:
    top = folder / "stuck"; top.mkdir()
    w = asr.Worker(top, {"YUKI_MEDIA_ASR_ROUTE": "asr", "YUKI_MEDIA_ASR_PROFILE": "p", "YUKI_MEDIA_FFMPEG": ffmpeg},
                   False)
    wire = Stuck(voice())
    call = {"handle": "h1", "revision": "r1", "operation": "o", "name": "media.process",
            "arguments": {"media": {"event": 1, "slot": 0}, "purpose": "transcript"}}
    threading.Thread(target=w.transcribe, args=(wire, call), daemon=True).start()
    sent = wire.sent.wait(15)
    try:
        ack = w.forget({"key": "k1", "watermark": 1, "sources": [1]})
        first = {"acknowledged": bool(ack.get("proof"))}
    except Refused as error:
        first = {"refused": str(error)}
    wire.free.set()
    time.sleep(0.5)
    try:
        ack = w.forget({"key": "k1", "watermark": 1, "sources": [1]})
        second = {"acknowledged": bool(ack.get("proof"))}
    except Refused as error:
        second = {"refused": str(error)}
    out["stuck"] = {"sent": sent, "first": first, "second": second}
except Exception as error:
    out["stuck"] = {"error": f"{type(error).__name__}: {error}"}

# [B3] a purchase instance's write never lands in a later purchase under the same key
try:
    top = folder / "instance"; top.mkdir()
    s = store.Store(top)
    s.record("k", "i1", "audio/wav", "o", "asr", "r1", (1, 0), "{}")
    s.forget([1])
    s.record("k", "i2", "audio/wav", "o", "asr", "r1", (2, 0), "{}")
    late = s.update("k", "i1", ("pending", "unknown"), state="unknown", request="request-of-the-first")
    db = sqlite3.connect(f"{(top / store.NAME).resolve().as_uri()}?mode=ro", uri=True)
    row = dict(zip(("instance", "state", "request"),
                   db.execute("SELECT instance, state, request FROM answers WHERE key='k'").fetchone()))
    db.close()
    out["instance"] = {"late_write_taken": late, "row": row}
except Exception as error:
    out["instance"] = {"error": f"{type(error).__name__}: {error}"}
print(json.dumps(out))
'''


def units(checks, run):
    """The installed worker's own modules, in its interpreter, against a Host connection this check holds."""
    script = run.place.work / "units.py"
    script.write_text(UNITS, encoding="utf-8")
    folder = run.place.work / "units"
    folder.mkdir()
    done = run.place.run([run.worker.python, "-I", script, run.ffmpeg, folder], run.place.work, timeout=120,
                         check=False)
    try:
        found = json.loads(done["stdout"].strip().splitlines()[-1])
    except (ValueError, IndexError):
        found = {"stdout": done["stdout"][-1000:], "stderr": done["stderr"][-2000:]}
    stuck = found.get("stuck") or {}
    checks.check("[B4] a forget while the work for its source cannot be stopped in time is refused, not acknowledged; "
                 "asked again once that work has ended, it is acknowledged", stuck.get("sent") is True
                 and "refused" in (stuck.get("first") or {}) and (stuck.get("second") or {}).get("acknowledged"),
                 "late-not-indexed", detail=found)
    instance = found.get("instance") or {}
    checks.check("[B3] a late write of an earlier purchase never lands in a later purchase under the same key",
                 instance.get("late_write_taken") is False and (instance.get("row") or {}).get("instance") == "i2"
                 and (instance.get("row") or {}).get("request") is None, "late-not-indexed", detail=found)
    return found


def manifest_checks(checks, ctx, ah):
    """The manifest and the catalog unit, against the Host's install rules."""
    manifest = tomllib.loads((ctx.root / UNIT / "plugin.toml").read_text(encoding="utf-8"))
    project = tomllib.loads((ctx.root / UNIT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    grants = set(manifest.get("grants", []))
    checks.check("the manifest asks every grant Main's audio processor needs and media.publish for the transcoded "
                 "audio, and no grant the Host does not know (src/runtime/main/audio.rs:44-49, src/host/"
                 "grants.rs:229-247)", ah.MAIN_AUDIO_GRANTS | {"media.publish"} <= grants
                 and grants <= set(ah.METHODS.values()), detail=sorted(grants))
    checks.check("[B6] the manifest passes the worker its route and FFmpeg, and no other variable: no hand-set "
                 "profile name stands for the route's model", set(manifest.get("env", [])) == {
                     "YUKI_MEDIA_ASR_ROUTE", "YUKI_MEDIA_FFMPEG"}, detail=manifest.get("env"))
    unit = json.loads((ctx.root / "catalog/media.json").read_text(encoding="utf-8"))
    checks.check("the catalog's media unit is the Python plugin at its pyproject version: the Rust prototype is no "
                 "longer what a release builds", unit.get("ecosystem") == "python"
                 and unit.get("version") == project.get("version") and "packaging/codecs.lock" not in unit.get(
                     "runtime_files", []), detail=unit)
    return {"grants": sorted(grants), "env": manifest.get("env"), "catalog": {k: unit.get(k) for k in (
        "ecosystem", "version", "runtime_files")}}


# ---------------------------------------------------------------- the stage


def fetch_ffmpeg(ctx, place):
    """FFmpeg from the wheel the plugin's lock pins for this platform, by hash, into the place; its digest checked."""
    lr = ctx.lr
    lock = json.loads(blob(ctx.root, FFMPEG_LOCK))
    key = lr.platform_key()
    pin = lock["platforms"][key]
    env_dir = place.work / "ffmpeg-env"
    place.run(["uv", "venv", "--python", lr.interpreter(ctx.lock, place), env_dir], place.work)
    requirements = place.work / "ffmpeg.requirements.txt"
    requirements.write_text(f"{lock['package']}=={lock['package_version']} --hash=sha256:{pin['wheel_sha256']}\n",
                            encoding="utf-8")
    place.run(["uv", "pip", "install", "--python", lr.env_python(env_dir), "--require-hashes", "--no-deps", "-r",
               requirements], place.work)
    found = sorted(env_dir.glob("lib/python*/site-packages/" + pin["member"]))
    if len(found) != 1:
        raise lr.Refused(f"the pinned wheel installed {len(found)} copies of {pin['member']}")
    binary = found[0]
    actual = sha(binary.read_bytes())
    if actual != pin["binary_sha256"]:
        raise lr.Refused(f"{pin['member']} has SHA-256 {actual}, not the pinned {pin['binary_sha256']}")
    binary.chmod(0o755)
    return binary, {"platform": key, "version": pin["ffmpeg_version"], "wheel_sha256": pin["wheel_sha256"],
                    "binary_sha256": actual, "bytes": binary.stat().st_size}


def protocols(ctx, place, wheel):
    """Isolate the host HTTP adapter and test-only dependencies from the stdio worker."""
    import xml.etree.ElementTree as ET

    lr = ctx.lr
    directory = place.work / "adapter"
    python = lr.env_python(directory)
    place.run(["uv", "venv", "--python", lr.interpreter(ctx.lock, place), directory], place.work)
    place.run(["uv", "pip", "install", "--python", python, "--require-hashes", "--only-binary", ":all:",
               "-r", ctx.root / UNIT / "host-requirements.txt"], place.work)
    place.run(["uv", "pip", "install", "--python", python, "--no-deps", "--no-index", wheel], place.work)
    xml = place.work / "protocols.xml"
    suite = place.work / "test_protocols.py"
    suite.write_bytes((ctx.root / "tests/peers/asr_protocols.py").read_bytes())
    place.run([python, "-I", "-B", "-m", "pytest", "-q", "-o", "asyncio_mode=auto", "-p", "no:cacheprovider",
               "--junitxml", xml, suite], place.work)
    cases = list(ET.parse(xml).iter("testcase"))
    if not cases or any(c.find("skipped") is not None for c in cases):
        raise AssertionError("missing provider checks")
    return {"fixture": "httpx.MockTransport", "checks": [c.attrib["name"] for c in cases]}


def prepare(ctx, place):
    lr, found = ctx.lr, {}
    built = lr.python_wheel(ctx.root / UNIT, place.work / "dist", place, ctx.lock)
    worker = lr.worker(ctx.root / UNIT, built["wheel"], place.work / "run-env", place, ctx.lock)
    found["wheel"] = {"name": built["wheel"].name, "sha256": sha(built["wheel"].read_bytes()),
                      "bytes": built["wheel"].stat().st_size}
    found["worker"] = worker.describe()
    found["protocols"] = protocols(ctx, place, built["wheel"])
    place.observe("wheel built and worker installed")
    found["stdio"] = lr.verify_stdio(worker, place, place.work)
    ffmpeg, found["ffmpeg"] = fetch_ffmpeg(ctx, place)
    place.observe("pinned FFmpeg installed")
    return found, worker, ffmpeg


def stage(checks, ctx):
    lr = ctx.lr

    def work(place):
        found, worker, ffmpeg = prepare(ctx, place)
        ctx.prepared = True
        run = Run(ctx, place, worker, ffmpeg)
        try:
            with checks.judged("the case's voices against the pinned FFmpeg"):
                found["fixtures"] = fixtures(checks, ffmpeg)
            run.main("w1")
            voices = None
            with checks.judged("the first turn"):
                found["first_turn"], voices = first_turn(checks, run)
            if voices:
                with checks.judged("a voice delivered again", "no-rebuy"):
                    found["redelivery"] = redelivery(checks, run, voices)
                with checks.judged("a slow transcription", "text-not-waiting"):
                    found["slow"] = slow(checks, run, voices)
                with checks.judged("unclear purchase outcomes", "no-rebuy"):
                    found["outcomes"] = outcomes(checks, run)
                with checks.judged("forget", "late-not-indexed"):
                    found["forget"] = forget_late(checks, run, voices)
            with checks.judged("faults", "no-pretend"):
                found["faults"] = faults(checks, run)
            with checks.judged("the store on copies"):
                found["rollback"] = store_copies(checks, run)
            with checks.judged("the cleanup-only entry"):
                found["erasure_only"] = erasure_only(checks, run)
            with checks.judged("the worker's own modules", "late-not-indexed"):
                found["units"] = units(checks, run)
            stops = [dict(s, worker=h.name) for h in run.hosts for s in h.stops]
            checks.equal("no worker generation was stopped by the Host's call deadline", stops, [],
                         "text-not-waiting")
            closed = [dict(c, worker=h.name) for h in run.hosts for c in h.closed_for]
            checks.equal("[B8] no worker generation sent a frame over the SDK's limit, which ends the Host's session",
                         closed, [], "no-pretend")
            found["provider_calls"] = run.provider.calls
            found["publications"] = run.ledger.publishes
            found["host_requests"] = [{k: r[k] for k in ("id", "event", "segment", "state", "logical", "revision")}
                                      for r in run.ledger.requests.values()]
            found["history"] = {f"{e}:{s}": t[:80] for (e, s), t in run.ledger.history.items()}
            found["workers"] = [{"name": h.name, "answers": h.answers, "stops": h.stops, "closed": h.closed_for}
                                for h in run.hosts]
        finally:
            run.close()
            try:
                found["left"] = lr.processes_under(place.work)
            except lr.Refused as error:
                found["left"] = [f"not listed: {error}"]
        return found
    return lr.run_stage(ctx.budget, ctx.policy, ctx.place("media", scope=(UNIT,)), work, ctx.meter,
                        category="python_build", planned=PLANNED)


def stage_checks(checks, record, value):
    checks.check("the media stage passes K16 by its one verdict: every observation of the host within H, nothing "
                 "missing, its record valid", record["verdict"]["status"] == "pass",
                 detail={"verdict": record["verdict"]["problems"], "traceback": record.get("traceback")},
                 observed={k: record.get(k) for k in ("pre_stage", "peak_observed", "post_stage", "post_cleanup")})
    checks.check("the media stage's place is gone after it, FFmpeg, the environments and the plugin's data with it",
                 record["place"]["reclaimed"] and not Path(record["place"]["work"]).exists(), detail=record["place"])
    checks.equal("the media stage wrote nothing to a default cache place outside the controlled roots",
                 record["escapes"], [])
    checks.equal("the media stage left nothing new in the plugin's unit", record["residue"], [])
    checks.equal("no process the media stage started is still running once it is done",
                 record["place"]["left_running"], [])
    if value is not None:
        checks.equal("no process names the stage's place once the workers are closed", value.get("left"), [])


def receipt(ctx, value):
    value = value or {}
    calls = value.get("provider_calls") or []
    return {
        "card": CARD, "host": CORE_HOST, "provider": "loopback Chat completions and Gemini fixture; no ASR service, no "
        "paid call", "context": ctx.context, "route": ROUTE, "models": [MODEL, OTHER_MODEL, GEMINI_MODEL],
        "key": KEY,
        "wheel": value.get("wheel"), "worker": value.get("worker"), "ffmpeg": value.get("ffmpeg"),
        "fixtures": value.get("fixtures"), "protocols": value.get("protocols"),
        "physical_provider_calls": len(calls),
        "purchases": [{k: c.get(k) for k in ("mode", "format", "sha256", "bytes", "model", "protocol")} for c in calls],
        "publications": value.get("publications"), "host_requests": value.get("host_requests"),
        "history": value.get("history"),
        "scenarios": {k: value.get(k) for k in ("first_turn", "redelivery", "slow", "outcomes", "forget", "faults",
                                                "rollback", "erasure_only", "units", "manifest")},
        "workers": value.get("workers"), "pending": PENDING,
    }


def owner_disposition():
    return {
        "card": CARD,
        "store": {"path": "asr.sqlite3 in the plugin's working folder ({data}/plugins/media)", "owner": "media plugin",
                  "schema": "SQLite user_version 1, its tables, columns, keys, constraints and indexes exactly as "
                            "this version creates them", "unique_key": KEY},
        "before_this_card": "proven empty: the Rust prototype was never released and kept no store",
        "rollback": {
            "disable_transcription": "unset YUKI_MEDIA_ASR_ROUTE and keep this version: it buys nothing, and still "
                                     "reads its store and clears it on every forget",
            "older_worker": "refused: the v3.2 Rust worker (plugins/media/src/main.rs) does not know asr.sqlite3 and "
                            "would acknowledge a forget while the store keeps the forgotten source's transcript; no "
                            "earlier release reads this store, and the catalog no longer builds the prototype",
            "unreadable_store": "a store this version cannot read, or one a newer version wrote, is kept byte for "
                                "byte for a forward fix, never reset; every call and forget is refused meanwhile",
        },
        "this_run": "every store was a new one in the run's place, removed when the stage ended",
    }


def run(root, output):
    checks = Checks()
    sys.path[:0] = [str(root / "ci/v4"), str(root / "ci"), str(root / "tests/peers")]
    ctx = types.SimpleNamespace(root=root, output=output, stages={}, lr=None, prepared=False, context={})
    value, slot = None, None
    try:
        slot = held_slot(root, CARD)  # before any build command
        tools = core()
        ctx.workspace = tools.workspace
        ctx.budget = budget = tools.budget
        ctx.policy, ctx.roots = budget.load_policy(), budget.load_roots()
        ctx.cfg = budget.host(ctx.roots, None, tools.workspace)
        ctx.env = dict(os.environ)
        ctx.context = {"os": platform.system().lower(), "arch": platform.machine(), "host": ctx.cfg["name"],
                       "platform": ctx.cfg["platform"], "core_tools": tools.lock["commit"]}
        sys.path.insert(0, str(root / SDK_WHEEL))
        import yuki_plugin_sdk
        import language_runner as lr
        import asr_host
        ctx.sdk, ctx.lr, ctx.lock = yuki_plugin_sdk, lr, lr.load_lock()
        ctx.place = lambda name, **kw: lr.Place(budget, ctx.cfg, ctx.policy, ctx.lock, name, ctx.env, root=root, **kw)
        ctx.meter = lr.Meter(budget, ctx.cfg, tools.workspace, ctx.lock, own=(root, Path(ctx.env["TMPDIR"])),
                             accounted=(output,))
        with checks.judged("the manifest and catalog"):
            manifest = manifest_checks(checks, ctx, asr_host)
        with checks.judged("the media stage"):
            record, value = stage(checks, ctx)
            ctx.stages["media"] = record
            stage_checks(checks, record, value)
            if value is not None:
                value["manifest"] = manifest
            elif record.get("traceback"):
                checks.check("the media stage's work ran to its end", False, detail=record["traceback"][-1800:])
    finally:
        for clause in K00:
            if not any(r.get("k00") == clause for r in checks.rows):
                checks.check(f"{clause} was judged", False, clause, detail="the run stopped before its scenario: " + (
                    "a worker or the stand-in Host failed" if ctx.prepared else
                    "the plugin's worker could not be built and installed"))
        checks.check("[S2] the evidence names the purchase key as the store keeps it: the MIME, the original's SHA-256, "
                     "the route and the Host's installation revision", all(w in KEY for w in (
                         "MIME", "SHA-256", "route", "revision")),
                     detail=KEY)
        env = os.environ
        places = sorted({(str(p), name) for name, p in [
            ("{output}", output), ("{output}", output.resolve()), ("{repo}", root), ("{repo}", root.resolve()),
            *(("{" + key + "}", Path(env[key])) for key in ("TMPDIR", "UV_CACHE_DIR") if env.get(key)),
            *(("{TMPDIR}", Path(env["TMPDIR"]).resolve()) for _ in [0] if env.get("TMPDIR")),
            *(("{workspace}", Path(p)) for p in [getattr(ctx, "workspace", None)] if p),
            ("{home}", Path.home())]}, key=lambda pair: -len(pair[0]))
        write(output, "asr-source.json", receipt(ctx, value), places)
        write(output, "owner-disposition.json", owner_disposition(), places)
        write(output, "k16-stages.json", {"card": CARD, "slot": slot, "stages": ctx.stages}, places)
        token = env.get("YUKI_V4_LEASE")
        holding = sorted(p.relative_to(output).as_posix() for p in output.rglob("*")
                         if token and p.is_file() and token.encode() in p.read_bytes())
        checks.check("no file this run wrote carries its K16 lease token", bool(token) and holding == [],
                     detail={"run_holds_a_lease": bool(token), "files_holding_it": holding})
        write(output, "assertions.json", checks.rows, places)
        write(output, "v4-delta-assertions.json", {
            clause: {"requirement": text, "checks": [r for r in checks.rows if r.get("k00") == clause]}
            for clause, text in K00.items()}, places)
    failed = checks.failures()
    if failed:
        raise AssertionError(f"{len(failed)} of {len(checks.rows)} checks failed: " + "; ".join(failed))
    return "asr-receipt.json", {
        "status": "PASS", "card": CARD, "checks": len(checks.rows), "build_slot": slot,
        "k16": {name: {k: r.get(k) for k in ("pre_stage", "peak_observed", "sampler_peak_observed", "post_stage",
                                             "post_cleanup", "seconds")} for name, r in ctx.stages.items()},
        "k00": {clause: len([r for r in checks.rows if r.get("k00") == clause]) for clause in K00}}
