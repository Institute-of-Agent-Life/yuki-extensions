"""Read one Host-approved handle. Decode over pipes and recheck the original before returning."""

import base64
import json
import math
import subprocess
import sys
import threading
import time

from . import Refused, Unanswered, Unavailable, asr, codec

MAX_BYTES = 16 * 1024 * 1024
MAX_FRAMES = 16
SLOTS = threading.BoundedSemaphore(2)


def decode(data, deadline):
    # The decoder runs without inherited environment or application imports. Limit decompression
    # before loading optional libraries. Only stdin and stdout carry document or image content.
    result = subprocess.run([sys.executable, "-I", "-B", "-m", "yuki_plugin_media.document"],
                            input=data, env={}, stderr=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            timeout=max(0, deadline - time.monotonic()), check=True)
    return json.loads(result.stdout)


def frames(ffmpeg, data, count, at, deadline):
    if not 0 < count <= MAX_FRAMES or not math.isfinite(at) or not 0 <= at < 600:
        raise Unavailable("invalid_window")
    container = "mov" if data[4:8] == b"ftyp" else "matroska"
    # Keep each frame as an independent PNG. The FFmpeg process can only open pipes.
    command = [codec.approved(ffmpeg), "-nostdin", "-v", "error", "-max_alloc", "33554432",
               "-protocol_whitelist", "pipe", "-threads", "1", "-f", container, "-i", "pipe:0",
               "-an", "-sn", "-dn", "-map", "0:v:0", "-ss", str(at), "-vf",
               "fps=1,scale=512:512:force_original_aspect_ratio=decrease", "-frames:v", str(count),
               "-threads", "1", "-c:v", "png", "-f", "image2pipe", "pipe:1"]
    result = subprocess.run(command, input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            check=True, env={}, timeout=max(0, deadline - time.monotonic()))
    payload = result.stdout
    images = []
    offset = 0
    while offset < len(payload):
        start = offset
        if not payload.startswith(b"\x89PNG\r\n\x1a\n", start) or len(images) >= count:
            raise Unavailable("invalid_frame")
        offset += 8
        while True:
            typ = payload[offset+4:offset+8]
            offset += int.from_bytes(payload[offset:offset+4], "big") + 12
            if offset > len(payload):
                raise Unavailable("invalid_frame")
            if typ == b"IEND":
                break
        images.append(payload[start:offset])
    if not images:
        raise Unavailable("video_unreadable")
    return images


def publish(wire, handle, budget, index, data):
    digest = asr.sha(data)
    for offset in range(0, len(data), asr.PAGE):
        chunk = data[offset:offset + asr.PAGE]
        result = wire.call("media.publish", {
            "handle": handle, "key": f"frame-{digest}-{index}", "filename": f"frame-{index}.png",
            "kind": "image", "mime": "image/png", "digest": digest, "size": len(data),
            "offset": offset, "bytes": base64.b64encode(chunk).decode()}, budget.left())
        if result.get("next_offset") != offset + len(chunk):
            raise Unavailable("incomplete_publication")
    if result.get("complete") is not True or result.get("version") != digest or not result.get("artifact_id"):
        raise Unavailable("incomplete_publication")
    return {"artifact_id": result["artifact_id"], "version": digest}


def inspect(wire, worker, params):
    handle, args = params["handle"], params["arguments"]
    source = args["media"]
    if not SLOTS.acquire(blocking=False):
        return asr.failed("busy")
    try:
        budget = asr.Budget()
        data, version, _ = asr.read_original(wire, handle, budget, limit=MAX_BYTES)
        if args.get("version", version) != version:
            raise Unavailable("source_changed")

        def check():
            page = wire.call("media.open", {"handle": handle, "offset": 0, "length": 1}, budget.left())
            if page.get("version") != version or source.get("event") in worker.erased:
                raise Unavailable("source_changed")

        check()
        images = []
        if data[4:8] == b"ftyp" or data.startswith(b"\x1aE\xdf\xa3"):
            count = min(MAX_FRAMES, args.get("clip_frames", MAX_FRAMES), args.get("remaining_frames", MAX_FRAMES))
            at = args.get("seconds", 0)
            if type(count) is not int or type(at) not in (int, float):
                raise Unavailable("invalid_window")
            images = frames(worker.ffmpeg, data, count, at, budget.end - asr.RESERVE)
            details = {"kind": "video", "limit_frames": count, "frames": [
                {"index": i, "seconds": at + i, "sha256": asr.sha(image)} for i, image in enumerate(images)]}
        elif args["purpose"] == "inspect":
            details = decode(data, budget.end - asr.RESERVE)
            if "png" in details:
                images.append(base64.b64decode(details.pop("png"), validate=True))
        else:
            raise Unavailable("unsupported_media")
        if images:
            details["images"] = []
            for i, image in enumerate(images):
                check()
                details["images"].append(publish(wire, handle, budget, i, image))
        check()
        return {"ok": True, "data": dict(details, state="read", source=source, version=version)}
    except Unavailable as exc:
        return asr.failed(str(exc))
    except (Refused, Unanswered, ValueError, TypeError, subprocess.SubprocessError, OSError):
        return asr.failed("media_unreadable")
    finally:
        SLOTS.release()
