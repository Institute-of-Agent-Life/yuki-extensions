"""Read a retired Code run's receipts, read-only: what the original Host recorded, never what a script said.

Code (the Monty VM and its Rust worker, EXT-023/024) retired in EXT-074. Its candidate runs left receipts in the
format their harness wrote: a folder with wire.jsonl, one JSON line per frame {"direction": "from_host" |
"from_plugin", "frame": <JSON-RPC>, "forwarded": bool}, beside result.json, after.json, model.json, binding.json,
native-feed-ack.json, before[-N].json with the cut[-N|-ready].json it was written at, and a manifest.json, there or
in a parent folder, mapping each file to its SHA-256.

The Host recorded every frame it sent, delivered or held, and each worker frame that reached it (forwarded absent or
true); a worker frame the transport held never reached it and counts for nothing. A child is known only from the
Host's receipts (its answers to tool.invoke and tool.resume) and its recovery projection (the children of
code.resume). A receipt with erased true says the Host erased the child's run: its operation is forgotten for good.
The script's output, its arguments, child results and snapshot bytes are never read into a report.
It executes nothing: no VM, no script, no process, no socket, no file write.

A report holds only what EXT-074 needs: the operation, paid and child receipts, and nothing of a forgotten run.
Where each field comes from:
  verified          the manifest's members this reader reads, and of them the missing, unlisted and mismatched;
                    ok only when every file the report used is listed and matches, and none listed is missing
  operations        per tool.call or code.resume the Host sent: operation, from the Host's params; outcome: the
                    worker's answer as the Host received it (ok, and its status word only)
    children        per ordinal: attempts (tool.invoke requests the Host received); operation and state from the
                    Host's receipts and recovery projection only; ack_sent (tool.resume ACKs the Host received);
                    ack_accepted (a Host receipt with fed true); refusals: each Host error answer, by method, ACK or
                    not, and code
    a forgotten one {operation, forgotten: true} and nothing else: the Host erased one of its children, or a
                    forget.request names one of its sources, names none, or its sources were not read in full (the
                    Host's code.sources pages, read in full only when the latest paging the worker began reached a
                    page whose next_cursor is null; a page without next_cursor is not the format)
  deliveries        per file: result.json deliveries and binding.json at run end, native-feed-ack.json
                    actual_receiver at its ack_denial frame; each by operation, tool and execution, and while a
                    forgotten operation is in the run, only those its kept children made
  paid              requests: the run's paid model requests from result.json (model_http_calls, else wire_count),
                    else model.json, else none; attempts: per after.json (run end, final) and before[-N].json (at
                    its cut frame, never final) the Host's paid attempts by state
A run that is not this format reports only {unreadable: {file, line, error}}: where, and what kind of error, never
the content.

python ci/legacy_code.py FOLDER [FOLDER...]   # one JSON report per folder; exit 1 when one is unreadable
"""

import hashlib
import json
import re
import sys
from pathlib import Path

FORMAT = "ext023-024-candidate-run-v1"
FILES = ("wire.jsonl", "result.json", "after.json", "model.json", "binding.json", "native-feed-ack.json")
DATED = re.compile(r"before(-[1-9][0-9]*)?\.json")
CUTS = re.compile(r"cut-([1-9][0-9]*|ready)\.json")
HEAD = {"format": FORMAT, "disposition": "legacy-readonly", "executable": False}
KINDS = {"str": str, "int": int, "bool": bool, "list": list, "object": dict}
RUN_END = {"at": "run end", "wire_line": None}


class Unreadable(Exception):
    """A file or journal line that is not the format: where it is and what kind of error, never its content."""

    def __init__(self, file, line, error):
        super().__init__(file, line, error)
        self.where = {"file": file, "line": line, "error": error}


def read_here(name):
    """Whether this reader reads the file of that name."""
    return name in FILES or bool(DATED.fullmatch(name) or CUTS.fullmatch(name))


def cut_of(before):
    """The cut file a before[-N].json was written at."""
    return "cut-ready.json" if before == "before.json" else "cut" + before[len("before"):]


def need(holder, key, kind, where, optional=False):
    """holder[key] if it is of kind (an int is never a bool), None if it is absent or null and optional."""
    value = holder.get(key)
    if value is None and optional:
        return None
    if not isinstance(value, KINDS[kind]) or kind == "int" and isinstance(value, bool):
        raise Unreadable(*where, f"{key} is not {'an' if kind in ('int', 'object') else 'a'} {kind}")
    return value


def ints(values, key, where):
    if not isinstance(values, list) or not all(isinstance(v, int) and not isinstance(v, bool) for v in values):
        raise Unreadable(*where, f"{key} is not a list of ints")
    return values


