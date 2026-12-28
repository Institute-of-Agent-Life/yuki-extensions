"""Exercise only installed media wheel code. Native calls use a receipt-aware Host fixture."""

from contextlib import contextmanager
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
import base64
import hashlib
import json
import subprocess
import sys

from PIL import Image
from yuki_plugin_media import Refused
from yuki_plugin_media.__main__ import PURPOSES
from yuki_plugin_media.messages import ChatImage, ChatRequest
from yuki_plugin_media.request_media import (
    MEDIA_NOT_CARRIED, carry_request_media, media_source_withheld, request_image_limit, tool_media_observation
)
from yuki_plugin_media.video import Result, Selection, State, dispatch


def digest(data):
    return hashlib.sha256(data).hexdigest()


class Wire:
    def __init__(self):
        self.opens = []
        self.sources = {}
        self.images = {}
        self.revoked = False

    def call(self, method, params, timeout):
        handle = params["handle"]
        assert handle == "second"
        if method == "media.open":
            self.opens.append(handle)
            if self.revoked:
                raise Refused()
            data = self.sources[handle]
            at = params["offset"]
            page = data[at:at+params["length"]]
            return dict(version=digest(data), offset=at, mime="application/octet-stream", total=len(data),
                        bytes=base64.b64encode(page).decode(), done=at + len(page) == len(data))
        assert method == "media.publish"
        image = self.images.setdefault(params["key"], bytearray())
        assert len(image) == params["offset"]
        image.extend(base64.b64decode(params["bytes"]))
        return dict(next_offset=len(image), artifact_id=params["key"], version=digest(image),
                    complete=len(image) == params["size"])


def inspect(ffmpeg, movie):
    wire = Wire()
    wire.sources["first"] = Path("unselected.pdf").read_bytes()
    worker = SimpleNamespace(ffmpeg=ffmpeg, erased=set())

    def run(content, purpose="inspect", **fields):
        wire.images.clear()
        wire.sources["second"] = content
        args = dict(media=dict(event=11, slot=1), purpose=purpose, **fields)
        return PURPOSES[purpose](wire, worker, {"handle": "second", "arguments": args})

    pdf = Path("good.pdf").read_bytes()
    pages = run(pdf)["data"]
    assert pages["source"] == {"event": 11, "slot": 1}
    assert "Selected page two" in pages["text"] and "UNSELECTED" not in pages["text"]
    assert pages["version"] == digest(pdf)
    for path in ("empty.pdf", "corrupt.pdf", "encrypted.pdf"):
        assert not run(Path(path).read_bytes())["ok"]
    assert not run(pdf, version="old")["ok"]
    wire.revoked = True
    assert not run(pdf)["ok"]
    wire.revoked = False
    assert not run(bytes(16 * 1024 * 1024 + 1))["ok"]
    photo = BytesIO()
    Image.new("RGB", (32, 32), "blue").save(photo, format="MPO", save_all=True,
                                             append_images=[Image.new("RGB", (32, 32), "red")])
    assert run(photo.getvalue())["data"]["format"] == "MPO"
    cover = Image.open(BytesIO(next(iter(wire.images.values()))))
    assert cover.getpixel((0, 0))[2] > 200
    result = run(movie, "frames")["data"]
    assert result["limit_frames"] == 16
    assert [f["seconds"] for f in result["frames"]] == [0, 1, 2]
    assert all(v.startswith(b"\x89PNG") for v in wire.images.values())
    subset = run(movie, "frames", seconds=1, remaining_frames=1)["data"]
    assert len(subset["images"]) == 1 and subset["frames"][0]["seconds"] == 1
    assert not run(movie, "frames", remaining_frames=0)["ok"]
    assert set(wire.opens) == {"second"}
    return {"movie": result, "pdf": pages, "selected_slot": 1, "mpo": "cover"}


def window():
    assert [request_image_limit("anthropic_messages", n) for n in (3, 20, 32)] == [3, 20, 20]
    assert request_image_limit("chat_completions", 32) == 32
    img = ChatImage("data:image/png;base64,YWJj")
    old = tool_media_observation("old", (img, img))
    new = tool_media_observation("new", (img,))
    original = ChatRequest((old, new))
    replaced = set()

    def carry(size, withheld=None):
        return carry_request_media(original, max_frames=32, max_bytes=size, replaced=replaced, withheld=withheld)

    limited = carry(2 * len(img.data_url))
    assert not limited.messages[0].images and limited.messages[1].images == (img,)
    assert MEDIA_NOT_CARRIED in limited.messages[0].content
    assert carry(9999) == limited
    gone = carry(9999, {"new": "expired"})
    assert not gone.messages[1].images and media_source_withheld("expired") in gone.messages[1].content
    assert original.messages[0].images == (img, img)


class Host:
    def __init__(self, movie, state):
        self.movie, self.state = movie, state
        self.sent = self.sampled = 0
        self.staged = self.cancel = False

    def open_original(self, event, slot, version):
        assert (event, slot) == (33, 1)
        return self.movie

    def cancelled(self):
        return self.cancel

    def frames(self, selection):
        self.sampled += 1
        return "frames"

    @contextmanager
    def stage(self, protocol, video):
        assert base64.b64decode(video.base64) == self.movie
        self.staged = True
        self.cancel = self.state == State.CANCELLED
        try:
            yield video
        finally:
            self.staged = False

    def send_once(self, selection, prepared):
        self.sent += 1
        if self.state == State.UNKNOWN:
            raise TimeoutError()
        return Result(self.state, "receipt", "00:01 blue", True)


def native(movie):
    selected = Selection(33, 1, digest(movie))
    report = {}
    for state in State:
        host = Host(movie, state)
        response = dispatch(selected, host=host, protocol="responses", video_input=True)
        assert not host.staged and host.sent == int(state != State.CANCELLED)
        if state in (State.REJECTED, State.UNSUPPORTED):
            assert response == "frames" and host.sampled == 1
        else:
            assert response.state == state and not host.sampled
        if state == State.READ:
            assert response.audio and response.receipt == "receipt" and "00:01" in response.text
        report[state] = dict(dispatches=host.sent, sampled=host.sampled)
    for value, subscription in ((True, True), (False, False), (None, False)):
        host = Host(movie, State.READ)
        assert dispatch(selected, host=host, protocol="gemini", video_input=value,
                        subscription=subscription) == "frames"
        assert not host.sent
    for invalid in (None, movie + b"changed"):
        try:
            selected.resolve(Host(invalid, State.READ).open_original)
        except PermissionError:
            continue
        raise AssertionError("revoked or changed sent attachment")
    return report


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("requires assertions")
    ffmpeg = sys.argv[1]
    subprocess.run([ffmpeg, "-nostdin", "-v", "error", "-f", "lavfi", "-i", "color=blue:s=64x64:r=8:d=3",
                    "-threads", "1", "-c:v", "libx264", "-movflags", "+faststart", "probe.mp4"],
                   env={}, check=True, timeout=10)
    movie = Path("probe.mp4").read_bytes()
    window()
    print(json.dumps({"inspection": inspect(ffmpeg, movie), "native_fixture": native(movie)}))
