"""Exercise real Rust-owned rev21 routes. Unexercised surfaces remain visible."""
from datetime import UTC, datetime, timedelta
import base64
from contextlib import contextmanager
import hashlib
from http.client import HTTPConnection
import json
import os
import re
import struct
import time
import zlib
from urllib.parse import urlencode
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "ci/v4"))
from assembled_backend import check, contract, key, stage
from backend_release import additional_operator, operator
from backend_replays import merge_checks, record


def operation_body(**fields):
    return dict(request_id=key(), **fields)


def bindings(host, client, admin, reader, person, other):
    source = {"identity": person}
    subject = "/admin/v1/persons/{identity}"
    collection = "/admin/v1/bindings"
    item = collection + "/{identity}"
    create = operation_body(expected_revision=client(subject, reader, params=source)["revision"],
                            platform="qq", external_account_id="3701", display_name="binding source")
    client(subject + "/bindings", reader, dict(create, request_id=key()), params=source, want=403)
    # Admin v1 has no namespace parameter. A fresh Host has no QQ namespace;
    # attach and presence registration must both refuse that ambiguous state.
    client(subject + "/bindings", admin, dict(create, request_id=key()), params=source,
           want=409, problem="binding_ambiguous")
    client("/admin/v1/presences", admin,
           operation_body(expected_revision=0, platform="qq", external_account_id="39001"),
           want=409, problem="binding_ambiguous")
    bot = host.op("account", "open", "qq", "handoff", "100", "1", "--start", "1")
    receiver = client("/admin/v1/presences/{identity}", reader, params=dict(identity=bot["assignment"]))
    check(receiver["platform"] == "qq" and receiver["external_account_id"] == "100" and receiver["enabled"],
          "missing isolated QQ receiver")
    bound = client(subject + "/bindings", admin, create, params=source)
    check(client(subject + "/bindings", admin, create, params=source) == bound, "binding replay changed")
    original = {"identity": bound["resource_id"]}
    check(original["identity"] in {row["id"] for row in client(collection, reader)["items"]},
          "new binding absent from list")
    account = dict(platform=create["platform"], external_account_id=create["external_account_id"])
    client(collection, reader, query=account, want=403, problem="forbidden")
    check([row["id"] for row in client(collection, admin, query=account)["items"]] == [original["identity"]],
          "external binding filter did not select exactly one account")
    before = client(item, reader, params=original)
    check(before["person_id"] == person and before["status"] == "active", "wrong binding owner")
    rev = before["revision"]
    client(item + "/disable", reader, operation_body(expected_revision=rev), params=original, want=403)
    client(item + "/disable", admin, operation_body(expected_revision=rev), params=original)
    client(item + "/enable", admin, operation_body(expected_revision=rev), params=original, want=409)
    paused = client(item, reader, params=original)
    client(item + "/enable", admin, operation_body(expected_revision=paused["revision"]), params=original)
    move = operation_body(to_person=other)
    moved = client(item + "/transfer", admin, move, params=original)
    successor = {"identity": moved["binding_id"]}
    check(client(item + "/transfer", admin, move, params=original)["binding_id"] == successor["identity"],
          "binding transfer created multiple successors")
    previous, current = (client(item, reader, params=target) for target in (original, successor))
    check(previous["status"] == "ended" and previous["person_id"] == person and current["person_id"] == other,
          "binding transfer rewrote history")
    end = operation_body(expected_revision=current["revision"])
    ended = client(item + "/unbind", admin, end, params=successor)
    check(ended["effective_state"]["status"] == "ended" and
          client(item + "/unbind", admin, end, params=successor) == ended, "unbind replay mismatch")
    client(item + "/enable", admin, operation_body(expected_revision=ended["revision"]), params=successor, want=409)
    return successor


def presences(client, admin, reader, person):
    collection = "/admin/v1/presences"
    item = collection + "/{identity}"
    account = dict(platform="qq", external_account_id="39001")
    register = operation_body(expected_revision=0, **account)
    client(collection, reader, dict(register, request_id=key()), want=403)
    created = client(collection, admin, register)
    check(client(collection, admin, register) == created, "presence registration replay changed")
    client(collection, admin, dict(register, request_id=key()), want=409)
    stage_id = created["resource_id"]
    stage = {"identity": stage_id}
    check(stage_id in {row["id"] for row in client(collection, reader)["items"]}, "receiver missing")
    before = client(item, reader, params=stage)
    pause = operation_body(expected_revision=before["revision"], ingest_eligible=False)
    client(item, reader, dict(pause, request_id=key()), params=stage, want=403)
    paused = client(item, admin, pause, params=stage)
    check(client(item, admin, pause, params=stage) == paused, "pause replay changed")
    after = client(item, reader, params=stage)
    check(after["enabled"] and not after["ingest_eligible"], "pause disabled receiver")
    client(item, admin, operation_body(expected_revision=before["revision"], enabled=False), params=stage, want=409)
    resume = operation_body(expected_revision=after["revision"], ingest_eligible=True)
    ready = client(item, admin, resume, params=stage)
    move = operation_body(expected_revision=ready["revision"], to_person=person)
    moved = client(item + "/transfer", admin, move, params=stage)
    check(client(item + "/transfer", admin, move, params=stage) == moved, "receiver transfer replay changed")
    owner = {"identity": moved["resource_id"]}
    binding = client("/admin/v1/bindings/{identity}", reader, params=owner)
    check(binding["person_id"] == person, "transfer assigned wrong person")
    replace = operation_body(expected_revision=binding["revision"], expected_assignment_id=binding["id"], **account)
    restored = client(collection, admin, replace)
    check(restored["resource_id"] not in (binding["id"], stage_id) and
          client("/admin/v1/bindings/{identity}", reader, params=owner)["status"] == "ended",
          "receiver replacement retained old assignment")
    final = {"identity": restored["resource_id"]}
    end = operation_body(expected_revision=restored["revision"])
    stopped = client(item + "/unregister", admin, end, params=final)
    client(item, admin, operation_body(expected_revision=stopped["revision"], enabled=True), params=final, want=409)
    return final


def character(client, reader, writer):
    for interface in ("admin", "client"):
        path = "/" + interface + "/v1/character"
        current = client("/admin/v1/character", reader)
        change = operation_body(expected_revision=current["revision"], display_name="isolated " + interface)
        client(path, reader, dict(change, request_id=key()), method="PATCH", want=403)
        changed = client(path, writer, change, method="PATCH")
        check(changed["id"] == current["id"] and client(path, writer, change, method="PATCH") == changed,
              "character identity or replay changed")
        client(path, writer, dict(change, request_id=key()), method="PATCH", want=409)
        client(path, reader)
        soul = path + "/soul"
        text = interface + " fixture {{name}}"
        save = operation_body(expected_revision=client(soul, reader)["revision"], content=text)
        client(soul, reader, dict(save, request_id=key()), method="PUT", want=403)
        saved = client(soul, writer, save, method="PUT")
        active = "sha256:" + hashlib.sha256(text.encode()).hexdigest()
        check(saved["active_revision"] == active, "incorrect active SOUL")
        reload_path = soul + "/reload"
        client(reload_path, reader, operation_body(), want=403)
        body = operation_body()
        loaded = client(reload_path, writer, body)
        check(loaded["active_revision"] == active and client(reload_path, writer, body) == loaded,
              "SOUL reload changed committed bytes or replay")
    return active


