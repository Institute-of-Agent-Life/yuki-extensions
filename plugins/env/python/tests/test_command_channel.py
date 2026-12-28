"""The original Unix transport and supervisor, with test-only private input."""
import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
from uuid import uuid4

from tests.unit.test_terminal_environment import manager_at
from yuki.sandbox.client import SandboxClient
from yuki.sandbox.environment_supervisor import OutputMask


async def test_socket_replay_and_work_binding(tmp_path):
    manager = manager_at(tmp_path)
    try:
        with tempfile.TemporaryDirectory() as d:
            socket = Path(d) / "m"
            client = SandboxClient(socket)
            async with await asyncio.start_unix_server(manager.serve, socket):
                key, work = str(uuid4()), str(uuid4())
                args = {"command": "printf retained", "tty": True, "on_finish": "keep"}
                async def submit(command):
                    return await client.execute("terminal_exec", command, request_id=key,
                                                source={"work_id": work, "person_id": "fixture-owner"})

                assert (await submit(dict(args, on_finish="close")))["error"] == "close_on_finish_requires_work"
                assert manager.queue.empty()
                first = await submit(args)
                assert (await submit(args))["run_id"] == first["run_id"]
                assert (await submit(dict(args, tty=False)))["error"] == "idempotency_conflict"
                assert manager.queue.qsize() == 1
                payload = manager.db.execute("SELECT payload FROM jobs WHERE id=?", (first["run_id"],)).fetchone()[0]
                assert json.loads(payload) == {"command": args["command"], "tty": True, "env": {"YUKI_WORK_ID": work}}
            missing = await client.execute("environment_status", {}, request_id=str(uuid4()))
            assert missing["error"] == "sandbox_unavailable"
    finally:
        await manager.close()


async def test_private_supervisor_masks_and_forgets(tmp_path):
    value = "synthetic-" + uuid4().hex
    mask = OutputMask({"DEMO": value}, interactive=False)
    assert mask.feed(value[:8].encode()) == b""
    assert mask.feed(value[8:].encode()) == "[密钥:DEMO]".encode()
    manager = manager_at(tmp_path)
    try:
        for private in (True, False):
            job = str(uuid4())
            args = {"cwd": str(tmp_path), "command": 'printf "%s %s %s" "$YUKI_JOB_ID" "$YUKI_WORK_ID" "$DEMO"'}
            if private:
                args.update(secrets=["DEMO"], env={"YUKI_WORK_ID": "work-a"})
            manager.prepare_spec(job, args, "terminal_exec")
            code = """
import sys
from pathlib import Path
from yuki.sandbox import environment_supervisor as s
root, job, private = sys.argv[1:]
s.Path = lambda name: Path(root) if name == '/var/lib/yuki-runtime' else Path(name)
sys.argv = ['supervisor', job]
raise SystemExit(s.private_main() if private == 'True' else s.main())
"""
            env = dict(os.environ, YUKI_WORK_ID="old-work")
            env.pop("DEMO", None)
            process = await asyncio.create_subprocess_exec(
                sys.executable, "-c", code, str(manager.runtime_root), job, str(private),
                env=env, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.DEVNULL)
            try:
                data = (json.dumps({"DEMO": value}) + "\n").encode() if private else b""
                await asyncio.wait_for(process.communicate(data), 10)
                assert process.returncode == 0
            finally:
                if process.returncode is None:
                    process.kill()
                    await process.wait()
            folder = manager.runtime_root / job
            output = b"".join(p.read_bytes() for p in sorted((folder / "state").glob("output-*.log")))
            assert output.decode() == job + (" work-a [密钥:DEMO]" if private else "  ")
            assert all(value.encode() not in p.read_bytes() for p in folder.rglob("*") if p.is_file())
    finally:
        await manager.close()
