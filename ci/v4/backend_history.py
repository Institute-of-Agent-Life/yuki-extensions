"""EXT-046. Public probes during actual requests blocked at the Rust writer boundary."""
from contextlib import closing
from http.client import HTTPConnection
import json
import select
import sqlite3
import time

from assembled_backend import check


HEALTH = "/admin/v1/health"


def _public(host, baseline):
    start = time.monotonic_ns()
    public = host.http("/healthz")
    middle = time.monotonic_ns()
    live = host.http("/livez")
    end = time.monotonic_ns()
    check(live["live"] is True and live["status"] == "alive", "liveness unavailable during history contention")
    for field in ("status", "database_read", "database_writer", "memory", "automation_enabled",
                  "automation_worker_running", "memory_self_reflection", "memory_embedding_enabled",
                  "memory_embedding_configured"):
        check(public[field] == baseline[field], "unstable public health: " + field)
    check(public["database_read"] == "ok" and public["database_writer"] == "accepting",
          "public database classification changed")
    check(set(public["memory_self_reflection"]) == {"enabled", "running"}, "private reflection data exposed")
    for name in ("enabled", "running"):
        check(public["runtime_work"][name] == baseline["runtime_work"][name], "Work runtime changed")
    runtime = public["runtime_work"]
    check(type(runtime["active_scopes"]) is int and runtime["active_scopes"] >= 0
          and all(type(runtime[k]) is bool for k in ("wait_running", "chat_admission_enabled"))
          and isinstance(runtime["phase_timings"], dict)
          and all(runtime[k] is None or isinstance(runtime[k], str) for k in
                  ("last_error_category", "wait_error_category", "maintenance_error_category")),
          "missing Work runtime counters or lifecycle fields")
    check("memory_maintenance_last_success_at" in public and all(
        type(public[k]) is bool for k in ("web_configured", "vision_configured", "plugin_system_enabled",
                                         "memory_maintenance_running")), "incomplete public capabilities")
    private = {"backlog", "provider_requests", "calls_today", "last_run_status", "active_contested_count",
               "superseded_without_chain_count", "active_work_count", "active_wait_count", "pending_oldest_seconds",
               "active_wait_oldest_seconds", "active_count", "dream_runs", "last_run_id", "recent_runs"}

    def inspect(value):
        if isinstance(value, dict):
            check(not private.intersection(value), "private history returned on public endpoint")
            for child in value.values():
                inspect(child)
        elif isinstance(value, list):
            for child in value:
                inspect(child)

    inspect(public)
    return dict(health_us=(middle-start)//1000, live_us=(end-middle)//1000)


def _blocked(host, actor, route, target):
    """Send the complete HTTP request before probing. No SQLite schema or data changes."""
    baseline = host.http("/healthz")
    uri = (host.data / "core.sqlite").as_uri() + "?mode=rw"
    with closing(sqlite3.connect(uri, uri=True, timeout=5)) as lock, closing(
            HTTPConnection("127.0.0.1", host.port, timeout=10)) as connection:
        lock.execute("BEGIN IMMEDIATE")
        try:
            connection.request("GET", route, headers={"Authorization": "Bearer " + actor})
            sent = time.monotonic_ns()
            check(not select.select([connection.sock], [], [], .1)[0], target + " returned before admission")
            timings = _public(host, baseline)
            check(not select.select([connection.sock], [], [], 0)[0], target + " did not overlap both public probes")
            released = time.monotonic_ns()
        finally:
            lock.rollback()
        response = connection.getresponse()
        check(response.status == 200, target + " request failed after release")
        result = json.loads(response.read())["data"]
        end = time.monotonic_ns()
    timings.update(target=target, route=route, gate="SQLite writer admission", before_release_us=(released-sent)//1000,
                   after_release_us=(end-released)//1000)
    return result, timings


def _workers(rows):
    workers = {row["name"]: row for row in rows}
    check(workers["database"]["healthy"], "authorized health unavailable after release")
    return workers


def exercise(host, token, visitor, reader):
    """T1317. Retain the independent SQL probes and add Host-owned history requests."""
    host.http(HEALTH, visitor, want=403)
    work_path = "/admin/v1/works"
    works = host.http(work_path, reader)["items"]
    cancelled = {row["id"] for row in works if row["state"] == "cancelled"}
    check(len(cancelled) >= 2, "expected two cancelled Work histories")
    listing, work = _blocked(host, reader, work_path, "work")
    check(cancelled == {row["id"] for row in listing["items"] if row["state"] == "cancelled"},
          "Work history changed during public probes")
    schedules = "/client/v1/automations"
    schedule, = host.http(schedules, token)["items"]
    check(schedule["state"] == "paused" and not host.http(schedules, visitor)["items"],
          "paused automation missing or visible to another person")
    rows, automation = _blocked(host, token, HEALTH, "automation")
    workers = _workers(rows)
    check(host.http(schedules, token)["items"] == [schedule], "automation changed while health was blocked")
    check(all(isinstance(workers[name]["running"], bool) for name in ("work", "automation")),
          "invalid runtime worker state")
    detail = workers["work"]
    check(workers["automation"]["active_count"] == 0, "paused automation counted as active")
    check(all(type(detail[k]) is int and detail[k] >= 0 for k in ("active_work_count", "active_wait_count"))
          and all(detail[k] is None or detail[k] >= 0 for k in ("pending_oldest_seconds", "active_wait_oldest_seconds")),
          "invalid Work history aggregates")
    return dict(case="T1317", cancelled=len(cancelled), scheduled=1, paused=1, gates=[work, automation],
                active_work_count=detail["active_work_count"], active_wait_count=detail["active_wait_count"],
                active_automations=workers["automation"]["active_count"])


def reflection_history(host, admin, unauthorized, expected):
    """T1315/T4668. Keep a real completed provider attempt while switching off the worker."""
    original = host.config.read_bytes()
    try:
        # Only the caller's isolated, stopped reflection profile gets this synthetic audit flag.
        uri = (host.data / "core.sqlite").as_uri()
        with closing(sqlite3.connect(uri + "?mode=rw", uri=True)) as db, db:
            db.execute("PRAGMA foreign_keys=ON")
            fact, = db.execute("SELECT id FROM memory_facts WHERE status='active' AND fact_key='first-episode'")
            db.execute("INSERT INTO memory_conflict_flags(fact,role) VALUES(?,'original')", fact)
            check(db.execute("SELECT count(*) FROM memory_fact_states WHERE status='active' AND "
                             "conflict_state='contested'").fetchone() == (1,), "audit seed missing")
        host.config.write_text(host.base + '\n[reflection_budget]\ntimezone="Asia/Shanghai"\nmax_daily_calls=2\n')
        with host.running():
            host.http(HEALTH, unauthorized, want=403)
            public = host.http("/healthz")
            check(public["memory_self_reflection"] == dict(enabled=False, running=False),
                  "removed reflection profile still advertised as running")
            rows, audit = _blocked(host, admin, HEALTH, "reflection-disabled")
            audit_result = _workers(rows)["memory_consistency"]
            check(audit_result["active_contested_count"] == 1 and audit_result["superseded_without_chain_count"] == 0,
                  "incorrect consistency report")
            worker = _workers(rows)["memory_self_reflection"]
            check(not worker["enabled"] and not worker["running"] and worker["calls_today"] == 1
                  and worker["last_run_status"] == "completed" and worker["backlog"]["provider_requests"] == expected,
                  "stopping reflection lost its original accounting")
            run = host.op("memory", "dream", "begin")["run"]
            result = host.op("memory", "dream", "finish", run, json.dumps({"status": "completed"}))
            check(result["run"] == run and result["status"] == "completed", "Dream did not finish")
            uri = (host.data / "core.sqlite").as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True)) as db:
                check(db.execute("SELECT status,completed_at IS NOT NULL FROM memory_dream_runs WHERE id=?",
                                 (run,)).fetchall() == [("completed", 1)], "Dream history was not retained")
            rows, dream = _blocked(host, admin, HEALTH, "completed-dream")
            history = _workers(rows)["memory_dream_worker"]
            check(history["run_count"] == 1 and history["last_run_status"] == "completed"
                  and [(r["id"], r["status"]) for r in history["recent_runs"]] == [(run, "completed")],
                  "authorized Dream history differs from committed run")
            check(_workers(rows)["memory_self_reflection"]["calls_today"] == 1, "Dream inflated reflection usage")
            host.http(HEALTH, unauthorized, want=403)
        with host.running():
            cold = _workers(host.http(HEALTH, admin))
            check(cold["memory_dream_worker"]["recent_runs"] == history["recent_runs"]
                  and cold["memory_consistency"]["active_contested_count"] == 1, "cold history changed")
            worker = cold["memory_self_reflection"]
            check(worker["calls_today"] == 1 and worker["backlog"]["provider_requests"] == expected,
                  "cold restart lost provider receipts")
        return dict(cases=["T1315", "T4668"], disabled_calls_today=1, completed_dream=True,
                    gates=[audit, dream], active_contested=1, fixture="synthetic flag on applied reflection fact")
    finally:
        host.config.write_bytes(original)
