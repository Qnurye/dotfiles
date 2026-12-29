import assert from "node:assert/strict"
import { createHmac, randomUUID } from "node:crypto"
import test from "node:test"
import worker, { Delivery, eventReference, fire } from "./worker.mjs"

const user = { id: 51, type: "User" }
const repo = { id: 92, owner: user }
const time = new Date().toISOString()
const issue = { id: 301, number: 42, state: "open", user, title: "测试画板", labels: [], created_at: time }
const pr = { ...issue, number: 47, pull_request: {}, performed_via_github_app: { slug: "claude" } }
const comment = { id: 302, body: "调整位置", user, created_at: time }
const opened = { repository: repo, sender: user, action: "opened", issue }
const message = { ...opened, action: "created", issue: pr, comment }
const review = { ...message, issue: undefined, pull_request: { ...pr, head: { repo, ref: "claude/issue-42" } } }
const reference = { kind: "issue", number: 42, id: 301 }
const config = {
  OWNER_ID: "51", REPOSITORY_ID: "92", WEBHOOK_SECRET: "test secret",
  FIRE_URL: "https://api.anthropic.com/v1/claude_code/routines/trig_abc/fire", FIRE_TOKEN: "sample"
}

function signed(event, data, secret = config.WEBHOOK_SECRET) {
  const body = typeof data === "string" ? data : JSON.stringify(data)
  const headers = {
    "x-github-event": event,
    "x-github-delivery": randomUUID(),
    "x-hub-signature-256": "sha256=" + createHmac("sha256", secret).update(body).digest("hex")
  }
  return new Request("https://example.org/github", { method: "POST", headers, body })
}

test("forward only a typed reference for an owner issue or a PR comment", () => {
  assert.deepEqual(eventReference("issues", opened, config), reference)
  assert.deepEqual(eventReference("issue_comment", message, config), { kind: "comment", number: 47, id: 302 })
  assert.deepEqual(eventReference("pull_request_review_comment", review, config), { kind: "review_comment", number: 47, id: 302 })
})

test("ignore non-owner, out-of-scope, stale, invalid, app and knowledge events", () => {
  const other = { ...user, id: 88 }
  for (const data of [
    null, {}, { ...opened, sender: other }, { ...opened, action: "edited" },
    { ...opened, repository: { ...repo, id: 77 } },
    { ...opened, repository: { ...repo, owner: other } },
    ...[
      { state: "closed" }, { number: 0 }, { id: "123" }, { id: 2 ** 54 }, { user: other },
      { created_at: "2001-01-01T00:00:00Z" }, { created_at: "invalid" },
      { title: "[KB] summary" }, { title: " note: reminder" }, { labels: [{ name: "knowledge" }] },
      { labels: [{ name: "Agent:skip" }] }, { performed_via_github_app: { slug: "claude" } }
    ].map(fields => ({ ...opened, issue: { ...issue, ...fields } }))
  ]) assert.equal(eventReference("issues", data, config), undefined)
})

test("bot loops, PRs from forks and other branches do not dispatch", () => {
  for (const data of [
    { ...message, action: "deleted" }, { ...message, issue: { ...pr, state: "closed" } },
    ...[
      { body: "   [Claude] done" }, { body: "[KB] policy" }, { body: "NOTE：no dispatch" }, { body: " " },
      { performed_via_github_app: { slug: "claude" } }, { user: { ...user, type: "Bot" } }
    ].map(fields => ({ ...message, comment: { ...comment, ...fields } }))
  ]) assert.equal(eventReference("issue_comment", data, config), undefined)
  for (const head of [{ repo, ref: "main" }, { repo: { id: 93 }, ref: "claude/issue-1" }]) {
    const payload = { ...review, pull_request: { ...review.pull_request, head } }
    assert.equal(eventReference("pull_request_review_comment", payload, config), undefined)
  }
})

test("issue replies and short confirmations are routed without copying the text", async () => {
  const seen = []
  const env = { ...config, INBOX_TOKEN: "sample", BRANCHES: {
    idFromName: name => name, get: () => ({ fetch: (_, init) => seen.push(JSON.parse(init.body)) })
  } }
  const send = (body, fields = {}, action = "created") => worker.fetch(signed("issue_comment", {
    ...message, issue, action, comment: { ...comment, body, ...fields }
  }), env)
  for (const body of ["lgtm！", "@bot looks good to me", "👍", "👍🏽", "确认", "ok!"]) {
    await send(body)
    assert.equal(seen.at(-1).confirmation, true)
    assert.equal(seen.at(-1).discussion, true)
    assert.equal(JSON.stringify(seen.at(-1)).includes(body), false)
  }
  await send("lgtm, but wait")
  assert.equal(seen.at(-1).confirmation, false)
  const marker = "[Claude] plan\n<!-- propose-implementation -->\n\n---\nAttribution"
  const app = { performed_via_github_app: { slug: "claude" } }
  await send(marker, app)
  assert.equal(seen.at(-1).proposal.offer, true)
  assert.equal(seen.at(-1).ref, undefined)
  await send(marker, app, "edited")
  assert.equal(seen.at(-1).proposal.offer, false)
  const count = seen.length
  await send(marker, {})
  await send(marker, { performed_via_github_app: { slug: "other" } })
  assert.equal(seen.length, count)
})

