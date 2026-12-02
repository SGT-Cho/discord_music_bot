"""Run report-only canaries and check their heartbeat from another host."""

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time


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


def check(root):
    status = observed_status(load(root / "heartbeat.json"), int(time.time()))
    if status != load(root / "observed.json"):
        level = "INFO" if status == {"health": "healthy", "canary": {"running": "pass", "candidate": "pass"}} else "WARNING"
        print(f"{level} {json.dumps(status)}")
        save(root / "observed.json", status)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, required=True)
    tasks = parser.add_subparsers(dest="action", required=True)
    tasks.add_parser("canary").add_argument("--candidate", required=True)
    tasks.add_parser("heartbeat").add_argument("--ssh-config", required=True)
    tasks.add_parser("receive")
    tasks.add_parser("check")
    args = parser.parse_args()
    if args.action == "canary":
        return canary(args.state, args.candidate)
    if args.action == "heartbeat":
        return heartbeat(args.state, args.ssh_config)
    if args.action == "receive":
        return receive(args.state)
    return check(args.state)


if __name__ == "__main__":
    sys.exit(main())
