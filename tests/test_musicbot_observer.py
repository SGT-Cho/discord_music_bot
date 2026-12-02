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
