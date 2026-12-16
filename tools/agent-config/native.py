"""Public, non-secret fields that can be promoted from a local config into dotfiles."""

import json
import re
import subprocess
import tomllib

# Only these user preferences are exported. Tokens, OAuth and MCP environment
# variables live in the same native files and must never enter the web editor.
PREFERENCES = {
    "Codex": (
        ".codex/config.toml",
        {
            "model": str,
            "model_reasoning_effort": str,
            "personality": str,
            "service_tier": str,
            "approval_policy": str,
            "mcp_oauth_credentials_store": str,
            "features.memories": bool,
            "features.chronicle": bool,
        },
    ),
    "Grok": (
        ".grok/config.toml",
        {
            "models.default": str,
            "models.default_reasoning_effort": str,
            "ui.yolo": bool,
            "ui.compact_mode": bool,
            "ui.max_thoughts_width": int,
            "cli.auto_update": bool,
        },
    ),
}

HEADER = re.compile(r"(?m)^[ \t]*(\[\[?)[ \t]*([^\[\]\n]+?)[ \t]*\]\]?[ \t]*(?:#[^\n]*)?$")


def split(key):
    table, _, name = key.rpartition(".")
    return table, name


def descend(tree, table, create=False):
    for part in filter(None, table.split(".")):
        tree = tree.setdefault(part, {}) if create else tree.get(part)
        if not isinstance(tree, dict):
            return None
    return tree


def section(text, table):
    headers = list(HEADER.finditer(text))
    if not table:
        return 0, headers[0].start() if headers else len(text)
    for i, header in enumerate(headers):
        if header[1] == "[" and header[2] == table:
            return header.end(), headers[i + 1].start() if i + 1 < len(headers) else len(text)
    return None


def preferences(home, client):
    rel, fields = PREFERENCES[client]
    path = home / rel
    cfg = tomllib.loads(path.read_text()) if path.exists() else {}
    values = {}
    for key in fields:
        table, name = split(key)
        node = descend(cfg, table)
        if node is not None and name in node:
            values[key] = node[name]
    return values


def update_native(home, client, values):
    rel, fields = PREFERENCES[client]
    if not isinstance(values, dict) or not all(
        key in fields
        and type(value) is fields[key]
        and (type(value) is not str or value.strip())
        for key, value in values.items()
    ):
        raise ValueError(
            "未知字段、类型不符或空值。允许的字段："
            + ", ".join(f"{key} ({kind.__name__})" for key, kind in fields.items())
        )
    path = home / rel
    text = path.read_text() if path.exists() else ""
    expected = tomllib.loads(text)
    tables = {}
    for key in fields:
        table, name = split(key)
        tables.setdefault(table, []).append(name)
        node = descend(expected, table)
        if node is not None:
            node.pop(name, None)
        if key in values:
            descend(expected, table, create=True)[name] = values[key]
    for table, names in tables.items():
        lines = "".join(
            f"{name} = {json.dumps(values[key], ensure_ascii=False)}\n"
            for name in names
            if (key := f"{table}.{name}" if table else name) in values
        )
        span = section(text, table)
        if span is None:
            if lines:
                text = (text.rstrip("\n") + "\n\n" if text.strip() else "") + f"[{table}]\n" + lines
            continue
        start, end = span
        body = text[start:end]
        for name in names:
            body = re.sub(r"(?m)^[ \t]*" + re.escape(name) + r"[ \t]*=[^\n]*\n?", "", body)
        body = ("\n" if table else "") + lines + body.lstrip("\n")
        if body.strip() and end < len(text) and not body.endswith("\n\n"):
            body = body.rstrip("\n") + "\n\n"
        text = text[:start] + body + text[end:]
    if tomllib.loads(text) != expected:
        raise ValueError("当前 TOML 布局无法安全更新")
    return path, text


def plugins(home, client):
    if client == "Claude Code":
        rows = json.loads(
            subprocess.check_output(
                ["claude", "plugin", "list", "--json"],
                cwd=home,
                timeout=15,
                stderr=subprocess.DEVNULL,
            )
        )
        return [
            {key: row[key] for key in ("id", "enabled", "scope") if key in row}
            for row in rows
            if row.get("scope") in {"user", "managed"} and not row.get("projectPath")
        ]
    if client == "Codex":
        cfg = tomllib.loads((home / ".codex/config.toml").read_text())
        return {name: v.get("enabled") for name, v in cfg.get("plugins", {}).items()}
    if client == "Antigravity":
        return json.loads((home / ".gemini/config/config.json").read_text()).get(
            "plugins", {}
        )
    if client == "Grok":
        data = json.loads(
            subprocess.check_output(
                ["grok", "inspect", "--json"],
                cwd=home,
                timeout=8,
                stderr=subprocess.DEVNULL,
            )
        )
        return {
            p["name"]: p.get("enabled")
            for p in data.get("plugins", [])
            if p.get("scope") == "user"
        }
    if client == "DeepSeek":
        return {
            p.parent.name: json.loads(p.read_text())
            .get("dsh", {})
            .get("profile", {})
            .get("bundles", [])
            for p in (home / ".dsh/profiles").glob("*/package.json")
        }
    return {}


def apply_preferences(repo, home):
    from catalog import atomic

    for client in PREFERENCES:
        source = repo / f"agents/preferences/{client.lower()}.json"
        if source.exists():
            values = json.loads(source.read_text())
            if preferences(home, client) != values:
                path, text = update_native(home, client, values)
                atomic(path, text)
