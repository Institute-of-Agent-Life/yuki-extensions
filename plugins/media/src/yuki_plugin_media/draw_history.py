"""Read an authorized, immutable export. Import never contacts a provider or sends media."""
from .drawing import encoded, digest


async def transfer(worker, scope, original):
    await worker.host.authorize(scope, "import", original["id"])
    if original["scope"] != scope or not original["id"]:
        raise PermissionError("wrong_owner")
    key = original["id"]
    fingerprint = digest(encoded(original).encode())
    with worker.db() as db:
        row = db.execute("SELECT record FROM history WHERE scope=? AND original=?", (scope, key)).fetchone()
    if row:
        import json
        saved = json.loads(row[0])
        if saved["fingerprint"] != fingerprint:
            raise ValueError("history_conflict")
        return saved
    items = []
    for image in original.get("images", []):
        source = image["source"]
        try:
            await worker._verified(scope, source, image["sha256"])
            state = "available"
        except FileNotFoundError:
            state = "missing"
        except PermissionError:
            state = "revoked"
        except ValueError:
            state = "changed"
        items.append({"source": source, "sha256": image["sha256"], "state": state,
                      "tags": image.get("tags"), "format": image.get("format")})
    payment = original["payment"]
    if payment not in ("reported", "unquoted", "unknown", "not_charged"):
        raise ValueError("invalid_payment")
    record = dict(fingerprint=fingerprint, id=key, payment=payment, reported_cost=original.get("reported_cost"),
                  images=items, deliveries=original.get("deliveries", []), run=original.get("run"))
    await worker.host.authorize(scope, "import", key)
    with worker.db() as db:
        db.execute("INSERT INTO history VALUES(?,?,?)", (scope, key, encoded(record)))
        for item in items:
            if item["tags"] is not None and item["state"] == "available":
                db.execute("INSERT OR IGNORE INTO stickers VALUES(?,?,?,?)",
                           (scope, item["sha256"], encoded(item["source"]), encoded(item["tags"])))
        if run := record["run"]:
            status = run["status"]
            if status in {"running", "pending", "claimed"}:
                status = "unknown"
            if status not in {"succeeded", "failed", "unknown"}:
                raise ValueError("invalid_run_status")
            result = dict(status=status, payment=payment, reported_cost=record["reported_cost"],
                          images=[dict(path=item["source"]["path"], sha256=item["sha256"], format=item["format"])
                                  for item in items if "path" in item["source"]])
            db.execute("INSERT INTO runs VALUES(?,?,?,?,?)", (run["id"], scope, run["request"],
                       digest(encoded(run["arguments"]).encode()), encoded(result)))
        for item in record["deliveries"]:
            status = item["receipt"]["status"]
            if status not in {"sent", "failed", "unknown", "claimed", "not_sent"} or not item["key"]:
                raise ValueError("invalid_delivery")
            # Freeze even unstarted legacy parts. No send is authorized by an archive.
            receipt = item["receipt"] if status != "claimed" else {"status": "unknown"}
            fp = digest(encoded([item["selection"], item["destination"]]).encode())
            db.execute("INSERT INTO deliveries VALUES(?,?,?,?)", (item["key"], scope, fp, encoded(receipt)))
    return record
