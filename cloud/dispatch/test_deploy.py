import json
import unittest
from unittest.mock import patch

import deploy

OWNER = {"type": "User", "id": 71}
REPO = {
    "id": 13,
    "owner": OWNER,
    "permissions": {"admin": True},
    "name": "demo",
    "full_name": "example/demo",
    "archived": False,
    "has_issues": True,
}


class DeployTest(unittest.TestCase):
    def setUp(self):
        self.hook = None
        self.uploads = []
        self.bindings = set()
        self.credential = "sample" * 8
        self.config = {
            "fire_url": "https://api.anthropic.com/v1/claude_code/routines/trig_sample/fire",
            "token": "sk-ant-oat01-" + self.credential,
        }
        self.command = self.enterContext(
            patch.object(deploy, "command", self.run_command)
        )
        self.ping = {"event": "ping", "id": 87, "status_code": 200}
        self.response = {"state": "pong"}
        self.enterContext(patch.object(deploy, "cloudflare", self.cloudflare))
        self.enterContext(patch.object(deploy, "github", self.github))
        self.enterContext(patch("builtins.print"))

    def run_command(self, *args, body=None, environment=None):
        self.assertNotIn(self.credential, " ".join(args))
        if args[:2] == ("op", "read"):
            if args[2].endswith("-dispatch/password"):
                return "x" * 48
            return "example-credential"
        if args[:2] == ("op", "item"):
            return json.dumps(
                {"fields": [{"label": k, "value": v} for k, v in self.config.items()]}
            )
        self.assertEqual(environment["CLOUDFLARE_API_TOKEN"], "example-credential")
        if args[:3] == ("wrangler", "secret", "bulk"):
            self.uploads.append(body)
            self.bindings.update(body)
        else:
            self.assertEqual(args[:2], ("wrangler", "deploy"))
            self.assertIn('OPEN_PULLS:[[5,2,"claude/issue-2"]]', args)
            self.name = args[args.index("--name") + 1]

    def cloudflare(self, _, endpoint):
        if endpoint == "accounts":
            return [{"id": "account"}]
        if endpoint.endswith("/subdomain"):
            return {"subdomain": "demo"}
        if endpoint.endswith("/scripts"):
            return [{"id": self.name}] if self.hook else []
        if endpoint.endswith("/settings"):
            return {
                "bindings": [
                    {"name": "REPOSITORY_ID", "text": "13"},
                    {"name": "OWNER_ID", "text": "71"},
                    *[{"name": key} for key in self.bindings],
                ]
            }
        if endpoint.endswith("/secrets"):
            return [{"name": key} for key in self.bindings]
        self.fail(endpoint)

    def github(self, path, method="GET", body=None):
        self.assertNotIn(self.credential, json.dumps(body))
        if path == "user":
            return OWNER
        if path == "repos/example/demo":
            return REPO
        if path.endswith("/pulls?state=open&per_page=100"):
            return [
                {
                    "number": 5,
                    "head": {"ref": "claude/issue-2", "repo": REPO},
                    "user": OWNER,
                },
                {
                    "number": 6,
                    "head": {"ref": "claude/issue-3", "repo": {"id": 44}},
                    "user": OWNER,
                },
                {
                    "number": 7,
                    "head": {"ref": "unrelated", "repo": REPO},
                    "user": OWNER,
                },
            ]
        if path.endswith("/hooks?per_page=100"):
            return [self.hook] if self.hook else []
        if path.endswith("/pings"):
            return None
        if path.endswith("/deliveries?per_page=100"):
            return [self.ping]
        if path.endswith("/deliveries/87"):
            return {"response": {"payload": json.dumps(self.response)}}
        if method == "POST":
            self.assertIsNone(self.hook)
            self.hook = {"id": 91, **body}
        else:
            self.assertEqual(method, "PATCH")
            self.hook.update(body)
        return self.hook

    def test_stage_then_activate_without_changing_webhook_secret(self):
        deploy.deploy("example/demo", None, True)
        self.assertFalse(self.hook["active"])
        self.assertEqual(
            self.hook["config"]["secret"], self.uploads[0]["WEBHOOK_SECRET"]
        )
        self.assertEqual(set(self.uploads[0]), {"WEBHOOK_SECRET"})
        deploy.deploy("example/demo", None, False)
        self.assertTrue(self.hook["active"])
        self.assertEqual(
            self.uploads[1],
            {
                "FIRE_URL": self.config["fire_url"],
                "FIRE_TOKEN": self.config["token"],
                "INBOX_TOKEN": "x" * 48,
            },
        )
        self.assertIn("pull_request", self.hook["events"])
        deploy.deploy("example/demo", None, False, code_only=True)
        self.assertEqual(len(self.uploads), 2)
        with self.assertRaises(SystemExit):
            deploy.deploy("example/demo", None, True)
        self.assertTrue(self.hook["active"])

    def test_no_activation_after_failed_signed_ping(self):
        deploy.deploy("example/demo", None, True)
        self.ping["status_code"] = 401
        with self.assertRaises(SystemExit):
            deploy.deploy("example/demo", None, False)
        self.assertFalse(self.hook["active"])
        self.ping["status_code"] = 200
        self.response = {"state": "unrecognized"}
        with self.assertRaises(SystemExit):
            deploy.deploy("example/demo", None, False)
        self.assertFalse(self.hook["active"])
        self.assertEqual(len(self.uploads), 1)

    def test_reject_unexpected_destinations_before_uploading_secrets(self):
        self.config["fire_url"] = (
            "https://example.org/v1/claude_code/routines/trig_sample/fire"
        )
        with self.assertRaises(SystemExit):
            deploy.deploy("example/demo", None, False)
        self.assertEqual(self.uploads, [])
        self.assertIsNone(self.hook)


if __name__ == "__main__":
    unittest.main()
