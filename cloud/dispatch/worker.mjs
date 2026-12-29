import { Branches } from "./inbox.mjs"

const retention = 7 * 24 * 60 * 60 * 1000
const botHead = /^claude\/issue-([1-9]\d*)(?:-[1-9]\d*)?$/
const assent = /^(?:@[\w-]+\s*[,，:]?\s*)?(?:lgtm|looks\s+good(?:\s+to\s+me)?|ok(?:ay)?|yes|approved?|好的?|同意|确认|可以|没问题|行|赞|👍[🏻-🏿]?|:\+1:)[\s!.。！,，~～]*$/iu
const maxBody = 1024 * 1024
const encoder = new TextEncoder()
const excluded = /^\s*(?:\[claude\]|\[kb\]|note[:：])/i
const fireEndpoint = /^https:\/\/api\.anthropic\.com\/v1\/claude_code\/routines\/trig_[A-Za-z0-9_-]+\/fire$/

function reply(status, state) {
  return Response.json({ state }, { status, headers: { "Cache-Control": "no-store" } })
}

function validId(value) {
  return Number.isSafeInteger(value) && value > 0
}

function belongsToOwner(actor, env) {
  return actor?.type === "User" && validId(actor.id) && String(actor.id) === env.OWNER_ID
}

function inScope(repo, env) {
  return validId(repo?.id) && String(repo.id) === env.REPOSITORY_ID &&
    belongsToOwner(repo.owner, env) && !repo.archived && !repo.disabled
}

function allowedItem(item, env) {
  return item?.state === "open" && validId(item.number) && belongsToOwner(item.user, env) &&
    typeof item.title === "string" && !excluded.test(item.title) &&
    Array.isArray(item.labels) && !item.labels.some(label => /^(knowledge|agent:skip)$/i.test(label?.name))
}

export function eventReference(event, payload, env, now = Date.now()) {
  if (!inScope(payload?.repository, env) || !belongsToOwner(payload.sender, env)) return
  const issue = payload.issue
  const pr = payload.pull_request
  let kind, target, origin
  if (event === "issues" && payload.action === "opened" && issue && !issue.pull_request) {
    kind = "issue"
    target = origin = issue
  } else if (event === "issue_comment" && payload.action === "created" && issue) {
    kind = "comment"
    target = issue
    origin = payload.comment
  } else if (event === "pull_request_review_comment" && payload.action === "created" &&
      pr?.head?.repo?.id === payload.repository.id && botHead.test(pr.head.ref)) {
    kind = "review_comment"
    target = pr
    origin = payload.comment
  } else {
    return
  }
  if (!allowedItem(target, env) || !validId(origin?.id) || !belongsToOwner(origin.user, env)) return
  if (origin.performed_via_github_app || origin.via_github_app || payload.performed_via_github_app) return
  if (kind !== "issue" && (typeof origin.body !== "string" || !origin.body.trim() || excluded.test(origin.body))) return
  const date = Date.parse(origin.created_at)
  if (!Number.isFinite(date) || date < now - retention || date > now + 300_000) return
  return { kind, number: target.number, id: origin.id }
}

export function proposalEvent(event, payload, env) {
  const { issue, comment } = payload
  if (event !== "issue_comment" || !["created", "edited", "deleted"].includes(payload.action) ||
      !inScope(payload.repository, env) || !belongsToOwner(issue?.user, env) ||
      !validId(issue.number) || !validId(comment?.id) || !belongsToOwner(comment.user, env) ||
      comment.performed_via_github_app?.slug !== "claude") return
  const created = Date.parse(comment.created_at)
  if (!Number.isFinite(created)) return
  const offer = payload.action === "created" && /^\s*\[Claude\]/i.test(comment.body) &&
    /^<!-- propose-implementation -->\s*$/m.test(comment.body)
  return { number: issue.number, id: comment.id, created, offer }
}

