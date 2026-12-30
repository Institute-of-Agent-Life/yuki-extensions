"""Same-request retries against EXT-046's disposable Host. Never persist request contents."""
import json

from assembled_backend import check, key


# Only operations whose effects are bound to a request_id. Isolated model updates and
# terminal I/O use separate fixtures with their own wire-response sequences.
CLIENT = {
    "acp/sessions", "acp/sessions/{session_id}/requests/{request_id}/cancel",
    "agent-shares", "agent-shares/requests/{permission_id}/answer",
    "agent-shares/{identity}/revoke", "agent-shares/{identity}/stop",
    "automations/{automation_id}/actions/{action}",
    "character", "character/avatar", "character/soul", "character/soul/reload",
    "computer-access", "computer-access/{identity}/revoke", "computer/control",
    "computer/restore", "computer/sleep", "computer/snapshots", "computer/wake",
    "devices/{identity}/delete", "link-codes", "me/proactive-route",
    "memory/facts/{fact_id}/corrections", "messages", "uploads",
    "works/{identity}/cancel", "works/{identity}/inputs", "works/{identity}/move",
    "works/{identity}/native-requests/{permission_id}/answer",
}
ADMIN = {
    "bindings/{identity}/disable", "bindings/{identity}/enable",
    "bindings/{identity}/transfer", "bindings/{identity}/unbind",
    "character", "character/soul", "character/soul/reload",
    "devices/{identity}/delete", "devices/{identity}/revoke",
    "persons", "persons/{identity}/bindings", "persons/{identity}/client-pair",
    "persons/{identity}/disable", "persons/{identity}/enable", "persons/{identity}/forget",
    "persons/{identity}/merge", "persons/{identity}/rename", "persons/{identity}/superuser/{action}",
    "platforms/apply", "presences", "presences/{identity}",
    "presences/{identity}/transfer", "presences/{identity}/unregister", "works/{identity}/{action}",
}
KEYED = {"/client/v1/" + name for name in CLIENT} | {"/admin/v1/" + name for name in ADMIN}
CODES = {"/client/v1/link-codes", "/admin/v1/persons/{identity}/client-pair"}


TARGET_CONFLICTS = {
    "/admin/v1/bindings/{identity}/disable", "/admin/v1/bindings/{identity}/transfer",
    "/admin/v1/bindings/{identity}/unbind", "/admin/v1/persons/{identity}/client-pair",
    "/admin/v1/persons/{identity}/forget", "/admin/v1/persons/{identity}/merge",
    "/admin/v1/persons/{identity}/rename", "/admin/v1/persons/{identity}/superuser/{action}",
    "/admin/v1/presences/{identity}/transfer", "/admin/v1/presences/{identity}/unregister",
}


def _row(host, operation):
    if not hasattr(host, "_write_checks"):
        host._write_checks = {}
    return host._write_checks.setdefault(operation, dict(errors=[], retries=0))


def record(host, route, *, method="POST", retry=None, error=None, problem=None, alternative=None):
    """Register a verified outcome from a dedicated wire fixture, without request data."""
    row = _row(host, f"{method} {route}")
    if retry is not None:
        check(retry in ("request_id", "operation_id"), "missing retry key type")
        row.update(retries=row["retries"] + 1, key=retry)
    if error is not None:
        check(isinstance(error, int) and (400 <= error < 600 or (error == 200 and problem)),
              "business rejection requires a status and, on success, a refusal reason")
        outcome = dict(status=error, problem=problem)
        if outcome not in row["errors"]:
            row["errors"].append(outcome)
    if alternative is not None:
        check(isinstance(alternative, str) and alternative.strip(), "missing one-shot behavior")
        row["alternative"] = alternative


def merge_checks(host, isolated_host):
    """Combine only outcomes observed on the same candidate in another disposable profile."""
    check(host is not isolated_host and host.identity == isolated_host.identity, "wrong replay candidate")
    for operation, source in getattr(isolated_host, "_write_checks", {}).items():
        row = _row(host, operation)
        if source["retries"]:
            row.update(retries=row["retries"] + source["retries"], key=source["key"])
        for error in source["errors"]:
            if error not in row["errors"]:
                row["errors"].append(error)
        if "alternative" in source:
            row["alternative"] = source["alternative"]


