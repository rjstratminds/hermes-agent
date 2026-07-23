from gateway.run import _resolve_workspace_route
from gateway.session import SessionSource
from gateway.config import Platform


def _source(platform: Platform, chat_type: str, chat_id: str, *, user_id: str | None = None, thread_id: str | None = None):
    return SessionSource(
        platform=platform,
        chat_id=chat_id,
        chat_type=chat_type,
        user_id=user_id,
        thread_id=thread_id,
    )


def test_resolve_workspace_route_for_telegram_dm_binding():
    cfg = {
        "routing": {
            "bindings": [
                {
                    "agentId": "rj-dm",
                    "workspace": "/home/rj/workspace/rj-dm",
                    "match": {
                        "channel": "telegram",
                        "peer": {"kind": "dm", "id": "1643294159"},
                    },
                }
            ]
        }
    }
    source = _source(Platform.TELEGRAM, "dm", "1643294159", user_id="1643294159")
    route = _resolve_workspace_route(source, cfg)
    assert route == {"name": "rj-dm", "cwd": "/home/rj/workspace/rj-dm"}


def test_resolve_workspace_route_for_telegram_topic_binding():
    cfg = {
        "routing": {
            "bindings": [
                {
                    "agentId": "eve-x-rj",
                    "workspace": "/home/rj/workspace/eve-x-rj",
                    "match": {
                        "channel": "telegram",
                        "peer": {"kind": "group", "id": "-1003726678397:topic:1888"},
                    },
                }
            ]
        }
    }
    source = _source(
        Platform.TELEGRAM,
        "group",
        "-1003726678397",
        user_id="1643294159",
        thread_id="1888",
    )
    route = _resolve_workspace_route(source, cfg)
    assert route == {"name": "eve-x-rj", "cwd": "/home/rj/workspace/eve-x-rj"}