export function branchBinding(event, payload, env) {
  if (!inScope(payload?.repository, env)) return
  if (event === "issues" && ["closed", "reopened"].includes(payload.action)) {
    const issue = payload.issue
    const changed = Date.parse(issue?.updated_at)
    if (validId(issue?.number) && belongsToOwner(issue.user, env) && Number.isFinite(changed)) {
      return { issue: issue.number, changed, closed: issue.state === "closed" }
    }
  }
  if (event !== "pull_request" && event !== "pull_request_review_comment") return
  if (event === "pull_request" && !["opened", "closed", "reopened", "synchronize"].includes(payload.action)) return
  const pr = payload.pull_request
  if (pr?.head?.repo?.id !== payload.repository.id || !validId(pr.number) || !belongsToOwner(pr.user, env)) return
  const match = botHead.exec(pr.head.ref)
  const issue = Number(match?.[1])
  const changed = Date.parse(pr.updated_at)
  if (!validId(issue) || !Number.isFinite(changed)) return
  return { issue, pr: pr.number, head: pr.head.ref, changed, closed: pr.state === "closed", reopen: payload.action === "reopened" }
}

function inbox(env, action, data) {
  const object = env.BRANCHES.get(env.BRANCHES.idFromName(env.REPOSITORY_ID))
  return object.fetch("https://inbox.internal/" + action, { method: "POST", body: JSON.stringify(data) })
}

async function sessionRequest(request, env) {
  if (request.method !== "POST") return reply(405, "method_not_allowed")
  if (!env.INBOX_TOKEN || !env.BRANCHES) return reply(503, "unconfigured")
  const actual = encoder.encode(request.headers.get("authorization") || "")
  const expected = encoder.encode("Bearer " + env.INBOX_TOKEN)
  if (actual.length !== expected.length || !crypto.subtle.timingSafeEqual(actual, expected)) return reply(401, "unauthorized")
  const body = await bodyBytes(request)
  if (!body || body.byteLength > 1024) return reply(400, "invalid")
  let input
  try {
    input = JSON.parse(new TextDecoder().decode(body))
  } catch {
    return reply(400, "invalid")
  }
  if (!input || typeof input.session !== "string" || typeof input.action !== "string" ||
      !Number.isSafeInteger(input.seen)) return reply(400, "invalid")
  return inbox(env, "session", { session: input.session, action: input.action, seen: input.seen })
}

async function validSignature(secret, signature, body) {
  if (!/^sha256=[a-f0-9]{64}$/.test(signature)) return false
  const key = await crypto.subtle.importKey("raw", encoder.encode(secret),
    { name: "HMAC", hash: "SHA-256" }, false, ["verify"])
  const bytes = Uint8Array.from(signature.slice(7).match(/../g), hex => parseInt(hex, 16))
  return crypto.subtle.verify("HMAC", key, bytes, body)
}

async function bodyBytes(request) {
  if (Number(request.headers.get("content-length")) > maxBody || !request.body) return
  const reader = request.body.getReader()
  const chunks = []
  let size = 0
  for (;;) {
    const { value, done } = await reader.read()
    if (done) break
    size += value.byteLength
    if (size > maxBody) {
      await reader.cancel()
      return
    }
    chunks.push(value)
  }
  return new Blob(chunks).arrayBuffer()
}

