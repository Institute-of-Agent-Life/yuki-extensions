# Trace query candidate

This independent Rust plugin queries one page of the original core timeline.
It consumes unpublished CORE-037 `1e7b89362b6f` and SDK alpha.11. Install the
plugin's declared grants and `trace_query` tool in the Host. The
isolated installation is exercised by `tests/cases/EXT-037.py`.

```json
{"kind":"event","identity":"1","after":0,"limit":20,"content":false}
```

`kind` selects an original event, turn or Work. `identity` is its original core
ID. Metadata is the default; requesting payload requires an explicit boolean
and the Host's separate content permission. Every call uses the actual
Host-issued tool handle. The plugin cannot supply another actor or role. The
Host rechecks current authority and sources; rejected reads return an error.
Pages are bounded to 20 rows, and cursor values are returned by the core.

Chat commands cannot export traces. Use the authorized admin interface. The Rust reader
only supports trace.read. EXT-037 verifies its parameter checks offline.

The Python timeline accepts typed Host metadata, discards payloads and keeps numeric
summaries behind a separate permission check. Supply an authorization callback for
the current reader and revalidate it on each call. A trace can be missing even when
an effect succeeded. Request the original receipt to establish the effect outcome.

Use trace_import.import_page with the original versioned yuki.trace.export/1 result.
Import preserves the earlier of the original expiry and the configured retention
deadline measured from creation. The default retention is 14 days. Keep 30 if explicitly
configured. Apply forget events before importing or draining delayed diagnostics.
