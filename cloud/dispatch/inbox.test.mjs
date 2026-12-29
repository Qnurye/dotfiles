import assert from "node:assert/strict"
import test from "node:test"
import { DatabaseSync } from "node:sqlite"
import { Branches } from "./inbox.mjs"
import { branchBinding } from "./worker.mjs"

const start = 2_000_000_000_000
const binding = { pr: 43, issue: 11, changed: start, closed: false }
const session = "cse_started1"
const issue = { kind: "issue", number: 11, id: 11 }
const comment = { kind: "comment", number: 43, id: 630 }
const review = { kind: "review_comment", number: 43, id: 630 }

function fixture(t) {
  const db = new DatabaseSync(":memory:")
  t.after(() => db.close())
  const sql = { exec(query, ...args) {
    const rows = db.prepare(query).all(...args)
    return { toArray: () => rows }
  } }
  return new Branches(sql)
}

function receive(queue, ref, now = start) {
  return queue.receive({ ref, created: now }, now)
}

function launch(queue, now = start, id = session) {
  const jobs = queue.reserve(now)
  assert.equal(jobs.length, 1)
  assert.equal(queue.settle(jobs[0], { state: "started", session: id }, now), "started")
  return queue.session({ session: id, action: "attach", seen: 0 }, now)
}

function action(queue, name, seen, now = start, id = session) {
  return queue.session({ session: id, action: name, seen }, now)
}

test("a new PR binds to its existing issue session and applies corrections before finishing", t => {
  const q = fixture(t)
  receive(q, issue)
  const initial = launch(q)
  assert.deepEqual(initial.refs, [issue])
  q.bind(binding, start)
  assert.equal(receive(q, comment), "steering")
  assert.equal(receive(q, review), "steering")
  assert.equal(receive(q, review), "duplicate")
  assert.equal(q.reserve(start + 60_000).length, 0)
  const check = action(q, "check", initial.cursor)
  assert.deepEqual(check.refs, [comment, review])
  assert.equal(q.branch(11).sent, initial.cursor)
  const stop = action(q, "finish", initial.cursor)
  assert.equal(stop.state, "active")
  assert.deepEqual(stop.refs, [comment, review])
  const final = { ...comment, id: 631 }
  receive(q, final)
  const late = action(q, "finish", stop.cursor)
  assert.deepEqual(late.refs, [final])
  assert.equal(action(q, "finish", late.cursor).state, "finished")
  assert.equal(action(q, "check", late.cursor).state, "revoked")
  assert.equal(receive(q, final), "duplicate")
  assert.equal(receive(q, { ...comment, id: 632 }), "accepted")
})

test("comments arriving before the PR event join it, then debounce and survive eviction", t => {
  const q = fixture(t)
  assert.equal(receive(q, comment), "awaiting_pr")
  assert.equal(q.reserve(start + 3_000).length, 0)
  q.bind(binding, start + 3_000)
  assert.equal(receive(q, review, start + 6_000), "batched")
  assert.equal(q.next(), start + 10_000)
  const fresh = new Branches(q.sql)
  assert.deepEqual(fresh.reserve(start + 9_999), [])
  const opened = launch(fresh, start + 10_000)
  assert.deepEqual(opened.refs, [comment, review])
  const resumed = new Branches(q.sql)
  assert.equal(action(resumed, "read", opened.cursor, start + 11_000, "session_started1").refs.length, 0)
  assert.equal(action(resumed, "finish", opened.cursor).state, "finished")
})

test("new comments while the provider starts do not fire a second session", t => {
  const q = fixture(t)
  q.bind(binding, start)
  receive(q, comment)
  const [job] = q.reserve(start + 4_000)
  assert.equal(action(q, "attach", 0, start + 4_001).state, "starting")
  assert.equal(receive(q, review, start + 5_000), "steering")
  assert.equal(q.reserve(start + 8_000).length, 0)
  q.settle(job, { state: "started", session }, start + 9_000)
  assert.deepEqual(action(q, "attach", 0, start + 10_000).refs, [comment, review])
})

test("separate branches launch independently and never read one another's tasks", t => {
  const q = fixture(t)
  receive(q, issue)
  receive(q, { ...issue, number: 19, id: 19 })
  const jobs = q.reserve(start)
  assert.equal(jobs.length, 2)
  for (const job of jobs) q.settle(job, { state: "started", session: "cse_worker" + job.issue }, start)
  const first = action(q, "read", 0, start, "session_worker11")
  assert.deepEqual(first.refs, [issue])
  assert.equal(action(q, "read", 0, start, "session_invalid").state, "revoked")
  assert.equal(action(q, "attach", 0, start, "session_direct").state, "unmanaged")
  assert.equal(action(q, "finish", 2000, start, "session_worker11").state, "invalid")
  assert.equal(q.branch(19).phase, "active")
})