export default {
  async fetch(request, env) {
    if (new URL(request.url).pathname === "/v1/session") return sessionRequest(request, env)
    if (new URL(request.url).pathname !== "/github") return reply(404, "not_found")
    if (request.method !== "POST") return reply(405, "method_not_allowed")
    if (!env.WEBHOOK_SECRET || !env.OWNER_ID || !env.REPOSITORY_ID) return reply(503, "unconfigured")
    const signature = request.headers.get("x-hub-signature-256")
    if (!signature) return reply(401, "unauthorized")
    const bytes = await bodyBytes(request)
    if (!bytes) return reply(413, "invalid_size")
    if (!await validSignature(env.WEBHOOK_SECRET, signature, bytes)) return reply(401, "unauthorized")
    let payload
    try {
      payload = JSON.parse(new TextDecoder().decode(bytes))
    } catch {
      return reply(400, "invalid_json")
    }
    const event = request.headers.get("x-github-event")
    if (!inScope(payload?.repository, env)) return reply(403, "out_of_scope")
    if (event === "ping") return reply(200, "pong")
    const ref = eventReference(event, payload, env)
    if (env.BRANCHES && env.INBOX_TOKEN) {
      const binding = branchBinding(event, payload, env)
      const proposal = proposalEvent(event, payload, env)
      if (!ref && !binding && !proposal) return reply(200, "ignored")
      if (!fireEndpoint.test(env.FIRE_URL) || !env.FIRE_TOKEN) return reply(503, "unconfigured")
      const created = Date.parse((payload.comment ?? payload.issue)?.created_at)
      if (ref && created < Number(env.INBOX_SINCE)) {
        const key = [env.REPOSITORY_ID, ref.kind, ref.id].join(":")
        const old = env.DELIVERIES.get(env.DELIVERIES.idFromName(key))
        const prior = await old.fetch("https://delivery.internal/legacy")
        if (prior.status === 200) return prior
      }
      const discussion = ref?.kind === "comment" && !payload.issue.pull_request
      const confirmation = ref && ref.kind !== "issue" && assent.test(payload.comment.body.trim())
      return inbox(env, "github", { ref, binding, proposal, discussion, confirmation, created })
    }
    if (!ref) return reply(200, "ignored")
    if (!fireEndpoint.test(env.FIRE_URL) || !env.FIRE_TOKEN) return reply(503, "unconfigured")
    const name = [env.REPOSITORY_ID, ref.kind, ref.id].join(":")
    const object = env.DELIVERIES.get(env.DELIVERIES.idFromName(name))
    return object.fetch("https://delivery.internal/", { method: "POST", body: JSON.stringify(ref) })
  }
}

function retryDelay(header, attempt) {
  const seconds = header ? Number(header) : NaN
  const requested = Number.isFinite(seconds) ? seconds * 1000 : Date.parse(header) - Date.now()
  return Math.max(15_000 * 4 ** (attempt - 1), requested || 0)
}

