"""Explicit ASR wire protocols retain audio, transcript and failure facts."""

import base64
import json
from email import policy
from email.parser import BytesParser

import httpx
import pytest

from yuki_plugin_media.provider import ASRError, HTTPASRProvider


async def test_default_qwen_chat_audio_contract_is_unchanged():
    audio = b"original-mp3"
    calls = []

    def respond(request):
        calls.append(request)
        body = json.loads(request.content)
        assert request.url == "https://asr.test/v1/chat/completions"
        assert body["model"] == "qwen3-asr-flash"
        assert [message["role"] for message in body["messages"]] == ["user"]
        block = body["messages"][0]["content"][0]
        assert block["type"] == "input_audio"
        assert block["input_audio"]["data"] == (
            "data:audio/mpeg;base64," + base64.b64encode(audio).decode()
        )
        assert body["asr_options"] == {"enable_itn": False} and body["stream"] is False
        return httpx.Response(
            200, json={"choices": [{"finish_reason": "stop", "message": {"content": "原话"}}]}
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        provider = HTTPASRProvider(base_url="https://asr.test/v1", api_key="fixture", client=client)
        assert await provider.transcribe(audio) == "原话"
    assert len(calls) == 1


async def test_explicit_gemini_transcription_sends_original_multipart_audio():
    audio = b"original-mp3"
    calls = []

    def respond(request):
        calls.append(request)
        assert request.url == "https://agm.test/v1/audio/transcriptions"
        assert request.headers["authorization"] == "Bearer fixture"
        mime = b"Content-Type: " + request.headers["content-type"].encode() + b"\r\n\r\n"
        message = BytesParser(policy=policy.default).parsebytes(mime + request.content)
        parts = {
            part.get_param("name", header="content-disposition"): part
            for part in message.iter_parts()
        }
        assert parts["file"].get_filename() == "audio.mp3"
        assert parts["file"].get_content_type() == "audio/mpeg"
        assert parts["file"].get_payload(decode=True) == audio
        assert parts["model"].get_content().strip() == "gemini-3.8-flash"
        prompt = parts["prompt"].get_payload(decode=True).decode("utf-8")
        assert "逐字转写" in prompt and "原语言" in prompt
        return httpx.Response(200, json={"text": "  明天再说。\nSee you.  "})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        provider = HTTPASRProvider(
            base_url="https://agm.test/v1/",
            api_key="fixture",
            model="gemini-3.8-flash",
            protocol="audio_transcriptions",
            client=client,
        )
        assert await provider.transcribe(audio) == "明天再说。\nSee you."
    assert len(calls) == 1


@pytest.mark.parametrize(
    ("protocol", "status", "error"),
    [
        ("chat_completions", 401, "not_configured"),
        ("audio_transcriptions", 403, "not_configured"),
        ("chat_completions", 429, "rate_limited"),
        ("audio_transcriptions", 500, "provider_failed"),
    ],
)
async def test_protocol_failures_keep_original_category_without_retry(protocol, status, error):
    calls = []

    def respond(request):
        calls.append(request)
        return httpx.Response(status, json={"error": "actual provider failure"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        provider = HTTPASRProvider(
            base_url="https://asr.test/v1", api_key="fixture", protocol=protocol, client=client
        )
        with pytest.raises(ASRError, match=error):
            await provider.transcribe(b"mp3")
    assert len(calls) == 1


@pytest.mark.parametrize("protocol", ["chat_completions", "audio_transcriptions"])
@pytest.mark.parametrize(
    ("transcript", "error"), [(" \n\t", "no_speech"), (None, "invalid_response")]
)
async def test_invalid_transcript_retains_error_contract(protocol, transcript, error):
    payload = (
        {"text": transcript}
        if protocol == "audio_transcriptions"
        else {"choices": [{"finish_reason": "stop", "message": {"content": transcript}}]}
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _request: httpx.Response(200, json=payload))
    ) as client:
        provider = HTTPASRProvider(
            base_url="https://asr.test/v1", api_key="fixture", protocol=protocol, client=client
        )
        with pytest.raises(ASRError, match=error):
            await provider.transcribe(b"mp3")


from yuki_plugin_media.profile import Profile, migrate
from yuki_plugin_media import asr, codec
from yuki_plugin_media.audio import AudioTranscript, parse_transcripts, serialize_transcripts


def test_offline_migration():
    chat = {"base_url": "https://chat.test/v1", "key_ref": "CHAT_KEY", "fallback": "untouched"}
    vision = {"enabled": False, "provider": "Qwen", "base_url": "https://qwen.test", "key_ref": "QWEN_KEY"}
    assert migrate(asr={}, chat=chat, vision={}) is None
    assert migrate(asr={}, chat=chat, vision=vision).key_ref == "QWEN_KEY"
    for partial in ({"base_url": "https://speech.test"}, {"key_ref": "ASR_KEY"}):
        with pytest.raises(ValueError):
            migrate(asr=partial, chat=chat, vision=vision)
    chat.update(asr_capable=True, asr_protocol="deepseek", asr_model="deepseek-asr")
    before = dict(chat)
    profile = migrate(asr={}, chat=chat, vision=vision)
    assert chat == before and profile.protocol == "deepseek"
    assert profile.key_ref == "CHAT_KEY" and "fallback" not in profile.dump()
    assert profile.timeout_seconds == 60
    assert profile.max_download_bytes == asr.MAX_ORIGINAL == 10_485_760
    assert profile.max_duration_seconds == codec.MAX_SECONDS == 180
    assert profile.global_concurrency == asr.CONCURRENCY == 2
    assert profile.queue_max_pending == asr.MAX_PENDING == 8
    with pytest.raises(ValueError):
        profile.provider(lambda _: "")
    voices = (AudioTranscript("current", 2, "now"), AudioTranscript("reply", 8, "before"))
    assert parse_transcripts(serialize_transcripts(voices)) == voices


@pytest.mark.parametrize("protocol,path", [
    ("audio_transcriptions", "/audio/transcriptions"), ("chat_completions", "/chat/completions"),
    ("minimax", "/speech_to_text"), ("deepseek", "/tools/asr"), ("xai", "/stt"),
    ("gemini", "/models/voice:generateContent"),
])
async def test_restarted_explicit_profile(protocol, path, tmp_path):
    original = Profile("https://asr.test/v1", "ASR_KEY", protocol, "voice", 45, 1048576, 120, 3, 10)
    file = tmp_path / "asr.json"
    file.write_text(original.dump())
    profile = Profile(**json.loads(file.read_text()))
    assert original == profile
    requests = []

    def respond(request):
        requests.append(request)
        assert request.url.path == "/v1" + path and request.extensions["timeout"]["read"] == 45
        if protocol == "gemini":
            assert request.headers["x-goog-api-key"] == "unit-key"
            audio = json.loads(request.content)["contents"][0]["parts"][0]["inline_data"]
            assert audio == {"mime_type": "audio/mpeg", "data": "bXAz"}
            result = {"candidates": [{"finishReason": "STOP", "content": {
                "parts": [{"thought": True, "text": "hidden"}, {"text": "heard"}]}}]}
        else:
            assert request.headers["authorization"] == "Bearer unit-key"
            if protocol == "chat_completions":
                assert b"data:audio/mpeg;base64,bXAz" in request.content
                result = {"choices": [{"finish_reason": "stop", "message": {"content": "heard"}}]}
            else:
                assert (b"audio/wav" if protocol == "deepseek" else b"audio/mpeg") in request.content
                assert (b'name="model"' in request.content) == (protocol != "deepseek")
                result = {"text": "heard"}
        if len(requests) > 1:
            return httpx.Response(429, json={"error": "unit-key"})
        return httpx.Response(200, json=result)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        provider = profile.provider({"ASR_KEY": "unit-key"}.get, client=client)
        data = b"wav" if protocol == "deepseek" else b"mp3"
        assert provider.container == data.decode()
        assert await provider.transcribe(data) == "heard"
        with pytest.raises(ASRError, match="^rate_limited$") as error:
            await provider.transcribe(data)
        assert "unit-key" not in str(error.value) + file.read_text() and len(requests) == 2


def test_bounded_jobs(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    import threading
    import time

    worker = asr.Worker(tmp_path, {"YUKI_MEDIA_ASR_ROUTE": "voice"}, False)
    gate = threading.Event()
    ready = threading.Event()
    started = []

    def hold(job):
        started.append(job.key)
        if len(started) == 2:
            ready.set()
        gate.wait(5)
        return asr.failed("fixture")

    monkeypatch.setattr(asr.Job, "work", hold)
    monkeypatch.setattr(asr, "sniff", lambda data, mime: (mime, "wav"))
    monkeypatch.setattr(asr, "read_original", lambda wire, handle, budget: (b"wav", handle, "audio/wav"))

    def request(i):
        return worker.transcribe(None, {"handle": str(i), "revision": "r1",
            "arguments": {"media": {"event": i, "slot": 0}}})

    with ThreadPoolExecutor(max_workers=8) as pool:
        running = [pool.submit(request, i) for i in range(8)]
        try:
            assert ready.wait(2)
            deadline = time.monotonic() + 2
            while len(worker.jobs) < 8 and time.monotonic() < deadline:
                time.sleep(0.01)
            assert len(worker.jobs) == 8
            assert request(9) == asr.failed("busy")
            assert len(started) == 2
        finally:
            gate.set()
        assert all(task.result() == asr.failed("fixture") for task in running)
    worker.close()
