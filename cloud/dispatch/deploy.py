import argparse
import hashlib
import json
import os
import re
import secrets
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
EVENTS = ["issues", "pull_request", "issue_comment", "pull_request_review_comment"]
FIRE = re.compile(
    r"https://api\.anthropic\.com/v1/claude_code/routines/trig_[A-Za-z0-9_-]+/fire"
)


def command(*args, body=None, environment=None):
    result = subprocess.run(
        args,
        check=False,
        cwd=HERE,
        input=json.dumps(body) if body is not None else "",
        capture_output=True,
        text=True,
        env=environment,
        timeout=150,
    )
    if result.returncode:
        output = result.stdout + result.stderr
        codes = re.findall(r"(?:code: |HTTP )(\d+)", output)
        hints = [
            phrase
            for phrase in (
                "not signed in",
                "authorization",
                "not an item",
                "not found",
                "Forbidden",
                "not permitted",
                "not authorized",
                "Authentication error",
                "insufficient permissions",
                "failed to fetch",
                "already exists",
            )
            if phrase.lower() in output.lower()
        ]
        raise SystemExit(
            f"{args[0]} {args[1]} failed ({', '.join(codes + hints) or result.returncode})"
        )
    return result.stdout.strip()


def github(endpoint, method="GET", body=None):
    args = ["gh", "api", endpoint, "--method", method]
    if body is not None:
        args.extend(["--input", "-"])
    return json.loads(command(*args, body=body) or "null")