export async function fire(env, ref, attempt, send = fetch) {
  if (!fireEndpoint.test(env.FIRE_URL) || !env.FIRE_TOKEN) return { state: "unconfigured" }
  try {
    const response = await send(env.FIRE_URL, {
      method: "POST",
      redirect: "manual",
      signal: AbortSignal.timeout(20_000),
      headers: {
        Authorization: "Bearer " + env.FIRE_TOKEN,
        "anthropic-version": "2023-06-01",
        "anthropic-beta": "experimental-cc-routine-2026-04-01",
        "Content-Type": "application/json"
      },
      body: JSON.stringify({ text: JSON.stringify(ref) })
    })
    const status = response.status
    if (status === 200) {
      const data = await response.json()
      const id = data?.claude_code_session_id
      const link = /^https:\/\/claude\.ai\/code\/((?:session|cse)_[A-Za-z0-9_-]+)(?:[?#].*)?$/.exec(data?.claude_code_session_url)
      if (typeof id === "string" && /^(?:session|cse)_[A-Za-z0-9_-]+$/.test(id)) {
        return { state: "started", session: id }
      }
      if (link) return { state: "started", session: link[1] }
      if (data?.type === "routine_fire" && typeof id === "string" && id.trim()) return { state: "started" }
      return { state: "uncertain", status }
    }
    if (attempt < 4 && [429, 500, 503].includes(status)) {
      const delay = retryDelay(response.headers.get("retry-after"), attempt)
      if (delay < retention) return { state: "queued", delay, status }
    }
    return { state: "rejected", status }
  } catch {
    return { state: "uncertain" }
  }
}

export class Delivery {
  constructor(ctx, env) {
    this.storage = ctx.storage
    this.env = env
  }

  async fetch(request) {
    if (request.url && new URL(request.url).pathname === "/legacy") {
      const existing = await this.storage.get("delivery")
      return existing ? reply(200, "duplicate") : reply(404, "absent")
    }
    const ref = await request.json()
    const state = await this.storage.transaction(async tx => {
      const current = await tx.get("delivery")
      if (current && !["rejected", "unconfigured"].includes(current.state)) return current.state
      await tx.put("delivery", { state: "queued", ref, attempts: 0 })
      await tx.setAlarm(Date.now())
      return "accepted"
    })
    return reply(state === "accepted" ? 202 : 200, state)
  }

  async alarm() {
    const job = await this.storage.get("delivery")
    if (!job) return
    if (job.state !== "queued") {
      if (job.expires > Date.now()) await this.storage.setAlarm(job.expires)
      else await this.storage.deleteAll()
      return
    }
    const attempts = job.attempts + 1
    const expires = Date.now() + retention
    await this.storage.transaction(async tx => {
      await tx.put("delivery", { state: "uncertain", attempts, expires })
      await tx.setAlarm(expires)
    })
    const result = await fire(this.env, job.ref, attempts)
    await this.storage.transaction(async tx => {
      if (result.state === "queued") {
        await tx.put("delivery", { state: "queued", ref: job.ref, attempts })
        await tx.setAlarm(Date.now() + result.delay)
      } else {
        await tx.put("delivery", { ...result, attempts, expires })
        await tx.setAlarm(expires)
      }
    })
    const format = result.session?.split("_", 1)[0]
    console.log(JSON.stringify({ kind: job.ref.kind, number: job.ref.number, attempts, state: result.state, status: result.status, format }))
  }
}

export class RepositoryInbox {
  constructor(ctx, env) {
    this.storage = ctx.storage
    this.env = env
    this.launches = new Set()
    this.queue = new Branches(ctx.storage.sql)
    for (const [pr, issue, head] of JSON.parse(env.OPEN_PULLS || "[]")) {
      if (validId(issue) && validId(pr) && !this.queue.pull(pr)) {
        this.queue.bind({ issue, pr, head, changed: 0, closed: false }, Date.now())
      }
    }
  }

  async schedule() {
    const deadline = this.queue.next()
    if (deadline === null) await this.storage.deleteAlarm()
    else await this.storage.setAlarm(deadline)
  }

  async fetch(request) {
    const payload = await request.json()
    const isSession = new URL(request.url).pathname === "/session"
    const process = () => this.storage.transactionSync(() => isSession
      ? this.queue.session(payload, Date.now())
      : { state: this.queue.receive(payload, Date.now()) })
    let result = process()
    if (result.state === "starting" && this.launches.size) {
      await Promise.allSettled(this.launches)
      result = process()
    }
    if (!isSession || result.state === "finished" || result.state === "revoked") await this.schedule()
    if (isSession && (payload.action === "attach" || payload.action === "finish" || result.refs?.length)) {
      console.log(JSON.stringify({ action: payload.action, state: result.state, count: result.refs?.length }))
    }
    const status = ["accepted", "batched", "steering", "awaiting_pr"].includes(result.state) ? 202 : 200
    return Response.json(result, { status, headers: { "Cache-Control": "no-store" } })
  }

  async launch(job) {
    const result = await fire(this.env, job.ref, job.attempt)
    const state = this.storage.transactionSync(() => this.queue.settle(job, result, Date.now()))
    console.log(JSON.stringify({ kind: job.ref.kind, number: job.ref.number, state, status: result.status, attempt: job.attempt }))
    await this.schedule()
  }

  async alarm() {
    const jobs = this.storage.transactionSync(() => this.queue.reserve(Date.now()))
    await this.schedule()
    await Promise.all(jobs.map(job => {
      const task = this.launch(job)
      this.launches.add(task)
      return task.finally(() => this.launches.delete(task))
    }))
  }
}