test("lost or aborted sessions cannot refresh a newer lease or publish after expiry", t => {
  const q = fixture(t)
  receive(q, issue)
  const original = launch(q)
  q.bind(binding, start)
  receive(q, comment)
  const after = start + 31 * 60_000
  assert.deepEqual(q.reserve(after), [])
  assert.equal(action(q, "check", original.cursor, after).state, "revoked")
  const next = launch(q, after + 4_001, "cse_other")
  assert.deepEqual(next.refs, [issue, comment])
  assert.equal(action(q, "finish", original.cursor, after + 5_000).state, "revoked")
  assert.equal(q.branch(11).owner, "other")
  assert.equal(action(q, "abort", next.cursor, after + 6_000, "cse_other").state, "revoked")
  assert.equal(q.branch(11).phase, "paused")
  assert.equal(q.reserve(after + 61_000).length, 0)
  assert.equal(q.branch(43).phase, "paused")
  assert.equal(receive(q, review, after + 65_000), "accepted")
})

test("closing a PR revokes the lease, even if the API response comes later", t => {
  const q = fixture(t)
  q.bind(binding, start)
  receive(q, comment)
  const [job] = q.reserve(start + 4_000)
  const closed = { ...binding, closed: true, changed: start + 6_000 }
  assert.equal(q.bind(closed, start + 6_000), "closed")
  assert.equal(q.settle(job, { state: "started", session }, start + 8_000), "superseded")
  assert.equal(action(q, "attach", 0).state, "revoked")
  assert.equal(q.bind(binding, start + 9_000), "stale")
  assert.equal(receive(q, review), "closed")
  q.bind({ ...binding, changed: start + 10_000 }, start + 10_000)
  assert.equal(receive(q, { ...comment, id: 814 }), "accepted")
})

test("rate limits retain the entire backlog without allowing a new comment to bypass backoff", t => {
  const q = fixture(t)
  q.bind(binding, start)
  receive(q, comment)
  const [job] = q.reserve(start + 4_000)
  q.settle(job, { state: "queued", delay: 120_000 }, start + 5_000)
  receive(q, review, start + 8_000)
  assert.equal(q.reserve(start + 100_000).length, 0)
  assert.deepEqual(launch(q, start + 125_000).refs, [comment, review])
})

test("an ambiguous result pauses dispatch until new owner input", t => {
  const q = fixture(t)
  q.bind(binding, start)
  receive(q, comment)
  const [job] = q.reserve(start + 4_000)
  q.settle(job, { state: "uncertain" }, start + 5_000)
  assert.equal(q.reserve(start + 100_000).length, 0)
  assert.equal(receive(q, comment), "duplicate")
  assert.equal(receive(q, review, start + 120_000), "accepted")
})

test("a batch that never attached cannot consume more launches and ages out", t => {
  const q = fixture(t)
  q.bind(binding, start)
  receive(q, comment)
  receive(q, review)
  const [job] = q.reserve(start + 4_000)
  q.settle(job, { state: "started", session }, start + 4_001)
  q.reserve(start + 31 * 60_000)
  assert.equal(q.branch(43).phase, "paused")
  assert.deepEqual(q.reserve(start + 32 * 60_000), [])
  assert.equal(q.next(), start + 7 * 86_400_000)
  q.reserve(start + 8 * 86_400_000)
  assert.equal(q.pending(43), undefined)
  assert.equal(q.next(), null)
})

test("long bursts have a bounded delay and drain in multiple batches", t => {
  const q = fixture(t)
  q.bind(binding, start)
  for (let i = 1; i <= 45; i++) receive(q, { ...comment, id: i }, start + (i-1) * 300)
  assert.equal(q.next(), start + 12_000)
  const first = launch(q, start + 15_000)
  assert.equal(first.refs.length, 32)
  assert.equal(first.more, true)
  const last = action(q, "finish", first.cursor, start + 15_001)
  assert.equal(last.refs.length, 13)
  assert.equal(last.more, false)
  assert.equal(action(q, "finish", last.cursor, start + 15_002).state, "finished")
  q.reserve(start + 8 * 86_400_000)
  assert.equal(q.next(), null)
})

test("PR mapping only accepts signed repository identity, owner and generated head names", () => {
  const owner = { id: 81, type: "User" }
  const env = { OWNER_ID: "81", REPOSITORY_ID: "34" }
  const repository = { id: 34, owner }
  const head = { repo: { id: 34 }, ref: "claude/issue-11" }
  const pr = { head, number: 43, user: owner, state: "open", updated_at: new Date(start).toISOString() }
  const bind = change => branchBinding("pull_request", { action: "opened", repository, pull_request: { ...pr, ...change } }, env)
  assert.deepEqual(bind({}), { ...binding, head: "claude/issue-11", reopen: false })
  assert.equal(bind({ head: { ...head, ref: "claude/issue-11-571" } }).issue, 11)
  assert.equal(bind({ head: { ...head, repo: { id: 53 } } }), undefined)
  assert.equal(bind({ head: { ...head, ref: "main" } }), undefined)
  assert.equal(bind({ user: { ...owner, id: 52 } }), undefined)
})

