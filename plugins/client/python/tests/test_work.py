import hashlib
import json

import httpx
import pytest

from yuki.client_sdk import ClientProblem, Outbox, PersonalClient


async def test_cross_entry_input_move_and_cancel_keep_distinct_contracts(tmp_path):
    calls = []
    receipts = {}

    def respond(request):
        path = request.url.path
        assert request.headers["x-yuki-entry"] == "original"
        if path.endswith("/me"):
            data = dict(request_person_id="person", binding_id="original", conversation_id="c")
        elif request.method == "POST":
            action = path.split("/")[-1]
            body = json.loads(request.content)
            request_id = body.pop("request_id")
            calls.append((action, body))
            kind = {"inputs": "client.work_input", "move": "client.work_move", "cancel": "client.work_cancel"}[action]
            encoded = json.dumps([kind, "w", body], sort_keys=True, separators=(",", ":")).encode()
            data = {"source": "qq", "result_delivery": "original"}
            receipts[request_id] = dict(found=True, operation_kind=kind, target="w", result=data,
                                        payload_hash=hashlib.sha256(encoded).hexdigest())
            if action == "move":
                raise httpx.ReadError("ack lost")
        elif "/requests/" in path:
            data = receipts[path.split("/")[-1]]
        else:
            assert path.endswith("/works/w")
            data = dict(state="completed")
        return httpx.Response(200, json={"data": data})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        def device(name):
            return PersonalClient("https://client.invalid", name, Outbox(tmp_path / "state"), http=http,
                                  entry_binding_id="original")

        client = device("one")
        message = await client.prepare_input("w", " 追加 ")
        assert (await client.submit(message))["state"] == "accepted"
        assert (await device("two").resolve(message))["state"] == "result"
        for previous in (None, "move-1"):
            move = await client.prepare_move("w", "new", previous)
            with pytest.raises(httpx.TransportError):
                await client.submit(move)
            assert (await device("two").submit(move))["result"]["source"] == "qq"
        stop = await client.prepare_cancel("w", 5)
        assert (await client.submit(stop))["state"] == "result"
        assert calls == [("inputs", {"text": "追加"}), ("move", dict(conversation_id="new", previous_id=None)),
                         ("move", dict(conversation_id="new", previous_id="move-1")),
                         ("cancel", {"expected_revision": 5})]