def loads(data, file, line=None):
    """JSON from bytes or text, or Unreadable at file and line: not JSON, or nested past what Python decodes."""
    try:
        return json.loads(data)
    except ValueError:
        raise Unreadable(file, line, "not JSON") from None
    except RecursionError:
        raise Unreadable(file, line, "JSON nested too deep") from None


def journal(data):
    """Each journal line as (line, direction, frame, forwarded)."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise Unreadable("wire.jsonl", None, "not UTF-8") from None
    rows = []
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        where = ("wire.jsonl", number)
        row = loads(line, *where)
        if not isinstance(row, dict):
            raise Unreadable(*where, "row is not an object")
        if row.get("direction") not in ("from_host", "from_plugin"):
            raise Unreadable(*where, "direction is neither from_host nor from_plugin")
        frame = need(row, "frame", "object", where)
        forwarded = row.get("forwarded", True)
        if not isinstance(forwarded, bool):
            raise Unreadable(*where, "forwarded is not a bool")
        ident = frame.get("id")
        if not (ident is None or isinstance(ident, (str, int)) and not isinstance(ident, bool)):
            raise Unreadable(*where, "id is neither a string nor an int")
        if "method" in frame:
            need(frame, "method", "str", where)
            need(frame, "params", "object", where, optional=True)
        elif ("result" in frame) == ("error" in frame):
            raise Unreadable(*where, "frame is neither a request nor one answer")
        elif "error" in frame:
            need(need(frame, "error", "object", where), "code", "int", where)
        rows.append((number, row["direction"], frame, forwarded))
    return rows


def document(files, name, kind):
    value = loads(files[name], name)
    if not isinstance(value, KINDS[kind]):
        raise Unreadable(name, None, f"not {'an' if kind == 'object' else 'a'} {kind}")
    return value


def parse(files):
    """Every file this reader reads, parsed into its shape at once: the journal's rows and each JSON document."""
    if "wire.jsonl" not in files:
        raise Unreadable("wire.jsonl", None, "missing")
    parsed = {"wire.jsonl": journal(files["wire.jsonl"])}
    for name in files:
        if name == "wire.jsonl":
            continue
        parsed[name] = document(files, name, "list" if name in ("model.json", "binding.json") else "object")
        if CUTS.fullmatch(name):
            need(parsed[name], "frame", "object", (name, None))
    return parsed


