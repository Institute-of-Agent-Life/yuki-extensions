"""Offline API export against the pinned Desktop consumer, after dependency preparation."""
import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

SOURCE = "704dd0bb48d25cd2997aa7cb1deb61aa456221d8"
DESKTOP = "4157b0bb6064b39faffda2aa4323ae7b02a28c27"
METHODS = {"get", "put", "post", "delete", "options", "head", "patch", "trace"}


def sha(data):
    return hashlib.sha256(data).hexdigest()


def encode(value):
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode()


def check_refs(doc, value):
    if isinstance(value, dict):
        if "$ref" in value:
            ref = value["$ref"]
            if not ref.startswith("#/"):
                raise ValueError("non-local reference")
            node = doc
            for part in ref[2:].split("/"):
                key = part.replace("~1", "/").replace("~0", "~")
                if not isinstance(node, dict) or key not in node:
                    raise ValueError("missing reference " + ref)
                node = node[key]
        for child in value.values():
            check_refs(doc, child)
    elif isinstance(value, list):
        for child in value:
            check_refs(doc, child)


def compare(a, b, differences, path=""):
    if type(a) is not type(b):
        raise ValueError("type drift " + path)
    if isinstance(a, dict):
        if a.keys() != b.keys():
            raise ValueError("key drift " + path)
        for key in a:
            compare(a[key], b[key], differences, path + "/" + key)
    elif isinstance(a, list):
        if path.endswith("/enum") and all(isinstance(item, str) for item in a + b):
            if sorted(a) != sorted(b):
                raise ValueError("enum drift " + path)
            if a != b:
                differences.append(dict(path=path, exported=a, desktop=b))
        else:
            if len(a) != len(b):
                raise ValueError("array size drift " + path)
            for i, (left, right) in enumerate(zip(a, b)):
                compare(left, right, differences, path + "/" + str(i))
    elif a != b:
        raise ValueError("value drift " + path)


def inventory(source, documents, expected):
    if any(item["commit"] != SOURCE or item["repository"] != "https://github.com/YuanYeYouTao/Yuki"
           for item in (source, source["admin"])):
        raise ValueError("wrong source")
    if source["apiRevision"] != 21 or documents["client"]["info"]["x-yuki-api-revision"] != 21:
        raise ValueError("wrong revision")
    actual = {}
    for api, data in documents.items():
        if data["info"]["version"] != "4.2.1":
            raise ValueError("wrong version")
        for path, operations in data["paths"].items():
            for method, spec in operations.items():
                if method in METHODS:
                    actual[api, path, method.upper()] = spec["operationId"]
        check_refs(data, data)
    required = {(r["api"], r["path"], r["method"]): r["operation_id"] for r in expected}
    if len(expected) != 131 or len(required) != 131 or actual != required:
        raise ValueError("operation drift")
    return [{"api": k[0], "path": k[1], "method": k[2], "operation_id": v}
            for k, v in sorted(actual.items())]


def run(root, output):
    inputs = Path(os.environ["YUKI_OPENAPI_INPUT"])
    desktop = inputs / "desktop"
    sources = (inputs / "upstream-sources.json").read_bytes()
    index = (inputs / "api-operations.json").read_bytes()
    if (sha(sources) != "4076e274b863b289f8166d15221d16ae25d3c80855552fdb165a11c32af8bd3c"
            or sha(index) != "5fc8a1c39f41a9377e9f574d77d50a0e86fc4168aee03f24e0637f07ba4bb166"):
        raise ValueError("untrusted source or inventory")
    audit = json.loads(index)
    source = json.loads(sources)
    if source["commit"] != SOURCE or audit["commit"] != SOURCE or audit["reference"] != DESKTOP:
        raise ValueError("source mismatch")
    for name, blob in source["files"].items():
        if name.startswith("src/") or name == "uv.lock":
            data = (inputs / name).read_bytes()
            if hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest() != blob:
                raise ValueError("source drift " + name)
    def offline(event, args):
        if event in {"socket.connect", "socket.getaddrinfo"}:
            raise RuntimeError("network access during contract export")

    sys.addaudithook(offline)
    sys.path.insert(0, str(inputs / "src"))
    from fastapi import FastAPI
    from yuki import __version__
    from yuki.admin_api.http import attach_admin_api
    from yuki.client_api.openapi import client_openapi

    def unavailable():
        raise RuntimeError("export cannot execute handlers")

    admin = FastAPI(title="Yuki management API", version=__version__)
    attach_admin_api(admin, unavailable)
    docs = {"client": client_openapi(), "admin": admin.openapi()}
    lock = json.loads((desktop / "contracts/source.json").read_bytes())
    rows = inventory(lock, docs, audit["operations"])
    bundle = dict(commit=SOURCE, desktop=DESKTOP, files={}, operations=len(rows))
    for api, doc in docs.items():
        data = encode(doc)
        file = api + "-api.openapi.json"
        (output / file).write_bytes(data)
        original = (desktop / "contracts" / file).read_bytes()
        if sha(original) != audit["artifacts"][api]["desktop_sha256"]:
            raise ValueError("consumer digest mismatch")
        changes = []
        compare(doc, json.loads(original), changes)
        bundle["files"][api] = dict(export_sha256=sha(data), desktop_sha256=sha(original),
                                    enum_order=changes, schemas=len(doc["components"]["schemas"]))
    bad = []
    for name in ("source", "revision", "route", "reference", "array"):
        modified = copy.deepcopy(docs)
        candidate = copy.deepcopy(lock)
        if name == "source":
            candidate["commit"] = "0"*40
        elif name == "revision":
            modified["client"]["info"]["x-yuki-api-revision"] = 20
        elif name == "route":
            modified["client"]["paths"].pop(rows[-1]["path"])
        elif name == "reference":
            modified["admin"]["components"]["schemas"]["Broken"] = {"$ref": "#/components/schemas/Absent"}
        try:
            if name == "array":
                compare({"required": ["a", "b"]}, {"required": ["b", "a"]}, [])
            else:
                inventory(candidate, modified, audit["operations"])
        except ValueError:
            bad.append(name)
        else:
            raise AssertionError("accepted " + name)
    subprocess.run(["node", "build-tools/check-contract.mjs"], cwd=desktop, check=True)
    types = {n: sha((desktop / "src/shared" / n).read_bytes())
             for n in ("admin-contract.gen.ts", "contract.gen.ts")}
    for n, value in (("client-rev21-route-inventory", rows), ("desktop-consumer-lock", lock),
                     ("generated-dto-diff", dict(matched=types, rejected=bad)), ("contract-bundle", bundle)):
        (output / (n + ".json")).write_bytes(encode(value))
    (output / "contract-bundle.sha256").write_text(sha(encode(bundle)) + "  contract-bundle.json\n")
    return "api-validation.json", dict(operations=len(rows), rejected=bad, matched=types)
