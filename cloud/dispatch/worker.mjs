const retention = 7 * 24 * 60 * 60 * 1000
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
  } else if (event === "issue_comment" && payload.action === "created" && issue?.pull_request) {
    kind = "comment"
    target = issue
    origin = payload.comment
  } else if (event === "pull_request_review_comment" && payload.action === "created" &&
      pr?.head?.repo?.id === payload.repository.id && /^claude\/issue-[1-9]\d*$/.test(pr.head.ref)) {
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
