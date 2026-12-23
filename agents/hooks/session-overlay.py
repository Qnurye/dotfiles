import json
import os
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from newest_model import newest

OFFERS = Path.home() / ".lody" / "agent-configs"
NEWEST_CELL = re.compile(r"(`([0-9a-f-]{36})` \| )newest `([^`]+)`")
OVERLAY = Path(__file__).resolve().parents[1] / "overlays" / "lody.md"
VALID_HARNESSES = frozenset({"claude", "codex", "antigravity"})
SKIP_SOURCES = frozenset({"resume"})
FALLBACK = (
    "overlay-hook: fallback\n"
    f"The runtime delegation overlay at {OVERLAY} could not be read. "
    "Say so once and still hold these: panels and isolated or multi-turn writers "
    "run as Lody sessions, never `claude -p` via Bash; wait on delivered results "
    "instead of polling; long non-agent commands use lody_automation run."
)


def is_eligible(harness, env):
    if harness not in VALID_HARNESSES:
        return False
    if not (env.get("LODY_SESSION_ID") or "").strip():
        return False
    if (env.get("LODY_PARENT_SESSION_ID") or "").strip():
        return False
    if (env.get("LODY_OPENED_BY_SESSION_ID") or "").strip():
        return False
    return True


def event_matches(harness, event):
    if harness == "antigravity":
        return bool(str(event.get("conversationId") or "").strip())
    name = event.get("hook_event_name")
    if name and name != "SessionStart":
        return False
    return event.get("source") not in SKIP_SOURCES


def offered_models(offers=OFFERS):
    return {
        row["key"][1]: [model["modelId"] for model in row["value"]["models"]]
        for path in offers.glob("*.json")
        for row in json.loads(path.read_text(encoding="utf-8"))["rows"]
        if row["key"][0] == "acpCapability"
    }


def name_newest_models(body):
    try:
        offered = offered_models()
    except (OSError, ValueError, LookupError, TypeError) as exc:
        print(f"session-overlay: failed to read offered models: {exc}", file=sys.stderr)
        return body

    def cell(match):
        model = newest(offered.get(match[2], []), match[3])
        return f"{match[1]}`{model}`" if model else match[0]

    return NEWEST_CELL.sub(cell, body)


def load_context(overlay_path=OVERLAY):
    try:
        body = overlay_path.read_text(encoding="utf-8").strip()
        if not body:
            raise OSError("empty overlay")
    except (OSError, UnicodeDecodeError) as exc:
        print(f"session-overlay: failed to read {overlay_path}: {exc}", file=sys.stderr)
        return FALLBACK
    return (
        "overlay-hook: active\n"
        f"Runtime delegation rules from {overlay_path}, loaded at session start. "
        f"Apply them above pstack defaults. Do not read the file again.\n\n{name_newest_models(body)}"
    )


def handle(harness, event, env=None, overlay_path=OVERLAY):
    env = os.environ if env is None else env
    if not isinstance(event, dict):
        return {}
    if not is_eligible(harness, env):
        return {}
    if not event_matches(harness, event):
        return {}
    text = load_context(overlay_path)
    if harness == "antigravity":
        return {"injectSteps": [{"systemMessage": {"systemMessage": text}}]}
    return {
        "hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "additionalContext": text,
        }
    }


def main():
    try:
        harness = sys.argv[1] if len(sys.argv) > 1 else ""
        raw = sys.stdin.read()
        if not raw.strip():
            print("{}")
            return
        event = json.loads(raw)
        print(json.dumps(handle(harness, event)))
    except Exception:
        print("{}")


if __name__ == "__main__":
    main()