def cloudflare(token, endpoint):
    request = urllib.request.Request(
        "https://api.cloudflare.com/client/v4/" + endpoint,
        headers={
            "Authorization": "Bearer " + token,
            "User-Agent": "github-dispatch-deploy/1.0",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            data = json.load(response)
    except urllib.error.HTTPError as exc:
        raise SystemExit(
            f"Cloudflare {endpoint.split('/')[-1]} returned HTTP {exc.code}"
        ) from None
    if not data.get("success"):
        raise SystemExit("Cloudflare rejected the request")
    return data["result"]


def routine(item):
    result = json.loads(
        command(
            "op",
            "item",
            "get",
            item,
            "--vault",
            "Personal",
            "--format",
            "json",
            "--reveal",
        )
    )
    fields = {
        field["label"]: field.get("value", "").strip()
        for field in result["fields"]
        if field.get("value")
    }
    url = fields.get("fire_url", "")
    token = fields.get("token", "")
    if not FIRE.fullmatch(url) or not re.fullmatch(
        r"sk-ant-oat01-[A-Za-z0-9_-]+", token
    ):
        raise SystemExit("Check fire_url and token in the 1Password item")
    return {"FIRE_URL": url, "FIRE_TOKEN": token}


def verify_ping(hook_path):
    deliveries = github(hook_path + "/deliveries?per_page=100")
    ping = next((d for d in deliveries if d["event"] == "ping"), None)
    if not ping or ping["status_code"] != 200:
        raise SystemExit(
            "Check the signed ping before activation. Use --prepare to send another."
        )
    record = github(f"{hook_path}/deliveries/{ping['id']}")
    payload = record["response"]["payload"]
    if isinstance(payload, str):
        payload = json.loads(payload)
    if payload != {"state": "pong"}:
        raise SystemExit("Unexpected response to the signed GitHub ping")


def active_branches(repo):
    pulls = github(f"repos/{repo['full_name']}/pulls?state=open&per_page=100")
    branches = []
    for pull in pulls:
        head = pull["head"]
        match = re.fullmatch(r"claude/issue-([1-9]\d*)(?:-[1-9]\d*)?", head["ref"])
        if (
            match
            and (head.get("repo") or {}).get("id") == repo["id"]
            and pull["user"]["id"] == repo["owner"]["id"]
        ):
            branches.append([pull["number"], int(match[1]), head["ref"]])
    return json.dumps(branches, separators=(",", ":"))


def deploy(repo_name, item, prepare, code_only=False):
    if not re.fullmatch(r"[a-zA-Z0-9-]+/[a-zA-Z0-9_.-]+", repo_name):
        raise SystemExit("Expected owner/repository")
    repo = github(f"repos/{repo_name}")
    owner = repo["owner"]
    if (
        owner["type"] != "User"
        or owner["id"] != github("user")["id"]
        or not repo["permissions"]["admin"]
    ):
        raise SystemExit("Run as the repository owner")
    if (
        repo["archived"]
        or not repo["has_issues"]
        or repo["full_name"].lower() != repo_name.lower()
    ):
        raise SystemExit("Check the repository and enable issues")
    bindings = {} if prepare or code_only else routine(item or repo["name"] + "-claude")
    token = command("op", "read", "op://Personal/cloudflare manage workers/credential")
    accounts = cloudflare(token, "accounts")
    if len(accounts) != 1:
        raise SystemExit("Use a credential scoped to one Cloudflare account")
    account = accounts[0]["id"]
    prefix = f"accounts/{account}/workers/"
    subdomain = cloudflare(token, prefix + "subdomain")["subdomain"]
    if not re.fullmatch(r"[a-z0-9-]+", subdomain):
        raise SystemExit("Configure a workers.dev subdomain")
    key = hashlib.sha256(str(repo["id"]).encode()).hexdigest()[:12]
    name = "claude-dispatch-" + key
    url = f"https://{name}.{subdomain}.workers.dev/github"
    hook_path = f"repos/{repo_name}/hooks"
    existing = [
        h for h in github(hook_path + "?per_page=100") if h["config"].get("url") == url
    ]
    if len(existing) > 1:
        raise SystemExit("Multiple matching webhooks")
    hook = next(iter(existing), None)
    scripts = cloudflare(token, prefix + "scripts")
    present = any(s["id"] == name for s in scripts)
    if hook and (not present or (hook["active"] and prepare)):
        raise SystemExit("Existing webhook cannot be safely prepared")
    if not prepare and not hook:
        raise SystemExit("Run with --prepare first to register and verify the webhook")
    if hook and not hook["active"] and not prepare:
        verify_ping(f"{hook_path}/{hook['id']}")
    script_path = prefix + "scripts/" + name
    saved = {}
    if present:
        settings = cloudflare(token, script_path + "/settings")
        saved = {b["name"]: b.get("text") for b in settings["bindings"]}
        if saved.get("REPOSITORY_ID") != str(repo["id"]) or saved.get(
            "OWNER_ID"
        ) != str(owner["id"]):
            raise SystemExit("Existing Worker belongs to another deployment")
    if not hook:
        bindings["WEBHOOK_SECRET"] = secrets.token_hex(32)
    if code_only and (
        not hook
        or not hook["active"]
        or not {"FIRE_URL", "FIRE_TOKEN", "WEBHOOK_SECRET"}.issubset(saved)
    ):
        raise SystemExit(
            "Code-only deploy requires an active webhook and existing trigger credentials"
        )
    if not prepare and (not code_only or "INBOX_TOKEN" not in saved):
        key = command("op", "read", f"op://Personal/{repo['name']}-dispatch/password")
        if not re.fullmatch(r"[a-zA-Z0-9_-]{32,128}", key):
            raise SystemExit(
                "Expected a dedicated inbox credential with at least 32 characters"
            )
        bindings["INBOX_TOKEN"] = key
    since = saved.get("INBOX_SINCE") or str(int(time.time() * 1000))
    branches = active_branches(repo)
    with tempfile.TemporaryDirectory() as temp:
        env = {
            **os.environ,
            "CLOUDFLARE_API_TOKEN": token,
            "CLOUDFLARE_ACCOUNT_ID": account,
            "WRANGLER_LOG_PATH": str(Path(temp) / "wrangler.log"),
            "WRANGLER_LOG_SANITIZE": "true",
            "WRANGLER_SEND_METRICS": "false",
            "CI": "true",
        }
        command(
            "wrangler",
            "deploy",
            "--name",
            name,
            "--var",
            f"OWNER_ID:{owner['id']}",
            "--var",
            f"REPOSITORY_ID:{repo['id']}",
            "--var",
            f"INBOX_SINCE:{since}",
            "--var",
            f"OPEN_PULLS:{branches}",
            environment=env,
        )
        print(f"Deployed {name}", flush=True)
        if bindings:
            command(
                "wrangler",
                "secret",
                "bulk",
                "--name",
                name,
                body=bindings,
                environment=env,
            )
    names = {s["name"] for s in cloudflare(token, script_path + "/secrets")}
    expected = (
        {"WEBHOOK_SECRET"}
        if prepare
        else {"WEBHOOK_SECRET", "FIRE_TOKEN", "FIRE_URL", "INBOX_TOKEN"}
    )
    if not names.issuperset(expected):
        raise SystemExit("Incomplete Worker secrets")
    print("Worker secrets verified by name", flush=True)
    payload = {"active": not prepare, "events": EVENTS}
    if not hook:
        payload["name"] = "web"
        payload["config"] = {
            "url": url,
            "content_type": "json",
            "insecure_ssl": "0",
            "secret": bindings["WEBHOOK_SECRET"],
        }
        hook = github(hook_path, "POST", payload)
    else:
        hook = github(f"{hook_path}/{hook['id']}", "PATCH", payload)
    if hook["active"] == prepare or set(hook["events"]) != set(EVENTS):
        raise SystemExit("Unexpected webhook state")
    github(f"{hook_path}/{hook['id']}/pings", "POST")
    print(f"Webhook {hook['id']} active={hook['active']} for {repo['full_name']}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("repository")
    parser.add_argument("--item")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--prepare", action="store_true")
    mode.add_argument("--code-only", action="store_true")
    args = parser.parse_args()
    deploy(args.repository, args.item, args.prepare, args.code_only)