def _conflicts(host, route, token, body, options, expected):
    # Keep the original key, change only the target, revision, content or operation.
    conflict = dict(options, want=409, problem="request_conflict")
    changed = body
    if route in TARGET_CONFLICTS:
        conflict["params"] = dict(options["params"], identity=key())
    elif route == "/client/v1/character/avatar":
        if options["method"] == "PUT":
            query = options["query"]
            conflict["query"] = dict(query, expected_revision=query["expected_revision"] + 1)
        else:
            changed = dict(body, expected_revision=body["expected_revision"] + 1)
    elif route.endswith("/character/soul"):
        changed = dict(body, content=body["content"] + " changed")
        observe(host, route + "/reload", token, dict(request_id=body["request_id"]),
                dict(want=409, problem="request_conflict"))
    else:
        return
    observe(host, route, token, changed, conflict)
    check(host.http(route, token, body, **options) == expected, route + " conflict replaced successful receipt")


def observe(host, route, token, body, options):
    """Return the original result. A retry must pass the same HTTP and payload checks."""
    result = host.http(route, token, body, **options)
    method = options.get("method") or ("POST" if body is not None else "GET")
    if not token or method == "GET":
        return result
    status = options.get("want", 200)
    operation = f"{method} {route}"
    request = body if isinstance(body, dict) else options.get("query") or {}
    params = options.get("params") or {}
    row = _row(host, operation)
    keyed = route in KEYED and (request.get("request_id") or params.get("request_id"))
    if status >= 400:
        if status in (404, 409, 422, 503):
            error = dict(status=status, problem=options.get("problem"))
            if not any(item["status"] == status and item["problem"] == error["problem"] for item in row["errors"]):
                if keyed and error["problem"] and status in (409, 422):
                    host.http(route, token, body, **options)
                    error["retried"] = True
                row["errors"].append(error)
        return result
    if row["retries"] and "{action}" not in route:
        return result
    if keyed:
        expected = result
        if route in CODES:
            check(result.get("code") and result["replay"] is False, operation + " missing first code")
            expected = dict(result, code=None, replay=True)
        elif isinstance(result, dict) and "replay" in result:
            expected = dict(result, replay=True)
        kind = "request_id"
    elif route == "/client/v1/updates/claim" and result == {"claimed": True}:
        expected = {"claimed": False}
        kind = "operation_id"
    elif (route == "/client/v1/updates/result" and request.get("status") == "succeeded"
          and result == {"recorded": True}):
        expected = result
        kind = "operation_id"
    else:
        return result
    repeated = host.http(route, token, body, **options)
    check(repeated == expected, operation + " same-key receipt changed")
    _conflicts(host, route, token, body, options, expected)
    record(host, route, method=method, retry=kind)
    return result


def exercise(root, host, client, token, visitor_token, admin):
    """Check a second paired device, a different person and conflicting operations."""
    path = "/client/v1/link-codes"
    lookup = "/client/v1/requests/{request_id}"
    owner = client("/client/v1/me", token)["person_id"]
    sibling = host.pair(owner)["token"]
    params = {"request_id": key()}
    body = dict(params, purpose="chat")
    issued = client(path, token, body)
    check(issued["code"] and not issued["replay"], "initial link code missing")
    receipt = client(lookup, sibling, params=params)
    check(receipt["found"] and receipt["operation_kind"] == "client.link_code" and
          receipt["result"]["code_id"] == issued["code_id"] and issued["code"] not in json.dumps(receipt),
          "wrong or unredacted link-code receipt")
    check(client(lookup, visitor_token, params=params) == {"found": False}, "receipt crossed person scope")
    client(path, sibling, dict(params, purpose="connector"), want=409, problem="request_conflict")
    client("/client/v1/acp/sessions", sibling, params, want=409, problem="request_conflict")
    client("/client/v1/messages", sibling, dict(params, text="conflicting request"),
           want=409, problem="request_conflict")
    check(client(path, sibling, body) == dict(issued, code=None, replay=True) and
          client(lookup, token, params=params) == receipt, "conflict changed the original receipt")

    manifest = json.loads((root / "ci/v4/main-api-operations.json").read_text())
    writes = {item["method"] + " " + item["path"] for item in manifest["operations"]
              if item["method"] in {"POST", "PUT", "PATCH", "DELETE"}}
    evidence = host._write_checks
    retries = {op for op, item in evidence.items() if item["retries"]}
    alternatives = {op: item["alternative"] for op, item in evidence.items() if "alternative" in item}
    errors = {op for op, item in evidence.items() if item["errors"]}
    check({"POST /client/v1/messages", "POST /client/v1/link-codes",
           "POST /admin/v1/persons"} <= retries, "missing EXT-046 replay fixtures")
    return dict(checks=evidence, retries=sorted(writes & retries), alternatives=alternatives,
                business_rejections=sorted(writes & errors), cross_device_redaction=True, cross_person_hidden=True,
                same_key_changed_purpose=409, same_key_changed_operation=409,
                pending=["no retry or one-shot evidence: " + op for op in sorted(writes - retries - alternatives.keys())]
                + ["business error not observed: " + op for op in sorted(writes - errors)])
