"""ASGI endpoint adapter. The TLS terminator and the credential authority belong to the Host."""
import json


class Socket:
    def __init__(self, scope, receive, send):
        self.scope, self.receive, self.send = scope, receive, send
        self.closed = False

    async def accept(self):
        await self.send({"type": "websocket.accept"})

    async def close(self, code, reason=None):
        if not self.closed:
            self.closed = True
            await self.send({"type": "websocket.close", "code": code, "reason": reason or ""})

    async def send_json(self, obj):
        if self.closed:
            raise ConnectionError("device offline")
        await self.send({"type": "websocket.send", "text": json.dumps(obj, allow_nan=False)})

    async def receive_json(self):
        event = await self.receive()
        if event["type"] == "websocket.disconnect":
            self.closed = True
            raise EOFError
        text = event.get("text")
        if not isinstance(text, str) or len(text.encode()) > 1024 * 1024:
            raise ValueError("invalid_connector_message")
        try:
            return json.loads(text)
        except (ValueError, RecursionError):
            raise ValueError("invalid_connector_message") from None


class Routes:
    def __init__(self, devices):
        self.devices = devices

    async def __call__(self, scope, receive, send):
        if scope["type"] == "websocket":
            socket = Socket(scope, receive, send)
            if (await receive())["type"] != "websocket.connect":
                return
            if scope["path"] != "/agents/v1/connect":
                await socket.close(1008)
                return
            try:
                await self.devices.serve(socket)
            except EOFError:
                return
            return
        if scope["type"] != "http":
            raise ValueError("expected an HTTP or WebSocket scope")
        if scope["path"] != "/agents/v1/devices" or scope["method"] != "GET":
            code, body = 404, {}
        else:
            actor = await self.devices.authority.person(scope)
            code, body = (200, self.devices.catalog(actor)) if actor else (401, {})
        await send({"type": "http.response.start", "status": code,
                    "headers": [(b"content-type", b"application/json"), (b"cache-control", b"no-store")]})
        await send({"type": "http.response.body", "body": json.dumps(body).encode()})
