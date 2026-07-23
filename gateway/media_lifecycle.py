"""Durable receipts for local Hermes output delivered to messaging platforms."""

from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from hermes_constants import get_default_hermes_root, get_hermes_home


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _output_owner(path: Path) -> Path | None:
    resolved = path.resolve()
    homes = {get_hermes_home().resolve(), get_default_hermes_root().resolve()}
    default = get_default_hermes_root().resolve()
    profiles = default / "profiles"
    if profiles.is_dir():
        homes.update(item.resolve() for item in profiles.iterdir() if item.is_dir())
    for home in homes:
        try:
            resolved.relative_to(home / "out")
            return home
        except ValueError:
            continue
    return None


def record_media_delivery(
    *,
    platform: str,
    chat_id: str,
    message_id: str | None,
    file_path: str,
    media_kind: str,
) -> Path | None:
    """Record a successful local `out/` upload without retaining chat identifiers."""
    try:
        path = Path(file_path).expanduser().resolve()
        home = _output_owner(path)
        if home is None or not path.is_file():
            return None
        sent_at = datetime.now(timezone.utc)
        content_hash = _sha256(path)
        chat_hash = hashlib.sha256(str(chat_id).encode()).hexdigest()[:16]
        identity = hashlib.sha256(
            f"{platform}\0{chat_hash}\0{message_id or ''}\0{path}\0{content_hash}".encode()
        ).hexdigest()[:24]
        receipt = {
            "schema": "hermes.media-delivery/v1",
            "success": True,
            "platform": platform,
            "chat_hash": chat_hash,
            "message_id": str(message_id) if message_id is not None else None,
            "media_kind": media_kind,
            "file_path": str(path),
            "file_name": path.name,
            "bytes": path.stat().st_size,
            "sha256": content_hash,
            "sent_at": sent_at.isoformat(),
        }
        target = home / "state/media-delivery-receipts/pending" / f"{sent_at:%Y%m%dT%H%M%S%fZ}-{identity}.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_name(f".{target.name}.{os.getpid()}.tmp")
        temporary.write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(temporary, target)
        return target
    except (OSError, RuntimeError, ValueError):
        return None


def record_send_result(
    result: Any,
    *,
    platform: str,
    chat_id: str,
    file_path: str,
    media_kind: str,
) -> Any:
    """Record successful adapter sends and return the original result unchanged."""
    if getattr(result, "success", False):
        record_media_delivery(
            platform=platform,
            chat_id=chat_id,
            message_id=getattr(result, "message_id", None),
            file_path=file_path,
            media_kind=media_kind,
        )
    return result
