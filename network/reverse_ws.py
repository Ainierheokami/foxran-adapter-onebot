from __future__ import annotations

import hmac

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from starlette.websockets import WebSocketState

from app.logger import setup_logger
from app.adapters.onebot_v11.config import onebot_v11_config
from app.adapters.onebot_v11.handlers import dispatch_onebot_event
from app.adapters.onebot_v11.network.senders import log_action_response, parse_onebot_echo
from app.adapters.onebot_v11.store.action_tracker import onebot_action_tracker
from app.conversation.session import conversations


logger = setup_logger(__name__)
router = APIRouter()
_reverse_connections: dict[str, int] = {}
# Latest live reverse connection per account; replies go out through it.
_reverse_sockets: dict[str, WebSocket] = {}


def reverse_socket_for(account_id: str) -> WebSocket | None:
    return _reverse_sockets.get(account_id)


def reverse_connection_status() -> dict[str, int]:
    return dict(_reverse_connections)


async def close_reverse_sockets() -> int:
    """Drop every reverse connection so the OneBot side reconnects.

    A hot update re-imports this module with an empty registry while the old
    connections keep receiving through the old code, so replies would find no
    socket until a restart. Closing them makes the implementation reconnect to
    the freshly loaded handler.
    """
    sockets = list(_reverse_sockets.items())
    _reverse_sockets.clear()
    for account_id, websocket in sockets:
        try:
            await websocket.close(code=1012, reason="adapter reloading")
            logger.info("OneBot v11 反向 WS 已主动断开（适配器停用/重载）：account=%s", account_id)
        except Exception as e:
            logger.debug(f"关闭反向 WS 失败（可能已断开）: {e}")
    return len(sockets)


def _get_cookie_value(websocket: WebSocket, key: str) -> str:
    try:
        cookies = websocket.cookies
        if key in cookies:
            return cookies.get(key) or ""
    except Exception:
        pass
    raw = websocket.headers.get("cookie") or ""
    if not raw:
        return ""
    parts = [p.strip() for p in raw.split(";") if "=" in p]
    for part in parts:
        name, value = part.split("=", 1)
        if name.strip() == key:
            return value.strip()
    return ""


def _extract_token(websocket: WebSocket) -> str:
    auth = websocket.headers.get("authorization") or ""
    if auth.lower().startswith("bearer "):
        return auth.split(" ", 1)[1].strip()
    header_token = websocket.headers.get("x-access-token")
    if header_token:
        return header_token.strip()
    return _get_cookie_value(websocket, "access_token")


def _auth_ok(websocket: WebSocket, account_id: str) -> bool:
    cfg = onebot_v11_config.get_account(account_id, force_reload=True)
    expected = (cfg.get("access_token") or "").strip()
    if not expected:
        return False
    # 定长比较，不让响应时间泄露令牌前缀
    return hmac.compare_digest((_extract_token(websocket) or "").encode("utf-8"), expected.encode("utf-8"))


async def _onebot_v11_reverse_ws(websocket: WebSocket, account_id: str):
    await websocket.accept()

    cfg = onebot_v11_config.get_account(account_id, force_reload=True)
    if not cfg:
        await websocket.send_json({"error": "unknown account"})
        await websocket.close()
        return
    mode = str(cfg.get("connection_mode", "forward")).strip().lower()
    enabled = bool(cfg.get("enabled", False))
    if not enabled or mode not in ("reverse", "both"):
        logger.warning(
            "OneBot 反向 WS 拒绝：enabled=%s, connection_mode=%s",
            enabled,
            mode,
        )
        await websocket.send_json({"error": "reverse mode disabled"})
        await websocket.close()
        return

    if not _auth_ok(websocket, account_id):
        logger.warning("OneBot 反向 WS 拒绝：鉴权失败")
        await websocket.send_json({"error": "unauthorized"})
        await websocket.close()
        return

    logger.info("OneBot v11 反向 WS 已连接：account=%s", account_id)
    _reverse_connections[account_id] = _reverse_connections.get(account_id, 0) + 1
    _reverse_sockets[account_id] = websocket

    try:
        while True:
            try:
                data = await websocket.receive_json()
            except WebSocketDisconnect:
                logger.info("OneBot v11 反向 WS 客户端主动断开：account=%s", account_id)
                break
            except Exception as e:
                if (
                    websocket.client_state != WebSocketState.CONNECTED
                    or websocket.application_state != WebSocketState.CONNECTED
                ):
                    break
                logger.warning(f"反向 WS 接收异常: {e}", exc_info=True)
                continue

            if not isinstance(data, dict):
                continue

            if "post_type" in data:
                await dispatch_onebot_event(data, account_id=account_id)
                continue

            if "status" in data and "echo" in data:
                log_action_response(data)
                onebot_action_tracker.resolve(data.get("echo"), data)
                session_id, outgoing_message_id = parse_onebot_echo(data.get("echo"))
                platform_message_id = None
                data_block = data.get("data")
                if isinstance(data_block, dict):
                    platform_message_id = data_block.get("message_id")
                if session_id and outgoing_message_id and platform_message_id is not None:
                    session_ctx = conversations.get(session_id)
                    if session_ctx:
                        session_ctx.log.record_platform_id(outgoing_message_id, platform_message_id)

    finally:
        if _reverse_sockets.get(account_id) is websocket:
            _reverse_sockets.pop(account_id, None)
        remaining = _reverse_connections.get(account_id, 1) - 1
        if remaining > 0:
            _reverse_connections[account_id] = remaining
        else:
            _reverse_connections.pop(account_id, None)
        logger.info("OneBot v11 反向 WS 已断开：account=%s", account_id)


@router.websocket("/onebot/v11/ws")
async def onebot_v11_reverse_ws(websocket: WebSocket):
    """Legacy reverse endpoint for the default account."""
    await _onebot_v11_reverse_ws(websocket, "default")


@router.websocket("/onebot/v11/ws/{account_id}")
async def onebot_v11_reverse_ws_account(websocket: WebSocket, account_id: str):
    await _onebot_v11_reverse_ws(websocket, account_id)

