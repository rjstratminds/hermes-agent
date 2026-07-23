from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import gateway.media_lifecycle as lifecycle


def test_records_only_successful_files_under_out(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    output = home / "out" / "job" / "final.pdf"
    output.parent.mkdir(parents=True)
    output.write_bytes(b"final")
    outside = tmp_path / "source.pdf"
    outside.write_bytes(b"source")
    monkeypatch.setattr(lifecycle, "get_hermes_home", lambda: home)
    monkeypatch.setattr(lifecycle, "get_default_hermes_root", lambda: home)

    success = SimpleNamespace(success=True, message_id="42")
    failure = SimpleNamespace(success=False, message_id=None)
    assert lifecycle.record_send_result(
        success, platform="telegram", chat_id="private", file_path=str(output), media_kind="document"
    ) is success
    lifecycle.record_send_result(
        failure, platform="telegram", chat_id="private", file_path=str(output), media_kind="document"
    )
    lifecycle.record_send_result(
        success, platform="telegram", chat_id="private", file_path=str(outside), media_kind="document"
    )

    receipts = list((home / "state/media-delivery-receipts/pending").glob("*.json"))
    assert len(receipts) == 1
    receipt = json.loads(receipts[0].read_text())
    assert receipt["file_path"] == str(output.resolve())
    assert receipt["message_id"] == "42"
    assert receipt["sha256"] == lifecycle._sha256(output)
    assert "private" not in receipts[0].read_text()
