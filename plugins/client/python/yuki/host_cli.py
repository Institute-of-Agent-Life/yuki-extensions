"""Run `yuki-core` beside its Host. No shell sees the arguments, and they travel on standard input: memory
text and titles in an argument would show in the process list."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from yuki.config import Settings
from yuki.safe_errors import HIDDEN, core_text

# What yuki-core reads after --arguments-stdin.
MAX_ARGUMENTS = 16 * 1024 * 1024


class HostRefused(RuntimeError):
    """The running Host received the operation and refused it; the text starts with the reason code."""

    @property
    def code(self) -> str:
        return str(self).partition(":")[0]


class CoreFailed(RuntimeError):
    """`yuki-core` itself failed: the Host is stopped, or a command on its files was refused."""

    def __init__(self, reason: str) -> None:
        super().__init__(f"yuki-core：{reason}")
        self.reason = reason


def core(
    settings: Settings,
    *arguments: str,
    data: Path | None = None,
    environment: Mapping[str, str] | None = None,
    result_on_failure: bool = False,
    locks: Sequence[int] = (),
) -> str:
    """The standard output of one `yuki-core --data DIR ...` run.

    The run has the descriptors of `locks` too, so that they stay held for as long as it works.
    """
    argv = [settings.core_binary, "--arguments-stdin"]
    given = json.dumps(["--data", str(data or settings.core_data), *arguments], ensure_ascii=False)
    if len(given.encode()) > MAX_ARGUMENTS:
        raise ValueError("参数超过上限（16 MiB）")
    try:
        done = subprocess.run(  # noqa: S603
            argv,
            input=given,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            env=environment,
            pass_fds=tuple(locks),
            check=False,
        )
    except FileNotFoundError:
        raise RuntimeError(f"找不到 {settings.core_binary}；用 YUKI_CORE_BIN 指定它") from None
    if done.returncode == 0 or (result_on_failure and done.stdout.strip()):
        return done.stdout
    raise _failure(done.stderr, done.returncode)


def _failure(stderr: str, code: int) -> RuntimeError:
    for line in reversed(stderr.splitlines()):
        try:
            report = json.loads(line)
            error = report["error"]
        except (ValueError, KeyError, TypeError):
            continue
        if isinstance(error, str):
            prefix, found, reason = error.partition("operator: ")
            if found and not prefix:
                try:
                    reason = str(json.loads(reason))
                except ValueError:
                    pass
                return HostRefused(core_text(reason) or f"refused: {HIDDEN}")
            # A sentence the core marks as public is its own: it repeats nothing it was given.
            return CoreFailed(error if report.get("public") is True else core_text(error) or HIDDEN)
    return CoreFailed(f"以状态 {code} 退出")


def operator(settings: Settings, *arguments: str) -> Any:
    """One operation of the running Host, over its private socket."""
    return json.loads(core(settings, "operator", *arguments))


def control(settings: Settings, verb: str, method: str, body: Mapping[str, Any]) -> Any:
    return operator(settings, "control", verb, method, json.dumps(body, ensure_ascii=False))
