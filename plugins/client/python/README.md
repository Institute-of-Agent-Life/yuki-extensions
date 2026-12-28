# Client 21 and ACP A

Use Python 3.12 and install `requirements-linux-amd64.txt` with `uv pip install --require-hashes`.
Run `python -m yuki client --help` or `python -m yuki acp --help` in this directory.
The personal client uses the HTTP API. Each server and entry needs a separate local
outbox. The ACP adapter maintains distinct conversation outboxes. Device credentials
come from the selected environment variable. The outbox contains private draft text.

Source is Yuki 704dd0bb48d25cd2997aa7cb1deb61aa456221d8. The local entry point
uses the byte-identical public EXT-078 contract for offline export. The outbox
reserves a draft atomically before sending it. After a missing acknowledgement,
the original UUID is looked up. An absent receipt keeps the operation unresolved.
Neither a reconnect nor another device can authorize a replacement submission.
