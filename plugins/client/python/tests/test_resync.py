import httpx
import pytest

from yuki.client_sdk import ClientProblem, Outbox, PersonalClient


async def test_sse_reconnect_invalidates_stale_prefix_and_reads_entire_page(tmp_path):
    streams = []
    reads = []

    def respond(request):
        path = request.url.path
        if path.endswith("/me"):
            result = dict(binding_id="app", request_person_id="p", conversation_id="c")
        elif path.endswith("/stream"):
            streams.append(request.headers["last-event-id"])
            if len(streams) == 3:
                return httpx.Response(401, json={"problem": {"code": "unauthenticated"}})
            return httpx.Response(200, text=f'id: {len(streams)}\nevent: sync\ndata: {{"body":"untrusted"}}\n\n')
        elif path.endswith("/home"):
            result = {"main": dict(conversation_id="c", generation=1, revision=1, binding_id="app",
                                   status="active", latest_event_id=2), "entries": []}
        else:
            assert path.endswith("/c/events")
            after = int(request.url.params["after"])
            reads.append(after)
            generation = 1 if len(reads) == 1 else 2
            result = dict(items=[dict(event_id=after + 1, generation=generation)], generation=generation,
                          revision=1, latest_event_id=2, next_after=after + 1, has_more=after == 0)
        return httpx.Response(200, json={"data": result})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = PersonalClient("https://example.invalid", "local", Outbox(tmp_path / "db"), http=http)
        watch = client.watch(reconnect_delay=0)
        for _ in range(2):
            home = await anext(watch)
            assert "body" not in home
            assert client.events["c"] == [dict(event_id=i, generation=2) for i in [1, 2]]
        with pytest.raises(ClientProblem, match="unauthenticated"):
            await anext(watch)
        assert streams == ["", "1", "2"] and reads == [0, 1, 0, 1, 0, 1]