class Run:
    """The journal replayed as the Host saw it: operations, their children and sources, the forgets."""

    def __init__(self):
        self.operations, self.handles, self.children, self.forgets, self.pending = {}, {}, {}, [], {}
        self.erased = set()

    def child(self, op, ordinal):
        return self.children.setdefault((op, ordinal), {
            "ordinal": ordinal, "attempts": 0, "operation": None, "state": None, "ack_sent": 0,
            "ack_accepted": False, "refusals": []})

    def receipt(self, op, row, where):
        """A Host child row: its answer to tool.invoke or tool.resume, or a child of its recovery projection."""
        if not isinstance(row, dict):
            raise Unreadable(*where, "a Host child row is not an object")
        if need(row, "erased", "bool", where, optional=True):
            self.erased.add(op)  # the Host forgot the child's run: no later row brings it back
            return
        found = {"ordinal": need(row, "ordinal", "int", where), "state": need(row, "state", "str", where),
                 "operation": need(row, "operation", "str", where),
                 "fed": need(row, "fed", "bool", where, optional=True)}
        if op is None:
            return
        child = self.child(op, found["ordinal"])
        child["operation"], child["state"] = found["operation"], found["state"]
        child["ack_accepted"] = child["ack_accepted"] or found["fed"] is True

    def call(self, method, params, where):
        """The Host starting (tool.call) or recovering (code.resume) a Code operation."""
        op, handle = need(params, "operation", "str", where), need(params, "handle", "str", where)
        self.handles[handle] = op
        self.operations.setdefault(op, {"outcome": "unanswered", "pages": None, "read": set()})
        if method == "code.resume":
            for row in need(params, "children", "list", where, optional=True) or []:
                self.receipt(op, row, where)
        return op

    def request(self, direction, frame, where):
        """A request: what its answer will need is taken from it here, at its own line, and kept until then."""
        method, params = frame["method"], frame.get("params") or {}
        asked = {"method": method}
        if direction == "from_host" and method in ("tool.call", "code.resume"):
            asked["op"] = self.call(method, params, where)
        elif direction == "from_host" and method == "forget.request":
            sources = params.get("sources")
            self.forgets.append(set() if sources is None else set(ints(sources, "sources", where)))
        elif direction == "from_plugin" and method in ("tool.invoke", "tool.resume", "code.sources"):
            # Only these answers belong to an operation, so only their handles are read.
            asked["op"] = op = self.handles.get(need(params, "handle", "str", where))
            if method == "code.sources":
                cursor = need(params, "cursor", "int", where, optional=True)
                if op in self.operations:
                    # A paging starts at no cursor; a page continues it only at the cursor its last page gave.
                    last = self.operations[op]["pages"]
                    asked["page"] = last if cursor and last and last["next"] == cursor else {
                        "whole": not cursor, "next": None, "complete": False}
                    self.operations[op]["pages"] = asked["page"]
            else:
                asked["ordinal"] = need(params, "ordinal", "int", where)
                asked["ack"] = method == "tool.resume" and need(params, "ack", "object", where,
                                                               optional=True) is not None
                child = self.child(op, asked["ordinal"])
                if method == "tool.invoke":
                    child["attempts"] += 1
                elif asked["ack"]:
                    child["ack_sent"] += 1
        if "id" in frame:
            self.pending[(direction, frame["id"])] = asked

    def answer(self, direction, frame, where):
        asked = self.pending.pop(("from_plugin" if direction == "from_host" else "from_host", frame.get("id")), None)
        if asked is None:
            return
        method, op = asked["method"], asked.get("op")
        error, result = frame.get("error"), frame.get("result")
        if direction == "from_host" and method in ("tool.invoke", "tool.resume"):
            if error is not None:
                self.child(op, asked["ordinal"])["refusals"].append(
                    {"method": method, "ack": asked["ack"], "code": error["code"]})
            else:
                self.receipt(op, result, where)
        elif direction == "from_host" and method == "code.sources" and "page" in asked:
            page = asked["page"]
            if error is not None:
                page["whole"] = False
                return
            if not isinstance(result, dict):
                raise Unreadable(*where, "a page of sources is not an object")
            if "next_cursor" not in result:
                raise Unreadable(*where, "next_cursor is missing")  # only an explicit null ends a paging
            self.operations[op]["read"].update(ints(result.get("sources"), "sources", where))
            page["next"] = need(result, "next_cursor", "int", where, optional=True)
            page["complete"] = page["whole"] and page["next"] is None
        elif direction == "from_plugin" and method in ("tool.call", "code.resume"):
            outcome = "error"
            if error is None:
                if not isinstance(result, dict):
                    raise Unreadable(*where, "the worker's answer is not an object")
                ok = need(result, "ok", "bool", where)
                data = need(result, "data", "object", where, optional=True) or {}
                outcome = "failed" if not ok else need(data, "status", "str", where, optional=True) or "answered"
            self.operations[op]["outcome"] = outcome

    def forgotten(self):
        """The operations the Host erased a child of, and those a forget reaches: it names one of their sources,
        names none, or they were not read in full."""
        hit = set(self.erased)
        for sources in self.forgets:
            for op, entry in self.operations.items():
                complete = entry["pages"] is not None and entry["pages"]["complete"]
                if not sources or not complete or entry["read"] & sources:
                    hit.add(op)
        return hit


def line_of(rows, frame, held=False):
    """The journal line that holds frame (one the transport held, if held), or None."""
    return next((number for number, _, f, forwarded in rows if f == frame and not (held and forwarded)), None)


def deliveries(parsed, rows, forgotten, kept):
    """Each delivery record by its source and watermark; with a forgotten operation in the run, only the deliveries
    its kept children made."""
    out = {}
    for name, key in (("result.json", "deliveries"), ("binding.json", None),
                      ("native-feed-ack.json", "actual_receiver")):
        if name not in parsed or key is not None and key not in parsed[name]:
            continue
        listed = parsed[name] if key is None else parsed[name][key]
        if not isinstance(listed, list):
            raise Unreadable(name, None, f"{key} is not a list")
        entries = []
        for item in listed:
            if not isinstance(item, dict):
                raise Unreadable(name, None, "a delivery is not an object")
            found = {k: need(item, k, "str", (name, None)) for k in ("operation", "tool", "execution")}
            entries.append({"forgotten": True} if forgotten and found["operation"] not in kept else found)
        watermark = RUN_END
        if name == "native-feed-ack.json":
            denial = parsed[name].get("ack_denial")
            watermark = {"at": "native-feed-ack.json ack_denial",
                         "wire_line": line_of(rows, denial) if isinstance(denial, dict) else None}
        out[name] = {"field": key, "watermark": watermark, "count": len(entries), "entries": entries}
    return out


