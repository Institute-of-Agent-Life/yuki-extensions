"""The pinned FFmpeg, run directly: approved by the SHA-256 of the very file ffmpeg.lock.json pins for this platform,
never by its version or by a program found on PATH. It reads one original of one whitelisted container from a pipe and
writes 16 kHz mono 16-bit PCM to a pipe, with an empty environment, bounded in time, bytes and memory. No file is
written: when the worker ends, the decoder's pipes close and it ends with them, leaving nothing behind."""

import hashlib
import json
import os
import platform
import subprocess
import sys
import threading
import time
from importlib.resources import files

from . import Cancelled, Unavailable

LOCK = json.loads(files(__package__).joinpath("ffmpeg.lock.json").read_bytes())
RATE = 16000
MAX_SECONDS = 180
# 16-bit mono samples: the most a decode may give, and the least that is audio at all (10 ms).
MAX_PCM = RATE * 2 * MAX_SECONDS
MIN_PCM = RATE * 2 // 100
MAX_STDERR = 4096


def platform_key():
    """This platform as the lock names it: macos-arm64, linux-arm64, linux-x86_64."""
    system = {"darwin": "macos", "win32": "windows"}.get(sys.platform, "linux")
    machine = platform.machine().lower()
    machine = {"amd64": "x86_64", "aarch64": "arm64"}.get(machine, machine)
    return f"{system}-{machine}"


_APPROVED = {}
_APPROVING = threading.Lock()


def approved(path):
    """path, when it is the file the lock pins for this platform. A file is read whole once per identity (device,
    inode, size, mtime), so a binary replaced in place is read again."""
    pin = LOCK["platforms"].get(platform_key())
    if pin is None:
        raise Unavailable("ffmpeg_unpinned_platform")
    if not path or not os.path.isabs(path):
        raise Unavailable("ffmpeg_not_configured")
    try:
        st = os.stat(path)
    except OSError:
        raise Unavailable("ffmpeg_not_configured") from None
    identity = (path, st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
    with _APPROVING:
        if identity not in _APPROVED:
            digest = hashlib.sha256()
            with open(path, "rb") as stream:
                while chunk := stream.read(1 << 20):
                    digest.update(chunk)
            _APPROVED[identity] = digest.hexdigest() == pin["binary_sha256"]
    if not _APPROVED[identity]:
        raise Unavailable("ffmpeg_unverified")
    return path


def check_wav(data):
    """A RIFF WAVE of PCM or float samples, one fmt and one data chunk, at most MAX_SECONDS long."""
    end = len(data)
    if end < 12 or data[:4] != b"RIFF" or data[8:12] != b"WAVE" or int.from_bytes(data[4:8], "little") != end - 8:
        raise Unavailable("invalid_audio")
    offset, byte_rate, samples = 12, None, None
    while offset + 8 <= end:
        name, size = data[offset:offset + 4], int.from_bytes(data[offset + 4:offset + 8], "little")
        offset += 8
        if offset + size > end:
            raise Unavailable("invalid_audio")
        if name == b"fmt " and size >= 16:
            fmt = data[offset:offset + size]
            encoding = int.from_bytes(fmt[0:2], "little")
            rate, stride = int.from_bytes(fmt[4:8], "little"), int.from_bytes(fmt[12:14], "little")
            if byte_rate is not None or encoding not in (1, 3, 0xFFFE) or rate == 0 or stride == 0:
                raise Unavailable("invalid_audio")
            byte_rate = rate * stride
        elif name == b"data":
            if samples is not None:
                raise Unavailable("invalid_audio")
            samples = size
        offset += size + (size & 1)
    if byte_rate is None or not samples or offset != end:
        raise Unavailable("invalid_audio")
    if samples > byte_rate * MAX_SECONDS:
        raise Unavailable("audio_limit")


def wav(pcm):
    """16 kHz mono 16-bit PCM as a RIFF WAVE, the same bytes for the same samples."""
    fmt = (1).to_bytes(2, "little") + (1).to_bytes(2, "little") + RATE.to_bytes(4, "little") + \
        (RATE * 2).to_bytes(4, "little") + (2).to_bytes(2, "little") + (16).to_bytes(2, "little")
    body = b"WAVE" + b"fmt " + len(fmt).to_bytes(4, "little") + fmt + b"data" + len(pcm).to_bytes(4, "little") + pcm
    return b"RIFF" + len(body).to_bytes(4, "little") + body


def _drain(stream, sink, limit):
    """stream read to its end into sink, keeping at most limit + 1 bytes, so an overrun is seen and nothing more
    is held."""
    with stream:
        while chunk := stream.read(1 << 16):
            if sum(map(len, sink)) <= limit:
                sink.append(chunk)


def _feed(stream, data):
    try:
        with stream:
            stream.write(data)
    except (BrokenPipeError, OSError, ValueError):
        pass  # the decoder stopped reading; its exit status says why


def decode(ffmpeg, data, container, cancel, until):
    """The 16 kHz mono 16-bit PCM the pinned FFmpeg decodes from data, of the whitelisted container: proof that the
    bytes are audio it can read. Unavailable unless the decoder exits 0, says nothing at error level and gives at
    least 10 ms and at most MAX_SECONDS of samples; Cancelled once cancel is set; Unavailable past until (a monotonic
    time). The decoder stays a child of the worker on pipes only, so when the Host ends the worker alone
    (yuki-core src/host/process.rs:515-525) the decoder's pipes close and it ends too."""
    program = approved(ffmpeg)
    # Bit-exact output: the same original gives the same samples, so a repeated call sends the same request.
    argv = [program, "-nostdin", "-hide_banner", "-v", "error", "-max_alloc", "33554432",
            "-protocol_whitelist", "pipe", "-format_whitelist", container, "-threads", "1", "-f", container,
            "-i", "pipe:0", "-map", "0:a:0", "-vn", "-sn", "-dn", "-map_metadata", "-1", "-fflags", "+bitexact",
            "-flags:a", "+bitexact", "-t", str(MAX_SECONDS + 1), "-ac", "1", "-ar", str(RATE), "-c:a", "pcm_s16le",
            "-f", "s16le", "pipe:1"]
    child = subprocess.Popen(argv, env={}, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    out, err = [], []
    threads = [threading.Thread(target=_feed, args=(child.stdin, data), daemon=True),
               threading.Thread(target=_drain, args=(child.stdout, out, MAX_PCM), daemon=True),
               threading.Thread(target=_drain, args=(child.stderr, err, MAX_STDERR), daemon=True)]
    for thread in threads:
        thread.start()
    try:
        while child.poll() is None:
            if cancel.is_set():
                raise Cancelled()
            if time.monotonic() > until:
                raise Unavailable("decoder_timeout")
            if sum(map(len, out)) > MAX_PCM:
                raise Unavailable("audio_limit")
            time.sleep(0.01)
    finally:
        if child.poll() is None:
            child.kill()
        child.wait()
        for thread in threads:
            thread.join(5)
    pcm = b"".join(out)
    if child.returncode != 0 or b"".join(err).strip() or len(pcm) < MIN_PCM:
        raise Unavailable("invalid_audio")
    if len(pcm) > MAX_PCM:
        raise Unavailable("audio_limit")
    return pcm
