"""Run with the installed distribution's isolated interpreter, outside the checkout."""
import hashlib
import json
from pathlib import Path
import sys


def offline(event, _):
    if event in ("socket.connect", "socket.getaddrinfo"):
        raise RuntimeError("offline handbook attempted network access")


sys.addaudithook(offline)
from yuki import handbook

installed = Path(handbook.__file__).resolve().parent
assert installed.is_relative_to(Path(sys.prefix)) and handbook.page("not-in-this-release") is None
assert (installed / "CHANGELOG.md").read_bytes() == Path(sys.argv[1]).read_bytes()
assert "## 4.2.1" in handbook.page("changelog").body
assert "超级管理员" in handbook.page("permissions").body
assert "read_webpage" in handbook.page("web-search").body
records = {}
for page in handbook.pages():
    assert handbook.page(page.name) == page and page.name not in records
    assert page.keywords and page.summary and page.body
    headings = {line[3:] for line in page.body.splitlines() if line.startswith("## ")}
    required = {"做什么", "怎么说", "谁能用"} if page.kind == "feature" else {"为什么这样", "怎么判断", "原文"}
    assert required <= headings, (page.name, required - headings)
    assert page.name == "changelog" or "tavily" not in page.body.casefold()
    records[page.name] = dict(kind=page.kind, body_sha256=hashlib.sha256(page.body.encode()).hexdigest())
assert len(records) == 79
questions = json.loads(Path(sys.argv[2]).read_bytes())
assert questions and all(item["page"] in records for item in questions)
Path(sys.argv[3]).write_text(json.dumps(dict(pages=records, question_targets=len(questions)), sort_keys=True))