def disposable_identity(host, client, admin, reader, person, can_delete):
    spare = host.pair(person)
    revoke = "/admin/v1/devices/{identity}/revoke"
    device = {"identity": spare["device_id"]}
    client(revoke, reader, operation_body(), params=device, want=403)
    check(client("/client/v1/me", spare["token"])["person_id"] == person, "denied revocation took effect")
    body = operation_body()
    for replay in (False, True):
        check(client(revoke, admin, body, params=device) ==
              dict(device_id=device["identity"], revoked=True, replay=replay), "revoke receipt mismatch")
    client("/client/v1/me", spare["token"], want=401, problem="unauthenticated")

    if can_delete:
        delete = "/admin/v1/devices/{identity}/delete"
        client(delete, reader, operation_body(), params=device, want=403, problem="forbidden")
        removal = operation_body()
        for replay in (False, True):
            check(client(delete, admin, removal, params=device) ==
                  dict(device_id=device["identity"], deleted=True, replay=replay), "device deletion replay mismatch")
        client(delete, admin, operation_body(), params=device, want=404, problem="not_found")

    people = "/admin/v1/persons"
    subject = people + "/{identity}"
    source, target = (dict(identity=client(people, admin, operation_body(expected_revision=0,
                           display_name=label))["resource_id"]) for label in ("disposable A", "disposable B"))
    client(subject + "/merge", reader, operation_body(to_person=target["identity"]), params=source, want=403)
    client(subject + "/merge", admin, operation_body(to_person=target["identity"]), params=source)
    check(client(subject, reader, params=source)["id"] == target["identity"], "merge failed to resolve alias")
    client(subject + "/forget", reader, operation_body(), params=target, want=403)
    result = client(subject + "/forget", admin, operation_body(), params=target)
    check(result["deleted"] and "managed_storage" in result, "missing erasure closure")
    revision = client(subject, reader, params=target)["revision"]
    client(subject + "/enable", admin, operation_body(expected_revision=revision), params=target, want=409)
    return spare["token"]


def read_only_routes(client, reader):
    client("/admin/v1/traces/{kind}/{identity}", reader, params=dict(kind="work", identity=key()), want=403)
    models = "/admin/v1/models"
    client(models, want=401, problem="unauthenticated")
    for method in ("apply", "discover", "secrets", "test"):
        client(models + "/" + method, body={}, want=401, problem="unauthenticated")
    query = dict(range="all", timezone="UTC", end=(datetime.now(UTC) + timedelta(hours=1)).isoformat())
    stats = client(models + "/stats", reader, query=query)
    check(stats["groups"] == [] and "summary" in stats, "unexpected usage before first message")
    client(models + "/stats", reader, query=dict(query, timezone="invalid/fixture"), want=422)
    works = "/admin/v1/works"
    unknown = dict(identity=key())
    check(client(works, reader)["items"] == [], "unexpected initial works")
    client(works + "/{identity}", reader, params=unknown, want=404)
    client(works + "/{identity}/{action}", reader, operation_body(expected_revision=1),
           params=dict(unknown, action="cancel"), want=403)
    plugin = "/admin/v1/plugins/{identity}"
    target = dict(identity="web-fetch")
    client(plugin + "/actions/{action}", reader, operation_body(expected_revision=0),
           params=dict(target, action="doctor"), want=403)
    for suffix in ("/configuration", "/observe"):
        client(plugin + suffix, reader, params=target, want=403)
    client(plugin + "/configuration", reader, operation_body(expected_revision=0), params=target, want=403)
    client("/admin/v1/plugin-outbox/{identity}/retry", reader, operation_body(), params=unknown, want=403)


def missing_resources(client, token, entry):
    work = "/client/v1/works/{identity}"
    unknown = dict(identity=key())
    client(work, token, params=unknown, want=404, problem="not_found")
    for suffix, fields in (("inputs", dict(text="fixture")), ("cancel", dict(expected_revision=1)),
                           ("move", dict(conversation_id=entry))):
        client(work + "/" + suffix, token, operation_body(**fields), params=unknown, want=404, problem="not_found")
    client("/client/v1/memory/facts/{fact_id}/corrections", token,
           operation_body(action="retract", expected_revision="absent"), params=dict(fact_id=1),
           want=404, problem="not_found")
    client("/client/v1/automations/{automation_id}/actions/{action}", token,
           operation_body(expected_revision="absent"), params=dict(automation_id=1, action="pause"),
           want=404, problem="not_found")
    client("/client/v1/artifacts/{identity}", token, params=unknown, query=dict(version="0" * 64),
           want=404, problem="not_found")


def attachment(client, token, visitor, conversation):
    payload = b"isolated client attachment\x00\xff"
    spec = operation_body(filename="fixture.bin", size=len(payload), sha256=hashlib.sha256(payload).hexdigest())
    path = "/client/v1/uploads"
    client(path, body=payload, query=spec, want=401, problem="unauthenticated")
    first = client(path, token, payload, query=spec)
    check(not first["replay"] and first["sha256"] == spec["sha256"], "upload digest mismatch")
    check(client(path, token, b"", query=spec) == dict(first, replay=True), "upload replay changed")
    client(path, token, b"", query=dict(spec, filename="changed.bin"), want=409, problem="request_conflict")
    message = operation_body(text="isolated message", attachments=[first["media_id"]])
    send = "/client/v1/messages"
    client(send, visitor, message, want=404, problem="not_found")
    sent = client(send, token, message)
    check(not sent["replay"] and sent["conversation_id"] == conversation, "message routed outside its entry")
    check(client(send, token, message) == dict(sent, replay=True), "message replay duplicated an event")
    client(send, token, dict(message, text="changed"), want=409, problem="request_conflict")
    events = "/client/v1/conversations/{identity}/events"
    history = client(events, token, params=dict(identity=conversation))["items"]
    matching = [event for event in history if event["event_id"] == sent["event_id"]]
    check(len(matching) == 1 and matching[0]["attachments"][0]["filename"] == spec["filename"],
          "committed attachment missing from conversation")
    link = events + "/{event_id}/attachments/{attachment_index}"
    item = dict(identity=conversation, event_id=sent["event_id"], attachment_index=0)

    def verify():
        client(link, visitor, params=item, want=404)
        data, etag = client(link, token, params=item, binary=True)
        check(data == payload and etag == '"' + spec["sha256"] + '"', "attachment bytes or ETag changed")

    verify()
    return verify


def platform_configuration(client, reader, settings):
    path = "/admin/v1/platforms"
    view = client(path, reader)
    check(view["revision"] == 0 and view["platforms"]["qq"]["savable"] is False, "unexpected platform baseline")
    data = operation_body(expected_revision=0, platform="qq_official", enabled=False, settings=dict(sandbox=True))
    client(path + "/apply", reader, data, want=403, problem="forbidden")
    client(path + "/apply", settings, dict(data, request_id=key(), platform="qq"), want=422)
    receipt = client(path + "/apply", settings, data)
    check(receipt["success"] and receipt["effective_state"]["status"] == "saved_pending_restart" and
          client(path + "/apply", settings, data) == receipt, "platform save or replay mismatch")
    client(path + "/apply", settings, dict(data, request_id=key()), want=409, problem="version_conflict")
    updated = client(path, reader)
    check(updated["revision"] == receipt["revision"] and
          updated["platforms"]["qq_official"]["settings"]["sandbox"] is True, "platform update lost")


def oauth_unavailable(host, client, reader, settings):
    path = "/admin/v1/models/oauth"
    client(path, reader, want=503, problem="unavailable")
    for action in ("login", "complete", "logout"):
        route = path + "/{label}/" + action
        body = dict(callback_url="http://127.0.0.1/isolated") if action == "complete" else None
        args = dict(method="POST", params={"label": "isolated"})
        client(route, reader, body, want=403, problem="forbidden", **args)
        for _ in range(2):
            client(route, settings, body, want=503, problem="unavailable", **args)
        record(host, route, alternative="disabled OAuth: repeated authorized request remained unavailable")


