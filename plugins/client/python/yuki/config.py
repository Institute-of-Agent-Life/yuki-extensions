"""The settings the `yuki` command reads: process environment first, then `.env` in the working directory."""

from __future__ import annotations

import os
import tomllib
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import dotenv_values


class CommandUnavailable(RuntimeError):
    """A command this deployment cannot run. The message names what is missing."""

    def __init__(self, command: str, missing: str) -> None:
        super().__init__(f"yuki {command} 不可用：{missing}")


class Settings:
    def __init__(self, env_file: Path = Path(".env")) -> None:
        # Names are case-insensitive, as upstream reads them.
        self._file = {k.upper(): v for k, v in dotenv_values(env_file, encoding="utf-8").items()}
        self._process = {k.upper(): v for k, v in os.environ.items()}

    def optional(self, name: str) -> str | None:
        return self._process.get(name, self._file.get(name))

    def get(self, name: str, default: str) -> str:
        value = self.optional(name)
        return default if value is None else value

    @property
    def admin_api_url(self) -> str:
        return self.get("ADMIN_API_URL", "http://127.0.0.1:8080")

    @property
    def client_public_url(self) -> str:
        """The address Yuki Desktop reaches this server at; empty when none is set."""
        value = self.get("CLIENT_PUBLIC_URL", "").strip().rstrip("/")
        if value:
            url = urlsplit(value)
            if (
                url.scheme not in {"http", "https"}
                or not url.hostname
                or url.username
                or url.password
                or url.query
                or url.fragment
            ):
                raise ValueError("CLIENT_PUBLIC_URL must be a client HTTP(S) base URL")
        return value

    @property
    def core_binary(self) -> str:
        return self.get("YUKI_CORE_BIN", "yuki-core")

    @property
    def core_data(self) -> Path:
        """The data directory of the Host that `yuki-core --data` names."""
        return Path(self.get("YUKI_CORE_DATA", "data"))

    @property
    def model_profiles_file(self) -> Path:
        """The named file, else the one the Host's own configuration names, else upstream's default."""
        if named := self.optional("MODEL_PROFILES_FILE"):
            return Path(named)
        configuration = self.core_data / "yuki.toml"
        if configuration.is_file():
            configured = tomllib.loads(configuration.read_text("utf-8")).get("model_profiles_file")
            if configured:
                return self.core_data / configured
        return Path("webui-config/model_profiles.toml")


def from_environment(name: str) -> str:
    """The value a `--from-env` option names. The option holds the name, never the value."""
    value = os.environ.get(name)
    if value is None:
        raise SystemExit("指定的环境变量不存在。")
    return value
