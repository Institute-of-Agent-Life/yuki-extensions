"""Exercise the real Manager CLI configuration before it claims any live resources."""
import os
from pathlib import Path
import sys
from unittest.mock import Mock

import pytest
from yuki.sandbox import manager, persistent


@pytest.mark.parametrize("profile,override,pinned,mode,image", [
    ("lite", "", "", "none", "base"),
    ("headless", "", "", "headless", "base-desktop"),
    ("desktop", "", "", "headed", "base-desktop"),
    ("desktop", "none", "", "none", "base"),
    ("lite", "headless", "", "headless", "base-desktop"),
    ("headless", "none", "custom", "none", "custom"),
])
async def test_cli_image_and_storage(monkeypatch, tmp_path, profile, override, pinned, mode, image):
    for key, value in dict(PROFILE=profile, BROWSER_MODE=override, IMAGE=pinned, PROJECT="sample").items():
        monkeypatch.setenv("YUKI_SANDBOX_" + key, value)
    monkeypatch.setenv("YUKI_ENVIRONMENT_IMAGE", "base")
    argv = ["manager"]
    for name in ("workspace", "root", "socket", "code", "media-cache", "snapshots"):
        argv.extend(["--" + name, str(tmp_path / name)])
    monkeypatch.setattr(sys, "argv", argv)
    class Configured(Exception):
        pass
    observed = Mock(side_effect=Configured)
    monkeypatch.setattr(persistent, "PersistentManager", observed)
    previous = os.umask(0o077)
    try:
        with pytest.raises(Configured):
            await manager.main()
    finally:
        os.umask(previous)
    args, options = observed.call_args
    assert args[0] == tmp_path / "root" and args[5] == tmp_path / "root/home"
    assert args[2] == image and options["browser_mode"] == mode
    assert options["project"] == "sample"
    assert options["profile"] == profile
    for name in ("code", "media-cache", "snapshots"):
        assert options[name.replace("-", "_")] == tmp_path / name