function discuss(q, id, confirmation = false, now = start + id) {
  return q.receive({ ref: { kind: "comment", number: 11, id }, created: now, discussion: true, confirmation }, now)
}

test("a proposal can authorize one short reply in that discussion only", t => {
  const q = fixture(t)
  const proposal = { number: 11, id: 101, created: start, offer: true }
  q.receive({ proposal }, start)
  assert.equal(discuss(q, 102, true), "accepted")
  assert.equal(discuss(q, 102, true), "duplicate")
  const initial = launch(q, start + 5000)
  assert.deepEqual(initial.targets, [{ number: 11, trigger: 102, proposal: 101, head: "claude/issue-11-102" }])
  assert.equal(q.receive({ proposal }, start), "ignored")
  assert.equal(discuss(q, 103, true, start + 5500), "steering")
  assert.deepEqual(action(q, "read", initial.cursor, start + 6000).targets, [])
})

test("wrong thread, changed, superseded or stale offers cannot confirm an implementation", t => {
  for (const variant of ["wrong", "edited", "superseded", "stale", "missing"]) {
    const q = fixture(t)
    const proposal = { number: variant === "wrong" ? 9 : 11, id: 101, created: start, offer: true }
    if (variant !== "missing") q.note(proposal)
    if (variant === "edited") q.note({ ...proposal, offer: false })
    if (variant === "superseded") discuss(q, 102)
    const now = start + (variant === "stale" ? 8 * 86_400_000 : 500)
    discuss(q, 103, true, now)
    assert.deepEqual(launch(q, now + 5000).targets, [], variant)
  }
})

test("one discussion survives several PRs and each branch has its own queue", t => {
  const q = fixture(t)
  receive(q, issue)
  const first = launch(q)
  const head = first.targets[0].head
  q.bind({ ...binding, head }, start)
  assert.equal(q.pull(43).topic, 11)
  assert.equal(action(q, "finish", first.cursor).state, "finished")
  assert.equal(q.pull(43).topic, 43)
  discuss(q, 204)
  const second = launch(q, start + 5000, "cse_new1")
  assert.equal(second.targets[0].head, "claude/issue-11-204")
  q.bind({ ...binding, pr: 45, head: second.targets[0].head }, start + 5100)
  assert.equal(receive(q, comment, start + 5200), "accepted")
  assert.equal(receive(q, { ...comment, number: 45, id: 635 }, start + 5200), "steering")
  const separate = launch(q, start + 9500, "cse_pr43")
  assert.deepEqual(separate.targets, [{ number: 43, head, trigger: 630, proposal: 0 }])
  q.bind({ ...binding, head, changed: start + 10000, closed: true }, start + 10000)
  assert.equal(q.branch(11).phase, "active")
  assert.equal(action(q, "read", separate.cursor, start + 10100, "cse_pr43").state, "revoked")
  q.bind({ issue: 11, changed: start + 11000, closed: true }, start + 11000)
  assert.equal(q.pull(45).topic, 45)
  assert.equal(q.branch(45).phase, "queued")
  assert.equal(q.pending(45).id, 635)
})

test("closing a newly created PR removes its publication target while the issue remains live", t => {
  const q = fixture(t)
  receive(q, issue)
  const first = launch(q)
  const head = first.targets[0].head
  q.bind({ ...binding, head }, start)
  q.bind({ ...binding, head, changed: start + 1, closed: true }, start + 1)
  assert.deepEqual(action(q, "check", first.cursor, start + 2).targets, [])
  assert.equal(discuss(q, 220), "steering")
  assert.equal(action(q, "read", first.cursor, start + 400).targets[0].head, "claude/issue-11-220")
})

test("a legacy binding survives migration without tying the PR lifecycle to the issue", t => {
  const old = fixture(t)
  old.exec("ALTER TABLE events DROP COLUMN consent")
  old.exec("INSERT INTO branches(issue, pr) VALUES(11,43)")
  const q = new Branches(old.sql)
  assert.equal(q.pull(43).head, "claude/issue-11")
  assert.equal(receive(q, comment), "accepted")
  assert.equal(launch(q, start + 5000).targets[0].head, "claude/issue-11")
  q.bind({ ...binding, closed: true, changed: start + 6000 }, start + 6000)
  assert.equal(discuss(q, 7100), "accepted")
})
