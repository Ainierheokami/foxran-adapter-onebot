import asyncio

from starlette.websockets import WebSocketState

from app.adapters.onebot_v11.network import reverse_ws


class _FakeSocket:
    def __init__(self):
        self.closed_with = None
        self.client_state = WebSocketState.CONNECTED
        self.application_state = WebSocketState.CONNECTED

    async def close(self, code=1000, reason=None):
        self.closed_with = code
        self.application_state = WebSocketState.DISCONNECTED


def test_close_reverse_sockets_drops_live_connections():
    sock = _FakeSocket()
    reverse_ws._reverse_sockets["acc"] = sock
    try:
        closed = asyncio.run(reverse_ws.close_reverse_sockets())
    finally:
        reverse_ws._reverse_sockets.pop("acc", None)
    assert closed == 1
    assert sock.closed_with == 1012
    assert reverse_ws.reverse_socket_for("acc") is None


def test_disable_closes_reverse_sockets(monkeypatch):
    import app.adapters.onebot_v11 as pkg
    from app.adapters.onebot_v11.network.client import onebot_v11_client

    async def _noop():
        return None

    monkeypatch.setattr(onebot_v11_client, "stop", _noop)
    sock = _FakeSocket()
    reverse_ws._reverse_sockets["acc"] = sock
    try:
        asyncio.run(pkg.disable())
    finally:
        reverse_ws._reverse_sockets.pop("acc", None)
    assert sock.closed_with == 1012
