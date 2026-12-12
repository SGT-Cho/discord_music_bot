from unittest.mock import Mock

from tools import musicbot_observer as observer
from tools.musicbot_observer import observed_status


NOW = 100_000
CANARY = {"running": {"result": "pass"}, "candidate": {"result": "youtube_rejected"}}


def test_healthy_bot_retains_candidate_failure():
    heartbeat = {"received_at": NOW, "health": "healthy", "canary": {"at": NOW - 60, **CANARY}}
    assert observed_status(heartbeat, NOW) == {
        "health": "healthy", "canary": {"running": "pass", "candidate": "youtube_rejected"},
    }


def test_fresh_heartbeat_does_not_reuse_stale_canary():
    heartbeat = {"received_at": NOW, "health": "healthy", "canary": {"at": NOW - 65_000, **CANARY}}
    assert observed_status(heartbeat, NOW) == {"health": "healthy", "canary": "stale"}


def test_old_heartbeat_cannot_report_healthy():
    heartbeat = {"received_at": NOW - 721, "health": "healthy", "canary": {"at": NOW - 800, **CANARY}}
    assert observed_status(heartbeat, NOW) == {"health": "stale", "canary": "unknown"}


def test_oracle_alert_retries_deduplicates_and_recovers(tmp_path, monkeypatch):
    monkeypatch.setattr(observer.time, "time", lambda: NOW)
    deliver = Mock(side_effect=[None, "111", "222"])
    monkeypatch.setattr(observer, "deliver", deliver)
    pulse = {"received_at": NOW, "health": "healthy", "canary": {"at": NOW, **CANARY}}
    observer.save(tmp_path / "heartbeat.json", pulse)
    assert observer.check(tmp_path, "webhook") == 0
    deliver.assert_not_called()
    observer.save(tmp_path / "heartbeat.json", {**pulse, "received_at": NOW - 800})
    assert observer.check(tmp_path, "webhook") == 1
    assert not (tmp_path / "delivered.json").exists()
    assert observer.check(tmp_path, "webhook") == 0
    assert observer.check(tmp_path, "webhook") == 0
    assert deliver.call_count == 2
    assert "12분" in deliver.call_args.args[1]
    observer.save(tmp_path / "heartbeat.json", pulse)
    assert observer.check(tmp_path, "webhook") == 0
    assert observer.check(tmp_path, "webhook") == 0
    assert deliver.call_count == 3
    assert "복구" in deliver.call_args.args[1]
    assert observer.load(tmp_path / "delivered.json")["message_id"] == "222"


def test_oracle_distinguishes_canary_and_container_outages():
    assert observer.incident({"health": "healthy", "canary": "stale"}) == "canary_stale"
    assert observer.incident({"health": "docker_error", "canary": "stale"}) == "docker_error"


def test_failed_webhook_does_not_disclose_secret(tmp_path, monkeypatch, capsys):
    secret = tmp_path / "secret"
    secret.write_text("https://discord.com/api/webhooks/123/SENSITIVE")
    monkeypatch.setattr(observer.urllib.request, "urlopen", Mock(side_effect=OSError(secret.read_text())))
    assert not observer.deliver(secret, "test")
    assert "SENSITIVE" not in capsys.readouterr().err