def personal_profile(client, token, visitor, current):
    query = dict(conversation_id=current["conversation_id"])
    client("/client/v1/activity", visitor, query=query, want=404, problem="not_found")
    activity = client("/client/v1/activity", token, query=query)
    check(activity["conversation_id"] == current["conversation_id"] and activity["sources"] == [],
          "unexpected live activity on an idle entry")
    capabilities = client("/client/v1/character/capabilities", token)
    status = client("/client/v1/character/status", token)
    check(capabilities["plugins"] == [] and not capabilities["environment"]["desktop"] and
          status["mine"]["live_conversations"] == [], "idle Host advertised an uninstalled capability")
    path = "/client/v1/me/proactive-route"
    before = client(path, token)
    request = operation_body(expected_revision=before["revision"], binding_id=current["binding_id"])
    client(path, visitor, request, method="PUT", want=404, problem="not_found")
    updated = client(path, token, request, method="PUT")
    check(not updated["replay"] and client(path, token, request, method="PUT") == dict(updated, replay=True),
          "proactive route receipt mismatch")
    client(path, token, dict(request, request_id=key()), method="PUT", want=409, problem="version_conflict")
    check(client(path, token)["binding_id"] == current["binding_id"], "wrong proactive destination")


def avatar(client, token, visitor):
    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))

    signature = b"\x89PNG\r\n\x1a\n"
    header = struct.pack(">IIBBBBB", 1024, 1024, 8, 2, 0, 0, 0)
    scanlines = (b"\x00" + b"\x23\x46\x70" * 1024) * 1024
    png = signature + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(scanlines)) + chunk(b"IEND", b"")
    digest = hashlib.sha256(png).hexdigest()
    character = "/client/v1/character"
    path = character + "/avatar"
    revision = client(character, token)["avatar_revision"]
    query = operation_body(expected_revision=revision, size=len(png), sha256=digest)
    client(path, visitor, png, method="PUT", query=query, want=403, problem="forbidden")
    saved = client(path, token, png, method="PUT", query=query)
    check(saved["avatar"]["sha256"] == digest and saved["avatar_revision"] == revision + 1,
          "wrong avatar revision or hash")
    download = path + "/{sha256}/{size}.png"
    params = dict(sha256=digest, size=64)
    content, _ = client(download, token, params=params, binary=True)
    check(content.startswith(signature) and struct.unpack(">II", content[16:24]) == (64, 64),
          "wrong avatar rendition")
    public = dict(params, size=128)
    check(client(download, params=public, binary=True)[0].startswith(signature), "current public rendition missing")
    delete = operation_body(expected_revision=saved["avatar_revision"])
    client(path, visitor, delete, method="DELETE", want=403, problem="forbidden")
    reset = client(path, token, delete, method="DELETE")
    check(reset["avatar"] == reset["default_avatar"] and reset["avatar_revision"] == revision + 2,
          "avatar reset did not restore default")
    client(download, params=public, want=401, problem="unauthenticated")


def offline_agents(client, token, visitor, connector):
    base = "/agents/v1/"
    client(base + "devices", connector["token"], want=401, problem="unauthenticated")
    directory = client(base + "devices", token)
    check(directory["connector_protocol"] == 5 and directory["instances"] == [] and
          [row["id"] for row in directory["devices"]] == [connector["device_id"]],
          "wrong connector directory")
    status = base + "devices/{device_id}"
    device = dict(device_id=connector["device_id"])
    client(status, visitor, params=device, want=404, problem="not_found")
    unavailable = client(status, token, params=device)
    check(unavailable["error"] == "device_offline" and not unavailable["executed"],
          "offline device falsely reported execution")
    client(base + "instances/{instance_id}/sessions", token, params=dict(instance_id=key()), want=404)
    for name in ("operations", "terminals"):
        check(client(base + name, token)["items"] == [], "unexpected agent history")
    client(base + "operations/{operation_id}", token, params=dict(operation_id=key()), want=404)
    run = dict(run_id=key())
    path = base + "terminals/{run_id}"
    client(path, token, params=run, want=404)
    op = operation_body(action="cancel")
    client(path + "/control", token, op, params=run, want=404)
    client(path + "/controls/{request_id}", token, params=dict(run, request_id=op["request_id"]), want=404)


def sharing(client, token, visitor, other, session):
    path = "/client/v1/agent-shares"
    initial = client(path, token)
    check(not initial["published"] and not initial["received"] and not initial["instances"],
          "unpaired agent instances or grants present")
    check(client(path + "/requests", token)["requests"] == [], "unsolicited agent share permission")
    client(path, token, operation_body(instance_id=key(), grantee_person_id=other, label="absent instance"),
           want=404, problem="not_found")
    for action in ("revoke", "stop"):
        client(path + "/{identity}/" + action, token, operation_body(), params=dict(identity=key()),
               want=404, problem="not_found")
    client(path + "/requests/{permission_id}/answer", token, operation_body(option_id="deny"),
           params=dict(permission_id="1"), want=404, problem="not_found")
    check(client("/client/v1/delegations", token)["delegations"] == [], "unexpected delegated work")
    work = "/client/v1/works/{identity}"
    target = dict(identity=key())
    client(work + "/steps", token, params=target, want=404, problem="not_found")
    client(work + "/native-requests/{permission_id}/answer", token, operation_body(option_id="deny"),
           params=dict(target, permission_id="1"), want=404, problem="not_found")
    cancel = "/client/v1/acp/sessions/{session_id}/requests/{request_id}/cancel"
    prompt = operation_body(text="isolated ACP prompt")
    sent = client("/client/v1/messages", token, prompt, conversation=session)
    params = dict(session_id=session, request_id=prompt["request_id"])
    client(cancel, visitor, method="POST", params=params, want=404, problem="not_found")
    receipt = client(cancel, token, method="POST", params=params)
    check(receipt["event_id"] == sent["event_id"] and receipt["conversation_id"] == session and
          isinstance(receipt["cancelled"], bool) and receipt["cancelled_work_ids"] == [] and
          client(cancel, token, method="POST", params=params) == receipt, "ACP cancellation receipt mismatch")
    check(client(path, token) == initial, "failed share mutations changed publication state")


