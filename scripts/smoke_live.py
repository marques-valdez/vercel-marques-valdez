"""Live smoke test for a deployed Relay Studio URL.

Runs every starter playbook (and, optionally, free-typed prompts) against the chat
endpoint, and prints how long each turn took and how it ended. Standard library only.

    python scripts/smoke_live.py https://your-deployment.vercel.app --runs 5 --typed

Exit code is non-zero if any turn ends without an answer, so it can gate a demo.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request

PLAYBOOKS: tuple[tuple[str, str, str], ...] = (
    ("creative-404-guard", "Audit broken ad links & UTM tags", "fast"),
    ("cross-channel-roas", "Compare channel spend, pipeline & ROAS", "fast"),
    ("paid-social-reallocation", "Shift wasted social spend to top search", "reasoning"),
    ("daily-pacing-guardrail", "Daily pacing & broken-link check", "reasoning"),
)

TYPED_PROMPTS: tuple[tuple[str, str | None], ...] = (
    ("Which channel has the lowest ROAS, and what would you do about it?", None),
    ("Show me the campaigns with the worst return in Google Ads.", None),
    ("Propose a budget shift out of my weakest LinkedIn campaign.", None),
)


def run_turn(base_url: str, text: str, tier: str | None, playbook_id: str | None) -> dict:
    body = {
        "messages": [{"id": "u1", "role": "user", "parts": [{"type": "text", "text": text}]}],
        "twinMutations": [],
        "tierHint": tier,
        "playbookId": playbook_id,
    }
    request = urllib.request.Request(
        base_url.rstrip("/") + "/api/agent/chat",
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    started = time.monotonic()
    result = {
        "first_card_s": None,
        "first_text_s": None,
        "total_s": None,
        "text_chars": 0,
        "tool_outputs": 0,
        "error": None,
        "served_model": None,
        "summary_source": None,
        "failover": None,
        "done": False,
    }
    try:
        with urllib.request.urlopen(request, timeout=90) as response:
            for raw in response:
                line = raw.decode("utf-8", "replace").strip()
                if line == "data: [DONE]":
                    result["done"] = True
                    continue
                if not line.startswith("data: {"):
                    continue
                frame = json.loads(line[6:])
                kind = frame.get("type")
                now = round(time.monotonic() - started, 1)
                if kind == "tool-output-available":
                    result["tool_outputs"] += 1
                    result["first_card_s"] = result["first_card_s"] or now
                elif kind == "text-delta":
                    result["text_chars"] += len(frame.get("delta") or "")
                    result["first_text_s"] = result["first_text_s"] or now
                elif kind == "error":
                    result["error"] = str(frame.get("errorText"))[:200]
                elif kind == "data-telemetry":
                    data = frame.get("data") or {}
                    result["served_model"] = data.get("servedModel")
                    result["summary_source"] = data.get("summarySource")
                    result["failover"] = data.get("failover")
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        result["error"] = f"request failed: {exc}"[:200]
    result["total_s"] = round(time.monotonic() - started, 1)
    return result


def answered(result: dict) -> bool:
    return bool(result["done"]) and result["error"] is None and result["text_chars"] > 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("base_url")
    parser.add_argument("--runs", type=int, default=3, help="runs per playbook (default 3)")
    parser.add_argument("--typed", action="store_true", help="also run free-typed prompts once each")
    args = parser.parse_args()

    failures = 0
    print(f"{'turn':44} {'card':>6} {'text':>6} {'total':>6}  outcome")
    for playbook_id, title, tier in PLAYBOOKS:
        for _ in range(max(1, args.runs)):
            res = run_turn(args.base_url, title, tier, playbook_id)
            ok = answered(res)
            failures += 0 if ok else 1
            outcome = (
                f"ok · summary by {res['summary_source']} · {res['served_model']}"
                if ok
                else f"NO ANSWER · {res['error'] or 'empty or interrupted'}"
            )
            print(
                f"{('playbook ' + playbook_id)[:44]:44} {str(res['first_card_s']):>6} "
                f"{str(res['first_text_s']):>6} {res['total_s']:>6}  {outcome}"
            )
    if args.typed:
        for text, tier in TYPED_PROMPTS:
            res = run_turn(args.base_url, text, tier, None)
            ok = answered(res)
            failures += 0 if ok else 1
            outcome = (
                f"ok · {res['served_model']} · failover={res['failover']}"
                if ok
                else f"NO ANSWER · {res['error'] or 'empty or interrupted'}"
            )
            print(
                f"{('typed ' + text)[:44]:44} {str(res['first_card_s']):>6} "
                f"{str(res['first_text_s']):>6} {res['total_s']:>6}  {outcome}"
            )
    print(f"\n{failures} turn(s) without an answer.")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
