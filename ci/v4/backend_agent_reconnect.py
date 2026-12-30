"""Exercise a real installed Connector journal across loss before native.notify."""
import json
import os
from pathlib import Path
import subprocess
import sys


def journal(path):
    # Executed in the private venv containing the exact EXT-082 wheel. Never
    # add the source checkout to the import path of the journal consumer.
    from yuki_agent_connector.journal import Journal
    request = json.load(sys.stdin)
    store = Journal(path, namespace=request["namespace"])
    try:
        command = request["command"]
        event = request["event"]
        phase = request["phase"]
        if phase == "begin":
            if store.begin(command) is not None:
                raise RuntimeError("original operation already exists")
            store.append(event)
        elif phase == "recover":
            original = store.original(command["id"])
            if original is None or original[0] != command or store.begin(command) is None:
                raise RuntimeError("cannot resume the exact original task")
        elif phase == "ack":
            store.ack(event["event_id"])
        else:
            raise ValueError("unknown journal phase")
        row = store.next_event()
        print(json.dumps(None if row is None else json.loads(row[2])))
    finally:
        store.close()


if __name__ == "__main__":
    journal(Path(sys.argv[1]))
else:
    from assembled_backend import Candidate, check, key
    from backend_personal_checks import operation, result, rows, scripted, tool, work as personal_work


def exercise(original, python):
    work = original.work / "agent-reconnect"
    work.mkdir(mode=0o700)
    host = Candidate(work)
    check(host.identity == original.identity, "agent case changed Rust Host")
    person, observer = key(), key()
    with scripted(host) as (driver, marker, connector):
        host.op("person", "create", person)
        user = host.op("account", "open", "qq", "agent", "200", "1", "--person", person, "--start", "1")
        bot = host.op("account", "open", "qq", "agent", "100", "1", "--start", "1")
        host.op("person", "create", observer)
        observer_token = host.pair(observer)["token"]
        token = host.pair(person)["token"]
        device = host.pair(person, "connector")

        def connect():
            exchange = host.http("/core/v1/entry/exchange", device["token"],
                                 dict(purpose="connector", plugin="connector"))
            ready = connector.call("device.connect", proof=exchange["proof"])
            check(ready["device_id"] == device["device_id"], "device changed after reconnect")
            return ready

        first = connect()
        source = dict(source="agent-input", account=user["account"], bot_stage=bot["assignment"],
                      reply_bot="100", occurred=100, observed=100, kind="message",
                      sender=dict(nickname="Alice"), segments=[dict(type="text", text=marker)])
        supplement = host.op("ingress", "record", json.dumps(dict(source, source="file-input")), "--accept")
        file_work = personal_work(host, host.http, token, observer_token, None, driver,
                                  host.http("/client/v1/me", token), supplement["event"], device["device_id"])
        host.op("ingress", "record", json.dumps(dict(source, occurred=200, observed=200)), "--accept")
        driver.next()
        turn = driver.next(tool("manage_task", "start", action="start", goal="isolated question"),
                           tool("start_subtask", "delegate", goal="ask about input",
                                executor=dict(device=device["device_id"], agent="claude")))
        child = result(turn, "delegate")
        record = child["child_id"]
        prompt = connector.take(record, "prompt")
        command = dict(id=prompt["key"], instance_id=prompt["agent"], action="prompt", arguments=prompt)
        event = dict(type="event", event_id=key(), operation_id=command["id"], kind="request",
                     payload=dict(kind="request", control=command["id"], permission_id=key(),
                                  request="permission", tool="fixture", answer_at="yuki_or_user"))

        def installed(phase):
            body = dict(phase=phase, namespace=first["journal_namespace"], command=command, event=event)
            process = subprocess.run([python, "-I", "-B", Path(__file__).resolve(), work / "journal.sqlite"],
                                     cwd=work, input=json.dumps(body), capture_output=True, text=True, timeout=10,
                                     env=dict(PATH=os.defpath, HOME=str(work), TMPDIR=str(work)))
            check(process.returncode == 0, "installed journal failed during " + phase)
            return json.loads(process.stdout)

        persisted = installed("begin")
        check(connector.call("device.close", handle=first["handle"])["closed"], "connection stayed open")
        check(not rows(host, "SELECT 1 FROM work_delegation_requests WHERE work=?", record),
              "Host saw the question before notify")
        second = connect()
        check(second["connection_epoch"] > first["connection_epoch"] and
              second["journal_namespace"] == first["journal_namespace"], "lost device journal namespace")
        pending = installed("recover")
        check(persisted == pending and pending["operation_id"] == prompt["key"] and
              pending["payload"] == event["payload"], "wrong question after process exit")

        def notify(identity, payload):
            return connector.call("native.notify", handle=second["handle"], operation=record,
                                  event_key=identity, payload=payload)

        emitted = notify(pending["event_id"], pending["payload"])
        check(emitted["accepted"] and not emitted["replay"], "event was not accepted")
        check(notify(pending["event_id"], pending["payload"])["replay"], "lost ACK duplicated question")
        check(installed("ack") is None, "acknowledged event still pending")
        view, = host.http("/client/v1/delegations", token)["delegations"]
        question, = view["delegation"]["pending"]
        check(view["work_id"] == record and view["parent_work_id"] == child["parent_work_id"] and
              question["operation_id"] == prompt["key"], "new task substituted for original")
        route = "/client/v1/works/{identity}/native-requests/{permission_id}/answer"
        params = dict(identity=record, permission_id=question["permission_id"])
        request = operation(option_id="deny")
        receipt = host.http(route, token, request, params=params)
        answer = connector.take(record, "respond")
        check(answer["permission_id"] == event["payload"]["permission_id"] and
              answer["key"] == receipt["operation_id"] and answer["answer"] == "deny",
              "answer was routed outside original permission")
        check(host.http(route, token, request, params=params) == dict(receipt, replay=True), "answer replay lost")
        check(notify(key(), dict(kind="control_receipt", control=answer["key"],
                                 outcome="response_submitted"))["accepted"], "answer receipt rejected")
        check(notify(key(), dict(kind="turn_end", control=prompt["key"]))["accepted"], "turn end rejected")
        check(rows(host, "SELECT status FROM work_nodes WHERE id=?", record) == [("completed",)] and
              rows(host, "SELECT intent FROM work_native_controls WHERE work=? ORDER BY rowid", record)
              == [("prompt",), ("respond",)], "delegation not settled exactly once")
        driver.release()
    original.events.extend(dict(e, profile="agent-reconnect") for e in host.events)
    return dict(work=record, authorized_file_work=file_work, parent=child["parent_work_id"], connector="installed wheel journal",
                epochs=[first["connection_epoch"], second["connection_epoch"]], replay="same original question",
                native="isolated stdio protocol peer", controls=["prompt", "respond"], terminal="completed")
