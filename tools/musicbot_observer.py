"""Run report-only canaries and check their heartbeat from another host."""

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request


BOT = "discord-music-bot"
VERDICTS = {"pass", "youtube_rejected", "failed", "inconclusive", "docker_error"}
SMOKE = """from importlib.metadata import version
from pathlib import Path
import json
from tools import ytdlp_smoke
code = ytdlp_smoke.main()
data = json.loads(Path('/tmp/musicbot-smoke.json').read_text())
details = ' '.join(data['details'].values()).lower()
rejected = ('sign in to confirm' in details or 'http error 429' in details
            or 'http error 403' in details or 'http 403' in details
            or 'server returned 403' in details)
result = 'pass' if code == 0 else ('youtube_rejected' if rejected else (
    'failed' if code == 1 else 'inconclusive'))
print('OBSERVATION ' + json.dumps({'result': result, 'version': version('yt-dlp')}))
"""
ALERT = """import os, sys
from tools.notify_discord import send_via_bot
token, channel = os.getenv('DISCORD_TOKEN'), os.getenv('OPS_CHANNEL_ID')
if not token or not channel:
    sys.exit(2)
send_via_bot(token, sys.stdin.read(), channel_id=channel)
"""


def command(args, timeout=15, stdin=None):
    try:
        return subprocess.run(args, input=stdin, capture_output=True, text=True,
                              timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None


def load(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as stream:
        tmp = Path(stream.name)
        try:
            json.dump(data, stream)
            stream.close()
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)


def inspect_bot():
    result = command(["docker", "inspect", "--format",
                      "{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}} {{.Image}}",
                      BOT])
    if result and result.returncode == 0:
        state, health, image = result.stdout.strip().split()
        return ("healthy" if state == "running" and health == "healthy" else "unhealthy"), image
    if result and "No such object" in result.stderr:
        return "missing", None
    return "docker_error", None


def probe(image, slot):
    if not image:
        return {"result": "docker_error", "version": None}
    name = f"musicbot-observe-{slot}-{os.getpid()}"
    result = command([
        "docker", "run", "--rm", "--pull=never", "-i", "--name", name,
        "--cpus=1", "--memory=512m", "--cap-drop=ALL", "--security-opt=no-new-privileges",
        "--entrypoint", "python", "-e", "SMOKE_TOTAL_DEADLINE_SECONDS=90",
        "-e", "SMOKE_STREAM_DEADLINE_SECONDS=35", "-e", "SMOKE_SUMMARY_PATH=/tmp/musicbot-smoke.json",
        image, "-u", "-",
    ], timeout=105, stdin=SMOKE)
    if result is None:
        command(["docker", "rm", "-f", name])
    if result and result.returncode == 0:
        for line in reversed(result.stdout.splitlines()):
            if line.startswith("OBSERVATION "):
                return json.loads(line.removeprefix("OBSERVATION "))
    return {"result": "docker_error", "version": None}


def canary(root, candidate):
    _, image = inspect_bot()
    outcomes = {"running": probe(image, "running"), "candidate": probe(candidate, "candidate")}
    save(root / "canary.json", {"at": int(time.time()), **outcomes})
    verdicts = {slot: item["result"] for slot, item in outcomes.items()}
    alerted = load(root / "canary-alerted.json")
    if verdicts != alerted:
        if all(value == "pass" for value in verdicts.values()) and not alerted:
            save(root / "canary-alerted.json", verdicts)
        else:
            text = "Music bot mini canary | " + " | ".join(
                f"{slot} ({item['version'] or 'version unavailable'}) = {item['result']}"
                for slot, item in outcomes.items()
            )
            delivery = command(["docker", "exec", "-i", BOT, "python", "-c", ALERT], stdin=text)
            if delivery and delivery.returncode == 0:
                save(root / "canary-alerted.json", verdicts)
            else:
                print("canary alert delivery failed", file=sys.stderr)
    print(json.dumps(outcomes))


def heartbeat(root, ssh_config):
    status, _ = inspect_bot()
    local_canary = load(root / "canary.json")
    payload = {"health": status, "canary": local_canary}
    result = command(["ssh", "-F", ssh_config, "musicbot-observer"], stdin=json.dumps(payload))
    print(json.dumps({**payload, "delivered": bool(result and result.returncode == 0)}))
    return 0 if result and result.returncode == 0 else 1


def receive(root):
    payload = sys.stdin.buffer.read(4097)
    try:
        if len(payload) > 4096:
            return 2
        data = json.loads(payload)
        if data["health"] not in {"healthy", "unhealthy", "missing", "docker_error"}:
            return 2
        canary_data = data["canary"]
        if not isinstance(canary_data, dict):
            return 2
        if canary_data:
            now = int(time.time())
            if type(canary_data["at"]) is not int or not 0 < canary_data["at"] <= now + 120:
                return 2
            for slot in ("running", "candidate"):
                item = canary_data[slot]
                if item["result"] not in VERDICTS:
                    return 2
                if item["version"] is not None and (not isinstance(item["version"], str) or len(item["version"]) > 40):
                    return 2
    except (ValueError, TypeError, KeyError):
        return 2
    save(root / "heartbeat.json", {**data, "received_at": int(time.time())})
    return 0


def observed_status(data, now):
    if not data:
        return {"health": "not_seen", "canary": "not_run"}
    if now - data["received_at"] > 12 * 60:
        return {"health": "stale", "canary": "unknown"}
    local_canary = data["canary"]
    if not local_canary:
        verdict = "not_run"
    elif now - local_canary["at"] > 18 * 60 * 60:
        verdict = "stale"
    else:
        verdict = {slot: local_canary[slot]["result"] for slot in ("running", "candidate")}
    return {"health": data["health"], "canary": verdict}


_HEALTH_MESSAGES = {
    "stale": "mini의 상태 보고가 12분 넘게 끊겼습니다.",
    "not_seen": "mini의 상태 보고를 받지 못했습니다.",
    "missing": "mini에서 음악봇 컨테이너를 찾을 수 없습니다.",
    "unhealthy": "mini의 음악봇 컨테이너가 정상 상태가 아닙니다.",
    "docker_error": "mini에서 Docker 상태를 확인하지 못했습니다.",
    "canary_stale": "카나리 검사 결과가 18시간 넘게 갱신되지 않았습니다.",
    "canary_missing": "카나리 검사 결과를 받지 못했습니다.",
}


def incident(status):
    if status["health"] != "healthy":
        return status["health"]
    # Completed probe results already have a separate notifier on the mini.
    if status["canary"] == "stale":
        return "canary_stale"
    if status["canary"] == "not_run":
        return "canary_missing"
    return None


def deliver(webhook_file, text, *, silent=False):
    """Wait for a Discord message receipt. Never log the webhook URL."""
    try:
        webhook = Path(webhook_file).read_text().strip()
        if not webhook.startswith("https://discord.com/api/webhooks/"):
            raise ValueError("invalid Discord webhook")
        body = {"content": text, "allowed_mentions": {"parse": []}}
        if silent:
            body["flags"] = 4096
        request = urllib.request.Request(
            webhook + "?wait=true", data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json", "User-Agent": "MusicBotObserver/1.0"},
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            receipt = json.load(response)
            if response.status == 200 and isinstance(receipt, dict) and str(receipt.get("id", "")).isdigit():
                return receipt["id"]
    except urllib.error.HTTPError as error:
        print(f"Discord delivery failed (HTTP {error.code})", file=sys.stderr)
    except (OSError, ValueError) as error:
        print(f"Discord delivery failed ({type(error).__name__})", file=sys.stderr)
    return None


def check(root, webhook_file=None):
    status = observed_status(load(root / "heartbeat.json"), int(time.time()))
    if status != load(root / "observed.json"):
        level = "INFO" if status == {"health": "healthy", "canary": {"running": "pass", "candidate": "pass"}} else "WARNING"
        print(f"{level} {json.dumps(status)}")
        save(root / "observed.json", status)
    if webhook_file is None:
        return 0

    # An observed state is not a delivery receipt. Leave the previous
    # receipt intact on failure so the next timer invocation retries.
    receipt = root / "delivered.json"
    previous = load(receipt).get("incident")
    problem = incident(status)
    if previous == problem:
        return 0
    if problem:
        text = f"🔴 음악봇 장애 · Oracle 감시\n{_HEALTH_MESSAGES[problem]}"
    else:
        text = "🟢 음악봇 복구 · Oracle 감시\nmini의 상태 보고와 컨테이너 상태가 정상으로 돌아왔습니다."
    message_id = deliver(webhook_file, text)
    if not message_id:
        return 1
    save(receipt, {"incident": problem, "at": int(time.time()), "message_id": message_id})
    print("Discord delivery confirmed")
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, required=True)
    tasks = parser.add_subparsers(dest="action", required=True)
    tasks.add_parser("canary").add_argument("--candidate", required=True)
    tasks.add_parser("heartbeat").add_argument("--ssh-config", required=True)
    tasks.add_parser("receive")
    tasks.add_parser("check").add_argument("--webhook-file", type=Path)
    args = parser.parse_args()
    if args.action == "canary":
        return canary(args.state, args.candidate)
    if args.action == "heartbeat":
        return heartbeat(args.state, args.ssh_config)
    if args.action == "receive":
        return receive(args.state)
    return check(args.state, args.webhook_file)


if __name__ == "__main__":
    sys.exit(main())
