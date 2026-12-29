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
  q.bind(binding, start)
  receive(q, issue)
  const original = launch(q)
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
  assert.equal(q.branch(11).phase, "paused")
  assert.deepEqual(q.reserve(start + 32 * 60_000), [])
  assert.equal(q.next(), start + 7 * 86_400_000)
  q.reserve(start + 8 * 86_400_000)
  assert.equal(q.pending(11), undefined)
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
  assert.deepEqual(bind({}), binding)
  assert.equal(bind({ head: { ...head, repo: { id: 53 } } }), undefined)
  assert.equal(bind({ head: { ...head, ref: "main" } }), undefined)
  assert.equal(bind({ user: { ...owner, id: 52 } }), undefined)
})