test("authenticate the exact raw bytes and restrict repository before acknowledging ping", async () => {
  const call = (...args) => worker.fetch(signed(...args), config)
  assert.equal((await call("ping", opened, "wrong")).status, 401)
  assert.equal((await call("issues", "malformed")).status, 400)
  assert.equal((await call("ping", { ...opened, repository: { ...repo, id: 124 } })).status, 403)
  assert.equal((await call("issues", "a".repeat(1024 * 1024 + 1))).status, 413)
  assert.equal((await (await call("ping", opened)).json()).state, "pong")
  assert.equal((await (await call("issues", { ...opened, action: "edited" })).json()).state, "ignored")
  assert.equal((await worker.fetch(signed("issues", opened), { ...config, FIRE_TOKEN: "" })).status, 503)
  const original = signed("issues", opened)
  const changed = new Request(original.url, { method: "POST", headers: original.headers, body: JSON.stringify(opened) + " " })
  assert.equal((await worker.fetch(changed, config)).status, 401)
})

test("changing delivery UUID does not change the deduplication key or forward GitHub text", async () => {
  const seen = []
  const env = { ...config, DELIVERIES: {
    idFromName: name => name,
    get: name => ({ fetch: (_, init) => seen.push([name, JSON.parse(init.body)]) })
  } }
  await worker.fetch(signed("issues", opened), env)
  await worker.fetch(signed("issues", { ...opened, issue: { ...issue, title: "new title" } }), env)
  assert.deepEqual(seen, [["92:issue:301", reference], ["92:issue:301", reference]])
})

test("send one scoped API request and never redirect a credential", async () => {
  const result = await fire(config, reference, 1, async (url, init) => {
    assert.equal(url, config.FIRE_URL)
    assert.equal(init.redirect, "manual")
    assert.equal(init.method, "POST")
    assert.equal(init.headers.Authorization, "Bearer sample")
    assert.equal(init.headers["anthropic-version"], "2023-06-01")
    assert.deepEqual(JSON.parse(init.body), { text: JSON.stringify(reference) })
    return Response.json({ type: "routine_fire", claude_code_session_id: "session_test" })
  })
  assert.deepEqual(result, { state: "started", session: "session_test" })
  for (const url of [config.FIRE_URL + "?url=test", "https://example.org/fire", config.FIRE_URL.replace(".com", ".com.fake")]) {
    const reply = await fire({ ...config, FIRE_URL: url }, reference, 1, assert.fail)
    assert.equal(reply.state, "unconfigured")
  }
})

test("recognize hosted session IDs and canonical URLs without depending on a single prefix", async () => {
  const result = data => fire(config, reference, 1, async () => Response.json(data))
  const internal = await result({ type: "routine_fire", claude_code_session_id: "cse_1234" })
  assert.deepEqual(internal, { state: "started", session: "cse_1234" })
  const link = await result({ claude_code_session_url: "https://claude.ai/code/session_1234" })
  assert.deepEqual(link, { state: "started", session: "session_1234" })
  assert.equal((await result({ type: "routine_fire", claude_code_session_id: "opaque-id" })).state, "started")
  assert.equal((await result({ claude_code_session_url: "https://example.org/code/session_1234" })).state, "uncertain")
  assert.equal((await result({ type: "routine_fire" })).state, "uncertain")
})

test("back off on explicit retriable errors and do not blindly replay uncertain results", async () => {
  const attempt = (status, count, headers) => fire(config, reference, count, async () => new Response(null, { status, headers }))
  assert.equal((await attempt(429, 1, { "Retry-After": "3600" })).delay, 3_600_000)
  assert.equal((await attempt(503, 2)).delay, 60_000)
  assert.equal((await attempt(500, 3)).delay, 240_000)
  for (const status of [301, 400, 401, 403, 404, 429, 500, 503]) {
    assert.equal((await attempt(status, 4)).state, "rejected")
  }
  assert.equal((await attempt(200, 1)).state, "uncertain")
  const failure = await fire(config, reference, 1, async () => { throw new Error("lost acknowledgement") })
  assert.deepEqual(failure, { state: "uncertain" })
})

test("persist one receipt before dispatch, suppress replays after restart and expire the record", async t => {
  let recorded, alarm
  const storage = {
    transaction: run => run(storage),
    get: () => recorded,
    put: (_, data) => { recorded = data },
    setAlarm: date => { alarm = date },
    deleteAll: () => { recorded = undefined }
  }
  const object = () => new Delivery({ storage }, config)
  const submit = () => object().fetch({ json: () => reference })
  const send = t.mock.method(globalThis, "fetch", async () => {
    assert.equal(recorded.state, "uncertain")
    return Response.json({ type: "routine_fire", claude_code_session_id: "session_test" })
  })
  assert.equal((await submit()).status, 202)
  assert.equal((await submit()).status, 200)
  await object().alarm()
  assert.equal(recorded.state, "started")
  assert.equal((await (await submit()).json()).state, "started")
  assert.equal(alarm, recorded.expires)
  recorded.expires = Date.now() - 1000
  await object().alarm()
  assert.equal(recorded, undefined)
  assert.equal(send.mock.callCount(), 1)
})
