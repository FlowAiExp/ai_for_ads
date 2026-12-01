"""Run the LibTV text-to-video route through the DSH video plugin.

LibTV provider entry: a prompt, a fixed project/model profile, and optional
existing canvas image/audio nodes. `prepare` is free; `submit` and `run` create
a paid LibTV task.
"""
from __future__ import annotations

import argparse
import json
import time
import uuid
from pathlib import Path

from dsh_web import DshWeb, DshError

ROOT = Path(__file__).resolve().parent.parent


def _config():
    value = json.loads((ROOT / "config" / "video_stage.json").read_text(encoding="utf-8"))
    libtv = value.get("libtv")
    if not isinstance(libtv, dict) or not libtv.get("projectId") or not libtv.get("model"):
        raise DshError("config/video_stage.json needs libtv.projectId and libtv.model")
    return libtv


def _client(args):
    url = args.url or "http://127.0.0.1:63646/"
    cookies = Path(args.cookies) if args.cookies else ROOT / ".local/dsh/cookies.txt"
    return DshWeb(url, cookies)


def _identity(args):
    run_id = args.run_id or "ads-" + uuid.uuid4().hex[:16]
    attempt_id = args.attempt_id or "step_final-libtv-" + time.strftime("%Y%m%d-%H%M%S")
    session_id = args.session_id or "libtv-cli"
    return {"runId": run_id, "attemptId": attempt_id, "sessionId": session_id}


def _show(value):
    print(json.dumps(value, ensure_ascii=False, indent=2), flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["health", "prepare", "submit", "status", "collect", "run"])
    parser.add_argument("--url", help="DSH Web URL (default http://127.0.0.1:63646/)")
    parser.add_argument("--cookies", help="DSH Web cookie file")
    parser.add_argument("--run-id", help="ads-<16 hex>; generated when omitted")
    parser.add_argument("--attempt-id", help="step_final-...; generated when omitted")
    parser.add_argument("--session-id", help="identity stored with the task; default libtv-cli")
    parser.add_argument("--prompt", default="测试片段：深灰色坐垫放在原木色休闲椅上，午后阳光从窗户照进客厅，镜头缓慢推近，真实家居广告质感。")
    parser.add_argument("--prompt-file", type=Path, help="Read the prompt from a UTF-8 file; overrides --prompt")
    parser.add_argument("--image-node", action="append", default=[], help="LibTV image node ID; repeat for each reference image")
    parser.add_argument("--audio-node", action="append", default=[], help="LibTV audio node ID; repeat for each reference audio")
    parser.add_argument("--intent", choices=["generate", "reference", "edit", "extend"], help="LibTV execution intent; defaults to reference when nodes are supplied")
    parser.add_argument("--duration", type=int, default=5)
    parser.add_argument("--ratio", default="16:9")
    parser.add_argument("--resolution", default="1080p", help="MAGI-2 is fixed to 1080p regardless of this value")
    parser.add_argument("--timeout", type=int, default=900, help="seconds for run polling")
    args = parser.parse_args(argv)
    config = _config()
    identity = _identity(args)
    client = _client(args)
    prompt = args.prompt_file.read_text(encoding="utf-8") if args.prompt_file else args.prompt
    intent = args.intent or ("reference" if args.image_node or args.audio_node else "generate")
    payload = {**identity, "prompt": prompt, "imageNodes": args.image_node, "audioNodes": args.audio_node,
               "intent": intent, "settings": {"duration": args.duration, "ratio": args.ratio, "resolution": args.resolution}}

    if args.command == "health":
        _show(client.rpc("libtv/health", {}, channel="ads-video"))
        return 0
    if args.command in {"prepare", "run"}:
        prepared = client.rpc("libtv/prepare", payload, channel="ads-video", timeout=120)
        _show(prepared)
        if args.command == "prepare":
            return 0
    if args.command in {"submit", "run"}:
        submitted = client.rpc("libtv/submit", identity, channel="ads-video", timeout=120)
        _show(submitted)
        if args.command == "submit":
            return 0
    if args.command in {"status", "run", "collect"}:
        deadline = time.monotonic() + args.timeout
        while True:
            current = client.rpc("libtv/status", identity, channel="ads-video", timeout=120)
            _show(current)
            if current.get("status") in {"succeeded", "failed", "cancelled", "expired"}:
                break
            if time.monotonic() >= deadline:
                raise DshError("LibTV task is still running; use status/collect with the same identity")
            time.sleep(10)
        if current.get("status") != "succeeded":
            return 1
        if args.command in {"collect", "run"}:
            collected = client.rpc("libtv/collect", identity, channel="ads-video", timeout=300)
            _show(collected)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