def paid(parsed, rows):
    """The run's paid model requests, and the Host's paid attempts per dated record."""
    result = parsed.get("result.json", {})
    requests = {"count": None, "source": None}
    for key in ("model_http_calls", "wire_count"):
        if key in result:
            requests = {"count": need(result, key, "int", ("result.json", None)), "source": f"result.json {key}"}
            break
    else:
        if "model.json" in parsed:
            requests = {"count": len(parsed["model.json"]), "source": "model.json"}
    attempts = {}
    for name in sorted(parsed):
        if not (name == "after.json" or DATED.fullmatch(name)) or "attempts" not in parsed[name]:
            continue
        listed, states = parsed[name]["attempts"], {}
        if not isinstance(listed, list):
            raise Unreadable(name, None, "attempts is not a list")
        for entry in listed:
            if not (isinstance(entry, list) and len(entry) > 1 and isinstance(entry[1], str)):
                raise Unreadable(name, None, "an attempt is not [id, state, ...]")
            states[entry[1]] = states.get(entry[1], 0) + 1
        cut = None if name == "after.json" else cut_of(name)
        watermark = RUN_END if cut is None else {
            "at": cut, "wire_line": line_of(rows, parsed[cut]["frame"], held=True) if cut in parsed else None}
        attempts[name] = {"field": "attempts", "watermark": watermark, "final": cut is None, "count": len(listed),
                          "states": states}
    return {"requests": requests, "attempts": attempts}


def verify(files, manifest):
    """Every manifest member this reader reads, accounted for against the files it was given."""
    used = sorted(files)
    if manifest is None:
        return {"ok": False, "members": [], "missing": [], "unlisted": used, "mismatched": []}
    members = sorted(name for name in manifest if read_here(name))
    found = {"members": members, "missing": [name for name in members if name not in files],
             "unlisted": [name for name in used if name not in manifest],
             "mismatched": [name for name in used
                            if name in manifest and hashlib.sha256(files[name]).hexdigest() != manifest[name]]}
    return {"ok": not (found["missing"] or found["unlisted"] or found["mismatched"]), **found}


def report(files, manifest):
    files = {name: data for name, data in files.items() if read_here(name)}
    parsed = parse(files)
    rows, run = parsed["wire.jsonl"], Run()
    for number, direction, frame, forwarded in rows:
        if direction == "from_plugin" and not forwarded:
            continue  # held by the transport: the Host never had it
        (run.request if "method" in frame else run.answer)(direction, frame, ("wire.jsonl", number))
    forgotten = run.forgotten()
    operations, kept = [], set()
    for op, entry in run.operations.items():
        if op in forgotten:
            operations.append({"operation": op, "forgotten": True})
            continue
        children = sorted((c for (owner, _), c in run.children.items() if owner == op), key=lambda c: c["ordinal"])
        kept |= {c["operation"] for c in children if c["operation"]}
        operations.append({"operation": op, "outcome": entry["outcome"], "children": children})
    return {**HEAD, "verified": verify(files, manifest), "operations": operations,
            "deliveries": deliveries(parsed, rows, forgotten, kept), "paid": paid(parsed, rows)}


def read_case(files, manifest=None):
    """The report of one run from its files' bytes by name, checked against manifest ({name: SHA-256}) if given."""
    try:
        return report(files, manifest)
    except Unreadable as error:
        return {**HEAD, "unreadable": error.where}


def members(folder):
    """The members the manifest its run wrote lists for folder, there or in a parent folder; None for no manifest."""
    prefix = ""
    for depth, base in enumerate((folder, folder.parent, folder.parent.parent)):
        path, name = base / "manifest.json", "../" * depth + "manifest.json"
        if path.is_file():
            listed = loads(path.read_bytes(), name)
            listed = listed.get("files") if isinstance(listed, dict) else None
            found = {k[len(prefix):]: v for k, v in listed.items()
                     if k.startswith(prefix) and "/" not in k[len(prefix):]} if isinstance(listed, dict) else {}
            if found:
                if not all(isinstance(v, str) for v in found.values()):
                    raise Unreadable(name, None, "a member's SHA-256 is not a string")
                return found
        prefix = base.name + "/" + prefix
    return None


def read_folder(folder):
    """read_case for a run folder on disk: each file in it this reader reads, against the manifest its run wrote."""
    folder = Path(folder).absolute()
    try:
        files = {path.name: path.read_bytes() for path in sorted(folder.iterdir())
                 if path.is_file() and read_here(path.name)}
        manifest = members(folder)
    except Unreadable as error:
        return {**HEAD, "unreadable": error.where}
    except OSError as error:
        return {**HEAD, "unreadable": {"file": None, "line": None, "error": type(error).__name__}}
    return read_case(files, manifest)


def main(argv):
    if not argv:
        sys.exit(__doc__)
    reports = {folder: read_folder(folder) for folder in argv}
    print(json.dumps(reports, indent=2, ensure_ascii=False))
    return 1 if any("unreadable" in found for found in reports.values()) else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