@contextmanager
def upgrade(host, route, expected, *, token=None, ticket=None, proxy=None, self_id=None):
    """Connect only to this case's loopback Host. Keep credentials and wire data out of evidence."""
    connection = proxy[0]() if proxy else HTTPConnection("127.0.0.1", host.port, timeout=10)
    nonce = base64.b64encode(os.urandom(16)).decode()
    headers = {"Connection": "Upgrade", "Upgrade": "websocket", "Sec-WebSocket-Version": "13",
               "Sec-WebSocket-Key": nonce}
    if token:
        headers["Authorization"] = "Bearer " + token
    if self_id is not None:
        headers["X-Self-ID"] = self_id
        headers["X-Client-Role"] = "Universal"
    if ticket:
        headers["Sec-WebSocket-Protocol"] = "binary"
    start = time.monotonic_ns()
    try:
        path = (proxy[1] if proxy else "") + route + ("?" + urlencode(dict(ticket=ticket)) if ticket else "")
        connection.request("GET", path, headers=headers)
        response = connection.getresponse()
        check(response.status == expected, f"{route}: expected upgrade HTTP {expected}, saw {response.status}")
        host.events.append(dict(method="WEBSOCKET", path=route, status=expected, proxy=bool(proxy),
                                actor="device" if token else "ticket" if ticket else "anonymous",
                                elapsed_us=(time.monotonic_ns() - start) // 1000))
        if expected == 101:
            material = (nonce + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()
            accept = base64.b64encode(hashlib.sha1(material).digest()).decode()
            check(response.getheader("Sec-WebSocket-Accept") == accept, "WebSocket handshake mismatch")

        def send(message):
            op, payload = (130, message) if isinstance(message, bytes) else (129, json.dumps(message).encode())
            n = len(payload)
            check(n <= 1 << 20, "oversize protocol fixture")
            header = (bytes((op, 128 | n)) if n < 126 else struct.pack(">BBH", op, 254, n)
                      if n < 65536 else struct.pack(">BBQ", op, 255, n))
            mask = os.urandom(4)
            connection.send(header + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))

        def receive(*, allow_eof=False):
            def read(size):
                payload = response.fp.read(size)
                check(len(payload) == size, route + ": incomplete WebSocket frame")
                return payload
            head = response.fp.read(2)
            if allow_eof and not head:
                return None, b""
            check(len(head) == 2, route + ": incomplete WebSocket header")
            op, n = head
            check(op in (129, 130, 136) and n < 128 and (op != 136 or n < 126),
                  route + ": unexpected protocol fixture frame")
            if n >= 126:
                n = int.from_bytes(read(2 if n == 126 else 8), "big")
            check(n <= 1 << 20, route + ": oversize protocol fixture response")
            return op, read(n)

        try:
            yield send, receive
        finally:
            response.close()
    finally:
        connection.close()


def live_share(host, client, token, visitor, other, connector):
    route = "/agents/v1/connect"
    with upgrade(host, route, 401, token=token):
        pass
    with upgrade(host, route, 101, token=connector["token"]) as (send, receive):
        send(dict(type="hello", protocol_version=5, device_id=connector["device_id"],
                  instances=[dict(id="fixture", driver="codex", label="isolated", status="ready")]))
        send(dict(type="ping"))
        op, payload = receive()
        check(op == 129 and json.loads(payload)["type"] == "pong", "connector hello was not accepted")
        directory = client("/agents/v1/devices", token)
        instance, = directory["instances"]
        check(instance["device_id"] == connector["device_id"] and directory["devices"][0]["online"],
              "catalog not attached to the paired device")
        path = "/client/v1/agent-shares"
        body = operation_body(instance_id=instance["id"], grantee_person_id=other, label="isolated")
        grant = client(path, token, body)
        check(client(path, token, body) == grant and grant["state"] == "active", "share replay failed")
        target = dict(identity=grant["id"])
        received, = client(path, visitor)["received"]
        check(received["id"] == grant["id"] and "instance_id" not in received, "share isolation failed")
        stop = path + "/{identity}/stop"
        operation = operation_body()
        stopped = client(stop, token, operation, params=target)
        check(stopped["stopped"] == [] and client(stop, token, operation, params=target) == stopped,
              "stopping an unused share created work")
        revoke = path + "/{identity}/revoke"
        client(revoke, visitor, operation_body(), params=target, want=404)
        removal = operation_body(stop=True)
        ended = client(revoke, token, removal, params=target)
        check(client(revoke, token, removal, params=target) == ended and ended["state"] == "revoked" and
              client(path, visitor)["received"][0]["state"] == "revoked", "revocation did not converge")


def isolated_computer(host, client, token, visitor):
    path = "/client/v1/computer"
    client(path, visitor, want=403, problem="forbidden")
    status = client(path, token)
    check(status["environment"] == "unavailable" and status["display"] == "unavailable",
          "missing environment unexpectedly ready")
    for suffix in ("/files", "/files/content"):
        client(path + suffix, visitor, query=dict(path="isolated.txt"), want=403, problem="forbidden")
        client(path + suffix, token, query=dict(path="isolated.txt"), want=503, problem="unavailable")
    for suffix in ("/display-tickets", "/snowluma/display-tickets"):
        client(path + suffix, visitor, method="POST", want=403, problem="forbidden")
    client(path + "/snowluma/display-tickets", token, method="POST", want=404, problem="not_found")
    result = client(path + "/display-tickets", token, method="POST")
    check(result["ws_path"] == path + "/display" and result["ticket"], "missing one-time display ticket")
    for status in (503, 403):
        with upgrade(host, result["ws_path"], status, ticket=result["ticket"]):
            pass
    for action, fields in (("control", dict(action="take")), ("wake", {}), ("sleep", {}),
                           ("snapshots", dict(note="isolated")), ("restore", dict(snapshot_id=key()))):
        client(path + "/" + action, visitor, operation_body(**fields), want=403, problem="forbidden")


def route_matrix(host, surfaces):
    # OPTIONS is diagnostic only. A missing method must never count as a business rejection.
    routes = {}
    for row in surfaces:
        if "operation_id" not in row:
            continue
        path = row["path"]
        if path not in routes:
            routes[path] = host.route_support(re.sub(r"\{[^}]+\}", "1", path))
        row["router"] = routes[path]


def isolated_profile(host, name, run):
    from assembled_backend import Candidate

    folder = host.work / name
    folder.mkdir()
    candidate = Candidate(folder)
    check(candidate.identity == host.identity, name + ": different candidate")
    try:
        return run(candidate)
    except Exception as error:
        raise ValueError(name + " profile failed: " + str(error)) from error
    finally:
        host.events.extend(candidate.events)
        merge_checks(host, candidate)


def rejected_revision(host, path, token, body, *, params=None):
    """A stale attempt and its exact retry must both leave the original effect intact."""
    for _ in range(2):
        host.http(path, token, body, params=params, want=409, problem="version_conflict")
    record(host, path, error=409, problem="version_conflict")


def model_profile(host):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    route = "/admin/v1/models"
    probe = {"profile_id": "primary"}
    denied = operator(host)
    writer = additional_operator(host, "YUKI_TEST_PROFILE", [
        "control.config.file.content.read", "control.config.file.mutate", "control.operation.read"])
    first, second = key(), key()
    expected = {"model": "before", "key": first}
    calls = []

    class Models(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def reply(self, payload):
            if self.headers.get("Authorization") != "Bearer " + expected["key"]:
                self.send_error(401)
                return
            calls.append(self.path)
            status = expected.get("status", 200)
            if status == 429:
                payload = {"error": {"message": "private-provider-detail"}}
            content = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if (self.path != "/v1/chat/completions" or body.get("model") != expected["model"]
                    or body["messages"] != [{"role": "user", "content": "Reply OK."}]
                    or body.get("tools") or not 0 < body["max_tokens"] <= 16):
                self.send_error(422)
                return
            self.reply(dict(id="fixture", choices=[dict(index=0, message=dict(role="assistant", content="OK"),
                                                         finish_reason="stop")],
                            usage=dict(prompt_tokens=2, completion_tokens=1, total_tokens=3)))

        def do_GET(self):
            if self.path != "/v1/models":
                self.send_error(404)
                return
            self.reply(dict(data=[dict(id="first", display_name="First", capabilities=["invented"])],
                            has_more=True, next="ignored"))

    def test():
        result = host.http(route + "/test", writer, probe)
        check(result["ok"] and result["latency_seconds"] >= 0 and not result["error_category"],
              "local model probe failed: " + str(result.get("error_category")))

    with ThreadingHTTPServer(("127.0.0.1", 0), Models) as server:
        url = f"http://127.0.0.1:{server.server_port}/v1"
        host.config.write_text('model_profiles_file="model_profiles.toml"\n' + host.base + f"""
[main]
endpoint="{url}/chat/completions"
model="fixture"
name="Yuki"
max_output=128
root_slots=8
max_input_units=4000000
merge_ms=2
""")
        (host.data / "model_profiles.toml").write_text(f"""schema_version=3
[profiles.primary]
provider="fixture"
protocol="chat_completions"
base_url="{url}"
api_key_env="PROFILE_FIXTURE_KEY"
model="before"
timeout_seconds=10.0
max_retries=2
default_temperature=0.4
default_max_output_tokens=128
thinking_mode="disabled"
capabilities=["tools"]
[routes]
chat_agent="primary"
memory_extraction="primary"
memory_self_reflection="primary"
memory_dream="primary"
plugin_agent_session="primary"
utility_structured="primary"
""")
        secret = host.data / "model_profiles.secrets.json"
        secret.touch(mode=0o600)
        secret.write_text(json.dumps(dict(version=1, keys={"PROFILE_FIXTURE_KEY": first})))
        worker = Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        worker.start()
        try:
            with host.running():
                host.http(route, denied, want=403)
                view = host.http(route, writer)
                for action, endpoint in (("test", "/v1/chat/completions"), ("discover", "/v1/models")):
                    path = route + "/" + action
                    before = list(calls)
                    host.http(path, denied, probe, want=403, problem="forbidden")
                    host.http(path, writer, {"profile_id": "absent"}, want=404, problem="not_found")
                    host.http(path, writer, dict(probe, request_id=key()), want=422, problem="validation_error")
                    check(calls == before, action + " dispatched an unauthorized or invalid probe")
                    record(host, path, error=404, problem="not_found")
                    record(host, path, error=422, problem="validation_error")
                    # Explicit probes have no request ID. A second user request must be a
                    # fresh call, but a throttled response must never cause a hidden retry.
                    expected["status"] = 429
                    refused = host.http(path, writer, probe)
                    check(refused["error_category"] == "rate_limit" and
                          (refused["ok"] is False if action == "test" else refused["models"] == []) and
                          "private-provider-detail" not in json.dumps(refused) and calls == before + [endpoint],
                          action + " rate-limit handling or redaction failed")
                    expected["status"] = 200
                    if action == "test":
                        test()
                    else:
                        catalog = host.http(path, writer, probe)
                        check(catalog["models"] == [dict(id="first", display_name="First")]
                              and not catalog["error_category"], "model discovery leaked untrusted metadata")
                    check(calls == before + [endpoint, endpoint] and host.http(route, writer)["revision"] == view["revision"],
                          action + " issued extra calls or changed the saved model")
                    record(host, path, alternative="request_id rejected, one call per explicit probe, no 429 retry")
                view["document"]["profiles"]["primary"]["model"] = "after"
                change = operation_body(expected_revision=view["revision"], document=view["document"])
                host.http(route + "/apply", denied, dict(change, request_id=key()), want=403)
                saved = host.http(route + "/apply", writer, change)
                check(saved["effective_state"]["status"] == "applied" and
                      host.http(route + "/apply", writer, change) == saved, "model update replay changed")
                record(host, route + "/apply", retry="request_id")
                rejected_revision(host, route + "/apply", writer, dict(change, request_id=key()))
                current = host.http(route, writer)
                check(current["revision"] != view["revision"], "model revision unchanged")
                rotate = operation_body(expected_revision=current["revision"], name="PROFILE_FIXTURE_KEY", value=second)
                host.http(route + "/secrets", denied, dict(rotate, request_id=key()), want=403)
                changed = host.http(route + "/secrets", writer, rotate)
                check(host.http(route + "/secrets", writer, rotate) == changed, "secret rotation replay changed")
                record(host, route + "/secrets", retry="request_id")
                stale = operation_body(expected_revision=view["revision"], name="PROFILE_FIXTURE_KEY", value=first)
                rejected_revision(host, route + "/secrets", writer, stale)
                host.http(route + "/secrets", writer, dict(rotate, value=first), want=409, problem="request_conflict")
                record(host, route + "/secrets", error=409, problem="request_conflict")
            expected.update(model="after", key=second)
            with host.running():
                check(host.http(route + "/apply", writer, change) == saved and
                      host.http(route + "/secrets", writer, rotate) == changed, "cold model receipts changed")
                test()
                exposed = json.dumps([view, saved, current, changed, host.http(route, writer)])
                check(first not in exposed and second not in exposed, "model secret exposed")
        finally:
            server.shutdown()
            worker.join()
    check(calls == ["/v1/chat/completions"] * 2 + ["/v1/models"] * 2 + ["/v1/chat/completions"],
          "unexpected model traffic")
    return dict(transport="loopback fixture", requests=calls, secret_rotation="verified after restart",
                probes="HTTP 429 then explicit retry, no automatic dispatch")


def sdk_plugin_profile(host):
    from backend_profiles import wait
    from contextlib import closing
    import sqlite3

    base = host.binary.parent / "host"
    sdk = base / "sdk/python"
    peer = base / "tests/peers/aux-model/peer.py"
    config = base / "tests/peers/control/configuration.py"
    required = [sdk / "yuki_plugin_sdk/connection.py", peer, config, base / "tests/harness/json_file.py"]
    if not all(path.is_file() for path in required):
        return dict(pending=["SDK plugin profiles need candidate files: " +
                             ", ".join(str(path.relative_to(base)) for path in required if not path.is_file())])
    folder, jobs = host.work / "config-peer", host.work / "outbox-peer"
    folder.mkdir()
    jobs.mkdir()
    admin = operator(host)
    editor = additional_operator(host, "YUKI_TEST_CONFIG", [
        "control.plugin.config.content.read", "control.plugin.config.mutate",
        "control.plugin.read", "control.plugin.mutate", "control.operation.read", "control.health.read"])
    person = key()
    host.env["OUTBOX_QQ"] = key()
    with host.running():
        host.op("person", "create", person)
        human = host.op("account", "open", "qq", "compact", "200", "1", "--person", person, "--start", "1")
        bot = host.op("account", "open", "qq", "compact", "100", "1", "--start", "1")
        entry = host.op("entry", "private", human["assignment"], bot["assignment"])["entry"]
    host.config.write_text(host.base + f"""
[qq]
namespace="compact"
designated_ingress="100"
[[qq.bots]]
self_id="100"
stage={json.dumps(bot['assignment'])}
token_env="OUTBOX_QQ"
[[plugins]]
id="outbox.news"
namespace="outbox.news"
program={json.dumps(sys.executable)}
args={json.dumps([str(peer), str(jobs), str(sdk)])}
grants=["notification.publish","forget.owner"]
[plugins.notifications]
agent=false
[plugins.notifications.targets]
{json.dumps(entry)}={json.dumps(bot['assignment'])}
[[plugins]]
id="offline.fixture"
namespace="offline.fixture"
program={json.dumps(sys.executable)}
args={json.dumps([str(config), str(folder), str(sdk)])}
enabled=false
grants=["plugin.config.read","plugin.secrets.read","plugin.observe"]
[plugins.configuration]
secret_fields=["api_key"]
[plugins.configuration.schema]
type="object"
additionalProperties=false
required=["endpoint"]
[plugins.configuration.schema.properties.endpoint]
type="string"
minLength=1
[plugins.configuration.schema.properties.label]
type="string"
default="unset"
[plugins.configuration.schema.properties.api_key]
type="string"
writeOnly=true
""")
    plugin = "/admin/v1/plugins/{identity}"
    target = dict(identity="offline.fixture")
    path = plugin + "/configuration"
    retry = "/admin/v1/plugin-outbox/{identity}/retry"
    marker = key()
    with host.running():
        doc = host.http(path, editor, params=target)
        check(not doc["valid"] and doc["values"] == {"label": "unset"}, "wrong offline configuration")
        host.http(plugin + "/observe", editor, params=target, want=422)
        body = operation_body(expected_revision=doc["revision"],
                              values=dict(endpoint="first", api_key=dict(action="replace", value=marker)))
        host.http(path, admin, dict(body, request_id=key()), params=target, want=403)
        changed = host.http(path, editor, body, params=target)
        check(changed["secrets"] == {"api_key": {"configured": True}} and marker not in json.dumps(changed),
              "configuration did not redact secret")
        check(host.http(path, editor, body, params=target) == changed and not (folder / "starts.jsonl").exists(),
              "offline update replay started plugin")
        record(host, path, retry="request_id")
        rejected_revision(host, path, editor, dict(body, request_id=key()), params=target)
        state = host.http(plugin, editor, params=target)
        action = plugin + "/actions/{action}"
        start = dict(target, action="enable")
        rejected_revision(host, action, editor, operation_body(expected_revision=state["revision"] + 1), params=start)
        check(not (folder / "starts.jsonl").exists(), "stale enable launched a worker")
        enable = operation_body(expected_revision=state["revision"])
        enabled = host.http(action, editor, enable, params=start)
        check(host.http(action, editor, enable, params=start) == enabled, "plugin enable replay changed")
        record(host, action, retry="request_id")
        wait((folder / "ready.json").exists, "configuration peer did not start")
        observed = host.http(plugin + "/observe", editor, params=target)
        check(observed["endpoint"] == "first" and marker not in json.dumps(observed) and
              json.loads((folder / "ready.json").read_text())["secret_sha256"] == hashlib.sha256(marker.encode()).hexdigest(),
              "running plugin got wrong configuration")
        check(len((folder / "starts.jsonl").read_text().splitlines()) == 1,
              "configuration or enable replay started another worker")
        wait((jobs / "ready.json").exists, "notification peer did not start")
        params = dict(event_key="safe-offline", event_type="fixture", external_source="control-case",
                      target=dict(target_type="private", target_id=person, conversation_id=entry),
                      occurred_at="2026-11-05T00:00:00Z", summary="outbox", text="original safe-offline")
        job = jobs / "job-1.tmp"
        job.write_text(json.dumps(dict(method="notification.publish", params=params)))
        job.replace(jobs / "job-1.json")
        reply = jobs / "reply-job-1.json"
        wait(reply.exists, "missing SDK publication response")
        result = json.loads(reply.read_bytes())
        check("result" in result, "SDK notification publication failed")
        publication = result["result"]["notification_id"]
        with closing(sqlite3.connect((host.data / "core.sqlite").as_uri() + "?mode=ro", uri=True)) as db:
            def delivery():
                return db.execute("""SELECT c.id,c.revision,d.state,c.attempts FROM notification_outbox_control c
                                   JOIN notification_deliveries d USING(publication,ordinal) WHERE publication=?""",
                                  (publication,)).fetchone()

            wait(lambda: delivery() and delivery()[2] == "failed", "offline delivery did not fail safely")
            identity, revision, _, attempts = delivery()
            item = dict(identity=str(identity))
            rejected_revision(host, retry, admin, operation_body(expected_revision=revision - 1), params=item)
            check(delivery() == (identity, revision, "failed", attempts), "stale retry rescheduled a delivery")
            enqueue = operation_body(expected_revision=revision)
            accepted = host.http(retry, admin, enqueue, params=item)
            wait(lambda: delivery()[2:] == ("failed", attempts + 1), "manual retry count did not advance once")
            check(host.http(retry, admin, enqueue, params=item) == accepted, "outbox retry changed on replay")
            record(host, retry, retry="request_id")
    with host.running():
        check(host.http(retry, admin, enqueue, params=item) == accepted, "cold retry receipt changed")
        with closing(sqlite3.connect((host.data / "core.sqlite").as_uri() + "?mode=ro", uri=True)) as db:
            check(delivery()[2:] == ("failed", attempts + 1), "cold retry duplicated notification")
    return dict(configuration="offline update, enable, SDK observe", outbox="offline retry and cold replay")


def exercise(root, host, surfaces):
    from assembled_backend import history_contention, tls_proxy
    from backend_device_checks import exercise as device_checks
    from backend_personal_checks import exercise as personal_checks
    from backend_legacy import exercise as legacy
    from backend_replays import exercise as replay_checks, observe
    from backend_route_checks import (aggregate_health, verify_credentials, proxy_streams, same_tree_receipts,
                                      hybrid_probe, reflection_probe)
    from copy import deepcopy
    checked = set()
    probes = {}

    def client(route, token=None, body=None, **options):
        method = options.get("method") or ("GET" if body is None else "POST")
        replay = {k: v for k, v in options.items() if k in ("params", "query", "method", "conversation")}
        if (method, route) not in probes and (token or options.get("want") == 401):
            probes[method, route] = deepcopy((body, replay))
        if token and (method, route) not in checked:
            host.http(route, body=body, want=401, problem="unauthenticated", **replay)
            checked.add((method, route))
        return observe(host, route, token, body, options)

    client.upgrade = upgrade
    admin = operator(host, identity=True)
    shared_admin = additional_operator(host, "YUKI_TEST_WORK", [
        "control.work.read", "control.work.mutate", "control.execution.metadata.read",
        "control.execution.content.read", "control.operation.read",
    ])
    reader = additional_operator(host, "YUKI_TEST_READER", [
        "identity.person.read", "identity.binding.read", "identity.presence.read", "control.plugin.read",
        "control.work.read", "control.character.read", "control.preference.read", "control.config.file.content.read",
    ])
    writer = additional_operator(host, "YUKI_TEST_WRITER", ["control.character.read", "control.character.mutate"])
    settings = additional_operator(host, "YUKI_TEST_SETTINGS", ["control.config.file.mutate"])
    other = key()
    grant_path = "/client/v1/computer-access"
    session_path = "/client/v1/acp/sessions"
    updates = "/client/v1/updates/"
    host.env["ONEBOT_ACCESS_TOKEN"] = key()
    with host.running(interrupt=True):
        route_matrix(host, surfaces)
        available = {row["path"] for row in surfaces if "router" in row and
                     row["router"]["status"] != 404 and row["method"] in row["router"]["allow"]}
        lifecycle = "/onebot/v11/snowluma/lifecycle-state"
        client(lifecycle, want=401)
        host.http(lifecycle, host.env["ONEBOT_ACCESS_TOKEN"], want=503)
        for route in ("/onebot/v11/snowluma/ws", "/onebot/v11/snowluma/ws/"):
            with upgrade(host, route, 101) as (_, receive):
                op, payload = receive()
                check(op == 136 and payload[:2] == struct.pack(">H", 1008), "unauthorized SnowLuma socket retained")
        client("/admin/v1/plugins", want=401)
        check(client("/admin/v1/plugins", admin) == [], "plugins active before installation")
        client("/admin/v1/plugins/{identity}", admin, params={"identity": "web-fetch"}, want=404)
        client("/admin/v1/health", admin, want=403)
        client("/admin/v1/character", admin, want=403)
        persons = "/admin/v1/persons"
        subject = persons + "/{identity}"
        create = dict(request_id=key(), expected_revision=0, display_name="  isolated owner  ")
        client(persons, reader, dict(create, request_id=key()), want=403)
        created = client(persons, admin, create)
        person = created["resource_id"]
        who = {"identity": person}
        check(person in {row["id"] for row in client(persons, reader)["items"]}, "owner missing from list")
        read_only_routes(client, reader)
        if "/admin/v1/platforms" in available:
            platform_configuration(client, reader, settings)
        if "/admin/v1/models/oauth" in available:
            oauth_unavailable(host, client, reader, settings)
        active_soul = character(client, reader, writer)
        metadata = client("/client/v1/meta")
        check(metadata["api_revision"] == 21 and metadata["connector_protocol"] == 5 and
              metadata["character"]["display_name"] == "isolated client", "wrong public profile or protocol")
        operation = "/admin/v1/operations/{identity}"
        creation = {"identity": create["request_id"]}
        check(client(persons, admin, create) == created, "replayed person creation changed the resource")
        client(persons, admin, dict(create, display_name="changed"), want=409)
        check(client(operation, admin, params=creation)["result_resource_id"] == person, "creation receipt missing")
        check(client(subject, admin, params=who)["display_name"] == "isolated owner", "wrong owner profile")
        rename = dict(request_id=key(), display_name="renamed owner")
        for replay in (False, True):
            check(client(subject + "/rename", admin, rename, params=who) == dict(person_id=person, replay=replay),
                  "rename replay mismatch")
        previous = client(subject, admin, params=who)
        check(previous["display_name"] == rename["display_name"], "rename had no effect")
        # The Host retains deterministic failures. A corrected operation needs its own ID.
        stale = operation_body(expected_revision=previous["revision"] - 1)
        client(subject + "/disable", admin, stale, want=409, params=who, problem="version_conflict")
        client(subject + "/disable", admin, dict(stale, expected_revision=previous["revision"]),
               want=409, params=who, problem="request_conflict")
        disable = operation_body(expected_revision=previous["revision"])
        disabled = client(subject + "/disable", admin, disable, params=who)
        check(client(subject + "/disable", admin, disable, params=who) == disabled, "disable replay mismatch")
        state = client(subject, admin, params=who)
        check(not state["enabled"], "disable had no effect")
        client(subject + "/enable", admin, dict(request_id=key(), expected_revision=state["source_revision"]),
               params=who)
        check(client(subject, admin, params=who)["enabled"], "enable had no effect")
        pairing = dict(request_id=key())
        client(subject + "/client-pair", reader, operation_body(), params=who, want=403)
        first_code = client(subject + "/client-pair", admin, pairing, params=who)
        check(client(subject + "/client-pair", admin, pairing, params=who)["code"] is None,
              "replayed pairing revealed a code")
        pair_body = dict(code=first_code["code"], device_label="isolated owner")
        client("/agents/v1/pair", body=pair_body, want=401, problem="unauthenticated")
        primary = client("/client/v1/pair", body=pair_body)
        client("/client/v1/pair", body=pair_body, want=401, problem="unauthenticated")
        host.op("person", "create", other)
        second, visitor = host.pair(person), host.pair(other)
        connector_code = host.op("personal", "issue", person, key(), "connector")
        pair_connector = dict(code=connector_code["code"], device_label="isolated connector")
        client("/client/v1/pair", body=pair_connector, want=401, problem="unauthenticated")
        connector = client("/agents/v1/pair", body=pair_connector)
        client("/agents/v1/pair", body=pair_connector, want=401, problem="unauthenticated")
        token = primary["token"]
        me = "/client/v1/me"
        client(me, connector["token"], want=401, problem="unauthenticated")
        current = client(me, token)
        check(current["person_id"] == person, "wrong principal")
        for route, field in (("/client/v1/memory/facts", "items"), ("/client/v1/automations", "items"),
                             ("/client/v1/artifacts", "items"), ("/client/v1/works", "works"), ("/client/v1/home", "works")):
            client(route, want=401, problem="unauthenticated")
            client(route, connector["token"], want=401, problem="unauthenticated")
            check(client(route, token)[field] == [], "fresh account has unexpected data: " + route)
        client("/client/v1/memory/facts/{fact_id}", token, params={"fact_id": 1},
               want=404, problem="not_found")
        missing_resources(client, token, current["conversation_id"])
        if "/client/v1/activity" in available:
            personal_profile(client, token, visitor["token"], current)
        if "/agents/v1/devices" in available:
            offline_agents(client, token, visitor["token"], connector)
        home = client("/client/v1/home", token)
        check(home["main"]["conversation_id"] == current["conversation_id"], "home follows wrong entry")
        entry = {"identity": current["conversation_id"]}
        events = "/client/v1/conversations/{identity}/events"
        client(events, visitor["token"], params=entry, want=404, problem="not_found")
        client(events, token, params=entry)
        health = "/admin/v1/health"
        client(health, want=401)
        client(health, token, want=403)
        privileged = subject + "/superuser/{action}"
        revision = client(subject, reader, params=who)["revision"]
        client(privileged, reader, operation_body(expected_revision=revision), params=dict(who, action="grant"), want=403)
        client(health, token, want=403)
        client(privileged, admin, operation_body(expected_revision=revision), params=dict(who, action="grant"))
        if "/client/v1/character/avatar" in available:
            avatar(client, token, visitor["token"])
        if "/client/v1/computer" in available:
            isolated_computer(host, client, token, visitor["token"])
        modules = {row["name"] for row in client(health, token)}
        check({"work", "automation"} <= modules, "missing health owners")
        revision = client(subject, reader, params=who)["revision"]
        client(privileged, admin, operation_body(expected_revision=revision), params=dict(who, action="revoke"))
        client(health, token, want=403)
        ended = bindings(host, client, admin, reader, person, other)
        stopped = presences(client, admin, reader, person)
        revoked_token = disposable_identity(host, client, admin, reader, person,
                                            "/admin/v1/devices/{identity}/delete" in available)
        code_request = dict(request_id=key(), purpose="chat")
        first = client("/client/v1/link-codes", token, code_request)
        again = client("/client/v1/link-codes", token, code_request)
        check(not first["replay"] and again["replay"] and again["code"] is None and
              first["code_id"] == again["code_id"], "link code request was not idempotent")
        client("/client/v1/stream", connector["token"], want=401, problem="unauthenticated")
        client("/client/v1/stream", token, query=dict(works="invalid"), want=422, problem="validation_error")
        with host.stream(token) as (before, read, frames):
            check(current["conversation_id"] in {row["conversation_id"] for row in before["conversations"]},
                  "SSE initial subscription lacks original entry")
            request = {"request_id": key()}
            session = client(session_path, token, request)["session_id"]
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                event = read()
                check(event, "SSE closed before new conversation")
                kind, value = event
                if kind == "conversation" and value["conversation_id"] == session:
                    check(value["platform"] == "acp", "wrong incremental conversation")
                    break
            else:
                raise ValueError("missing incremental ACP conversation")
            cursor = len(frames)
        check(client(session_path, token, request)["session_id"] == session, "session duplicated")
        lookup = session_path + "/{session_id}"
        client(lookup, visitor["token"], want=404, params=dict(session_id=session), problem="not_found")
        check(client(lookup, token, params=dict(session_id=session))["conversation_id"] == session,
              "session lookup changed")
        check(client(me, token, conversation=session)["request_scope"] == session, "ACP scope mismatch")
        client(me, visitor["token"], conversation=session, want=404, problem="not_found")
        check(session not in {row["conversation_id"] for row in before["conversations"]} and
              session in {row["conversation_id"] for row in host.sync(token, last=cursor)["conversations"]},
              "SSE reconnect missed committed ACP session")
        check(session not in {row["conversation_id"] for row in host.sync(visitor["token"])["conversations"]},
              "SSE disclosed another person's session")
        if "/client/v1/agent-shares" in available:
            sharing(client, token, visitor["token"], other, session)
            if "/agents/v1/devices" in available:
                live_share(host, client, token, visitor["token"], other, connector)
        receipt = client("/client/v1/requests/{request_id}", token, params=request)
        check(receipt["operation_kind"] == "client.acp_session_new", "original request missing")
        publish = dict(request_id=key(), device_id=connector["device_id"], grantee_person_id=other,
                       label="inbox", access="receive_files")
        client(grant_path, token, dict(publish, request_id=key(), access="full"), want=422)
        client(grant_path, visitor["token"], publish, want=404)
        grant = client(grant_path, token, publish)
        check(client(grant_path, token, publish) == grant, "share duplicated")
        client(grant_path, token, dict(publish, label="different"), want=409)
        check(client(grant_path, visitor["token"])["received"][0]["state"] == "active", "share not readable")
        revoked = client(grant_path + "/{identity}/revoke", token, dict(request_id=key()),
                         params={"identity": grant["id"]})
        check(revoked["state"] == "revoked", "revocation failed")
        target = dict(id="desktop", scope="device", label="Desktop", current="1",
                      available="2", detail="fixture", reference="release-2")
        client(updates + "sync", token, dict(targets=[target, target]), want=422)
        check(not client(updates + "sync", token, dict(targets=[target]))["pending"], "implicit selection")
        inventory = host.op("personal", "update-inventory", person)["targets"]
        selected = host.op("personal", "approve-update", person, key(), inventory[0]["token"], "--ttl", "600")
        op = {"operation_id": selected["operation_id"]}
        for claimant, expected in ((second, False), (primary, True), (primary, False)):
            check(client(updates + "claim", claimant["token"], op) == {"claimed": expected}, "claim owner/replay")
        for user, state, expected in [(second, "succeeded", False), (primary, "unknown", True),
                                      (primary, "succeeded", True), (primary, "succeeded", True),
                                      (primary, "failed", False)]:
            result = client(updates + "result", user["token"], dict(op, status=state, detail="fixture"))
            check(result == {"recorded": expected}, "receipt owner/replay")
        devices = "/client/v1/devices/{identity}"
        delete = dict(request_id=key())
        device = {"identity": second["device_id"]}
        client(devices + "/delete", token, operation_body(), params=device, want=409, problem="precondition_failed")
        with host.stream(second["token"]) as (_, read, _frames):
            client(devices, token, method="DELETE", params=device)
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if read() is None:
                    break
            else:
                raise ValueError("revoked device retained SSE access")
        client("/client/v1/stream", second["token"], want=401, problem="unauthenticated")
        client(me, second["token"], want=401, problem="unauthenticated")
        client(devices + "/delete", visitor["token"], delete, params=device, want=404)
        for replay in (False, True):
            check(client(devices + "/delete", token, delete, params=device)["replay"] is replay,
                  "delete operation duplicated")
        read_attachment = attachment(client, token, visitor["token"], current["conversation_id"])
    with host.running():
        read_attachment()
        client("/client/v1/me", second["token"], want=401)
        client("/client/v1/me", revoked_token, want=401, problem="unauthenticated")
        client(health, token, want=403)
        check(client("/admin/v1/bindings/{identity}", reader, params=ended)["status"] == "ended",
              "cold start resurrected a binding")
        check(client("/admin/v1/presences/{identity}", reader, params=stopped)["status"] == "ended",
              "cold start resurrected a receiver")
        check(client("/admin/v1/character/soul", reader)["revision"] == active_soul, "cold start lost SOUL")
        check(client(operation, admin, params=creation)["result_resource_id"] == person,
              "original Admin operation missing after interruption")
        check(client("/client/v1/requests/{request_id}", token, params=delete)["result"]["deleted"],
              "device receipt lost after restart")
        check(client(grant_path, visitor["token"])["received"][0]["state"] == "revoked", "revocation lost")
        check(client("/client/v1/requests/{request_id}", token, params=request) == receipt, "receipt changed")

        query = dict(range="all", timezone="UTC", end=(datetime.now(UTC) + timedelta(hours=1)).isoformat())
        scenarios = {"history": history_contention(host, reader, query)}
        host.op("person", "set-admin", person, "true")
    admin = shared_admin
    scenarios["devices"] = device_checks(root, host, client, token, visitor["token"], admin) or {}
    with host.running():
        host.op("person", "set-admin", person, "false")
        client(health, token, want=403)
    scenarios["personal"] = personal_checks(root, host, client, token, visitor["token"], admin) or {}
    with host.running():
        host.op("person", "set-admin", person, "true")
        try:
            scenarios["credentials"] = verify_credentials(host, surfaces, probes, revoked_token, connector["token"])
            probes.clear()
            from backend_history import exercise as owner_history
            scenarios["aggregate"] = aggregate_health(host, token)
            scenarios["owner_history"] = owner_history(host, token, visitor["token"], admin)
            scenarios["tls"] = tls_proxy(host, token, visitor["token"], admin, person, connector["token"])
            scenarios["proxy"] = proxy_streams(host, token, visitor["token"], connector, upgrade)
            scenarios["legacy"] = legacy(root, host, token, visitor["token"], admin, person, connector["token"])
        finally:
            host.op("person", "set-admin", person, "false")
    from backend_snowluma import exercise as snow_checks
    scenarios["snowluma"] = isolated_profile(host, "snowluma", lambda h: snow_checks(h, upgrade))
    scenarios["same_tree_health"] = same_tree_receipts(host)
    scenarios["hybrid"] = isolated_profile(host, "hybrid", hybrid_probe)
    scenarios["reflection"] = isolated_profile(host, "reflection", lambda h: reflection_probe(root, h))
    scenarios["sdk"] = isolated_profile(host, "sdk", sdk_plugin_profile)
    scenarios["models"] = isolated_profile(host, "models", model_profile)
    from backend_lifecycle import INPUTS, owners
    from backend_release import RELEASE, lifecycle
    if all(os.environ.get(name) for name in (*RELEASE, *INPUTS)):
        scenarios["installed"] = isolated_profile(host, "installed", lambda h: owners(root, h))
    elif all(os.environ.get(name) for name in RELEASE):
        scenarios["installed"] = isolated_profile(host, "installed", lambda h: lifecycle(root, h))
    else:
        scenarios["installed"] = dict(pending=["verified EXT-082 package missing for plugin lifecycle"])
    with host.running():
        scenarios["replay"] = replay_checks(root, host, client, token, visitor["token"], admin)
    return scenarios


def verify(root, host):
    matrix = contract(root, Path(os.environ["YUKI_EXT_078"]))
    matrix["scenarios"] = exercise(root, host, matrix["surfaces"])
    for row in matrix["surfaces"]:
        matches = [event for event in host.events
                   if (event["method"], event["path"]) == (row["method"], row["path"])]
        observed = [event["status"] for event in matches]
        verified = {"/agents/v1/connect", "/client/v1/computer/display"}
        verified.update(matrix["scenarios"]["snowluma"]["authenticated_paths"])
        accepted_socket = row["method"] == "WEBSOCKET" and 101 in observed and row["path"] in verified
        coverage = ("exercised" if accepted_socket or any(200 <= code < 300 for code in observed) else
                    "negative_only" if observed else "pending")
        rejected = sorted({event["actor"] for event in matches if event["status"] == 401})
        if "operation_id" in row and row["path"] not in ("/client/v1/meta", "/client/v1/pair", "/agents/v1/pair"):
            check({"anonymous", "revoked_device", "connector"} <= set(rejected),
                  "incomplete credential matrix: " + row["method"] + " " + row["path"])
        row.update(statuses=observed, coverage=coverage, unauthenticated=rejected,
                   errors=sorted({event["status"] for event in matches if event["status"] >= 400}))
    operations = [row for row in matrix["surfaces"] if "operation_id" in row]
    check(len(operations) == 131, "operation audit must exclude extra surfaces")
    matrix["operation_counts"] = {kind: sum(row["coverage"] == kind for row in operations)
                                  for kind in ("exercised", "negative_only", "pending")}
    matrix["unregistered_operations"] = [
        row["method"] + " " + row["path"] for row in operations
        if row["router"]["status"] == 404 or (row["router"]["allow"] and row["method"] not in row["router"]["allow"])]
    matrix["anonymous_rejections"] = sorted({
        event["method"] + " " + event["path"] for event in host.events
        if event["actor"] == "anonymous" and event.get("problem") == "unauthenticated"})
    matrix["protocol_fixtures"] = ["local protocol 5 hello and ping when installed", "SnowLuma unconfigured and loopback OneBot/VNC",
                                   "display unavailable without manager"]
    matrix["sse"] = dict(incremental_conversation=True, reconnect_with_cursor=True, revoked_device_closed=True)
    matrix["pairing"] = dict(chat="wrong purpose and spent code rejected", connector="wrong purpose and spent code rejected")
    matrix["pending"] = ["OAuth provider login disabled",
                         "T1315/4668 in-process ASGI worker and Dream hooks unavailable in the Rust Host"]
    matrix["snowluma"] = dict(unconfigured=dict(lifecycle=503, display_ticket=404, unauthorized_close=1008),
                              simulated=matrix["scenarios"]["snowluma"], live_gateway=False)
    for scenario in matrix["scenarios"].values():
        matrix["pending"].extend(scenario.get("pending", []))
    matrix["restart"] = "forced stop after acknowledged writes, then cold read and revocation checks"
    matrix["observed_surfaces"] = sum(bool(row["statuses"]) for row in matrix["surfaces"])
    matrix["coverage_counts"] = {kind: sum(row["coverage"] == kind for row in matrix["surfaces"])
                                 for kind in ("exercised", "negative_only", "pending")}
    matrix["unverified_operations"] = [row["method"] + " " + row["path"] for row in matrix["surfaces"]
                                       if row["coverage"] != "exercised"]
    return matrix


def run(root, output, *, preparation=False):
    return stage(root, "EXT-046", "desktop-route-contracts.json", lambda host: verify(root, host),
                 needs=("YUKI_EXT_078",), preparation=preparation)


def prepare(root, output):
    return run(root, output, preparation=True)
