import asyncio
import json
from datetime import datetime, timezone
from types import SimpleNamespace

from telethon.errors import FloodWaitError

import standalone_telegram_digest as telegram


def test_fetch_uses_input_peers_and_isolates_channel_failures(monkeypatch, tmp_path):
    cached, cold, limited = object(), object(), object()
    lookups, history, full_lookups = [], [], []

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            pass

        async def is_user_authorized(self):
            return True

        async def get_entity(self, name):
            full_lookups.append(name)
            raise FloodWaitError(request=None, capture=43208)

        async def get_input_entity(self, name):
            lookups.append(name)
            if name == "missing":
                raise FloodWaitError(request=None, capture=43208)
            return {"cached": cached, "cold": cold, "limited": limited}[name]

        async def iter_messages(self, peer, *, limit):
            assert limit == telegram.POSTS_PER_CHANNEL * 5
            history.append(peer)
            if peer is limited:
                raise FloodWaitError(request=None, capture=60)
            yield SimpleNamespace(
                id=42, date=datetime.now(timezone.utc), message="A text post",
                views=0, forwards=0, reactions=None, photo=None, video=None,
                gif=None, voice=None, audio=None, document=None,
            )

    raw = tmp_path / "telegram_raw.json"
    monkeypatch.setattr(telegram, "RAW_JSON_PATH", raw)
    monkeypatch.setattr(telegram, "TelegramClient", lambda *_args, **_kwargs: Client())
    monkeypatch.delenv("TELEGRAM_PROXY", raising=False)
    asyncio.run(telegram.cmd_fetch({
        "api_id": 1, "api_hash": "test",
        "channels": ["https://t.me/Cached/4", "@Missing", "@Limited", "@Cold"],
    }))

    assert full_lookups == []
    assert lookups == ["cached", "missing", "limited", "cold"]
    assert history == [cached, limited, cold]
    posts = json.loads(raw.read_text())
    assert [(p["channel"], p["channel_title"], p["url"]) for p in posts] == [
        ("cached", "cached", "https://t.me/cached/42"),
        ("cold", "cold", "https://t.me/cold/42"),
    ]
