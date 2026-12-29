const day = 86_400_000
const retention = 7 * day
const lease = 30 * 60_000
const quiet = 4_000
const maxDelay = 12_000
const batchSize = 32
const expirable = "done=1 OR issue IS NULL OR issue IN (SELECT issue FROM branches WHERE phase='paused')"

export function sessionKey(value) {
  if (typeof value !== "string") return
  return /^(?:cse|session)_([a-zA-Z0-9_-]{4,128})$/.exec(value)?.[1]
}

function reference(row) {
  return { kind: row.kind, number: row.number, id: row.id }
}

export class Branches {
  constructor(sql) {
    this.sql = sql
    this.exec("CREATE TABLE IF NOT EXISTS branches (issue INTEGER PRIMARY KEY, pr INTEGER UNIQUE, phase TEXT NOT NULL DEFAULT 'idle', due INTEGER, first_at INTEGER, attempt INTEGER DEFAULT 0, owner TEXT UNIQUE, generation TEXT, sent INTEGER DEFAULT 0, changed INTEGER DEFAULT 0)")
    this.exec("CREATE INDEX IF NOT EXISTS by_deadline ON branches(due)")
    this.exec("CREATE TABLE IF NOT EXISTS events (seq INTEGER PRIMARY KEY AUTOINCREMENT, issue INTEGER, kind TEXT, number INTEGER, id INTEGER, created INTEGER, expires INTEGER, done INTEGER NOT NULL DEFAULT 0, UNIQUE(kind,id))")
    this.exec("CREATE INDEX IF NOT EXISTS by_issue ON events(issue,done,seq)")
    this.exec("CREATE INDEX IF NOT EXISTS by_expiry ON events(expires)")
    this.exec("CREATE TABLE IF NOT EXISTS retired (session TEXT PRIMARY KEY, expires INTEGER)")
    this.exec("CREATE INDEX IF NOT EXISTS by_retirement ON retired(expires)")
    this.exec("CREATE TABLE IF NOT EXISTS pulls (pr INTEGER PRIMARY KEY,issue INTEGER,head TEXT,topic INTEGER,changed INTEGER,closed INTEGER)")
    this.exec("CREATE INDEX IF NOT EXISTS by_topic ON pulls(topic)")
    this.exec("CREATE INDEX IF NOT EXISTS by_head ON pulls(head)")
    this.exec("CREATE TABLE IF NOT EXISTS replies (number INTEGER PRIMARY KEY,id INTEGER,created INTEGER,offer INTEGER)")
    if (!this.exec("PRAGMA table_info(events)").some(col => col.name === "consent")) {
      this.exec("ALTER TABLE events ADD COLUMN consent INTEGER NOT NULL DEFAULT 0")
    }
    for (const item of this.exec("SELECT * FROM branches WHERE pr IS NOT NULL")) {
      const busy = ["queued", "launching", "active"].includes(item.phase)
      this.exec("INSERT OR IGNORE INTO pulls VALUES(?,?,?,?,?,?)", item.pr, item.issue, "claude/issue-" + item.issue,
        busy ? item.issue : item.pr, item.changed, item.phase === "closed" ? 1 : 0)
      this.exec("UPDATE branches SET pr=NULL, changed=0, phase=CASE WHEN phase='closed' THEN 'idle' ELSE phase END WHERE issue=?", item.issue)
    }
  }

  exec(query, ...args) {
    return this.sql.exec(query, ...args).toArray()
  }

  one(query, ...args) {
    return this.exec(query, ...args)[0]
  }

  branch(issue) {
    return this.one("SELECT * FROM branches WHERE issue=?", issue)
  }

  pull(pr) {
    return this.one("SELECT * FROM pulls WHERE pr=?", pr)
  }

  note({ number, id, created, offer }) {
    this.exec(`INSERT INTO replies(number,id,created,offer) VALUES(?,?,?,?)
      ON CONFLICT(number) DO UPDATE SET id=excluded.id,created=excluded.created,offer=excluded.offer
      WHERE (excluded.created,excluded.id)>(replies.created,replies.id)
         OR (excluded.id=replies.id AND excluded.offer=0)`, number, id, created, offer ? 1 : 0)
    return "ignored"
  }

  consent(ref, created, confirmation) {
    if (ref.kind === "issue") return 0
    const last = this.one("SELECT * FROM replies WHERE number=?", ref.number)
    const approved = ref.kind === "comment" && last?.offer && created - last.created <= retention &&
      (last.created < created || (last.created === created && last.id < ref.id))
    if (ref.kind === "comment") this.note({ ...ref, created, offer: false })
    return confirmation ? (approved ? last.id : -1) : 0
  }

  bind({ issue, pr, head, closed, changed, reopen }, now) {
    const number = pr || issue
    const prior = pr ? this.pull(pr) : this.branch(issue)
    if (prior?.changed > changed) return "stale"
    if ((prior?.closed || prior?.phase === "closed") && !closed &&
        (prior.changed === changed || reopen === false)) return "stale"
    if (pr) {
      head ??= "claude/issue-" + issue
      if (prior && prior.head !== head) return "unrelated"
      const parent = this.branch(issue)
      const join = !prior && ["active", "launching"].includes(parent?.phase) &&
        (head === "claude/issue-" + issue || this.one("SELECT 1 FROM events WHERE issue=? AND done=0 AND id=?", issue, Number(head.split("-").at(-1))))
      const topic = closed ? pr : prior?.topic ?? (join ? issue : pr)
      this.exec("INSERT OR REPLACE INTO pulls(pr,issue,head,topic,changed,closed) VALUES(?,?,?,?,?,?)",
        pr, issue, head, topic, changed, closed ? 1 : 0)
      this.exec("UPDATE events SET issue=? WHERE issue IS NULL AND number=? AND kind!='issue'", topic, pr)
      if (!closed && topic !== pr) return "bound"
    }
    this.exec("INSERT OR IGNORE INTO branches(issue) VALUES(?)", number)
    const current = this.branch(number)
    if (closed) {
      this.retire(current, now)
      this.exec("UPDATE events SET done=1 WHERE number=? AND done=0", number)
      this.exec("UPDATE branches SET phase='closed',due=NULL,owner=NULL,generation=NULL,changed=? WHERE issue=?", changed, number)
      this.detach(number, now)
      this.exec("UPDATE replies SET offer=0 WHERE number=?", number)
      return "closed"
    }
    this.exec("UPDATE branches SET changed=?,phase=CASE WHEN phase='closed' THEN 'idle' ELSE phase END WHERE issue=?", changed, number)
    if (this.branch(number).phase === "idle" && this.pending(number)) this.queue(number, now, false)
    return "bound"
  }

  detach(topic, now, paused = false) {
    for (const { pr, closed } of this.exec("SELECT pr,closed FROM pulls WHERE topic=? AND pr!=?", topic, topic)) {
      this.exec("UPDATE pulls SET topic=pr WHERE pr=?", pr)
      this.exec("UPDATE events SET issue=? WHERE issue=? AND number=? AND done=0", pr, topic, pr)
      if (!closed && this.pending(pr)) {
        this.exec("INSERT OR IGNORE INTO branches(issue) VALUES(?)", pr)
        if (paused) this.exec("UPDATE branches SET phase='paused',due=NULL WHERE issue=?", pr)
        else this.queue(pr, now, false)
      }
    }
  }

  publications(topic, cursor) {
    const rows = this.exec(`SELECT e.number,e.id,e.consent,p.head,p.closed FROM events e
      LEFT JOIN pulls p ON p.pr=e.number WHERE e.issue=? AND e.seq<=? AND e.done=0
      ORDER BY e.created DESC,e.seq DESC LIMIT ?`, topic, cursor, batchSize)
    const targets = []
    const seen = new Set()
    for (const row of rows) {
      if (seen.has(row.number)) continue
      seen.add(row.number)
      if (row.closed || row.consent < 0) continue
      const head = row.head || "claude/issue-" + row.number + "-" + row.id
      const prior = this.one("SELECT topic,closed FROM pulls WHERE head=? ORDER BY changed DESC LIMIT 1", head)
      if (prior && (prior.closed || prior.topic !== topic)) continue
      targets.push({ head, number: row.number, trigger: row.id, proposal: row.consent })
    }
    return targets
  }

  pending(issue, after = 0) {
    return this.one("SELECT * FROM events WHERE issue=? AND done=0 AND seq>? ORDER BY seq LIMIT 1", issue, after)
  }

  queue(issue, now, immediate) {
    const branch = this.branch(issue)
    if (branch.phase === "closed") return "closed"
    if (["launching", "active"].includes(branch.phase)) return "steering"
    if (branch.phase === "queued" && branch.attempt > 0) return "queued"
    const first = branch.phase === "queued" ? branch.first_at : now
    const due = immediate ? now : Math.min(now + quiet, first + maxDelay)
    this.exec("UPDATE branches SET phase='queued',due=?,first_at=?,attempt=0,sent=0 WHERE issue=?", due, first, issue)
    return branch.phase === "queued" ? "batched" : "accepted"
  }

  receive({ binding, ref, created, discussion, confirmation, proposal }, now) {
    if (proposal) return this.note(proposal)
    const state = binding ? this.bind(binding, now) : "ignored"
    if (!ref) return state
    const { kind, number, id } = ref
    if (this.one("SELECT seq FROM events WHERE kind=? AND id=?", kind, id)) return "duplicate"
    let issue
    if (kind === "issue" || discussion) {
      issue = number
      this.exec("INSERT OR IGNORE INTO branches(issue) VALUES(?)", issue)
    } else {
      const pull = this.pull(number)
      if (pull?.closed) return "closed"
      issue = pull?.topic ?? null
      if (issue) this.exec("INSERT OR IGNORE INTO branches(issue) VALUES(?)", issue)
    }
    if (issue && this.branch(issue).phase === "closed") return "closed"
    const consent = this.consent(ref, created, confirmation)
    this.exec("INSERT INTO events(issue,kind,number,id,created,expires,consent) VALUES(?,?,?,?,?,?,?)",
      issue, kind, number, id, created, now + retention, consent)
    if (!issue) return "awaiting_pr"
    return this.queue(issue, now, kind === "issue")
  }

  retire(branch, now) {
    if (branch?.owner) this.exec("INSERT OR REPLACE INTO retired VALUES(?,?)", branch.owner, now + retention)
  }

  release(branch, now, completed) {
    this.retire(branch, now)
    const issue = branch.issue
    if (completed) this.exec("UPDATE events SET done=1 WHERE issue=? AND done=0", issue)
    this.exec("UPDATE branches SET phase=?,owner=NULL,generation=NULL,due=NULL WHERE issue=?",
      completed ? "idle" : "paused", issue)
    if (!completed && this.pending(issue, branch.sent)) this.queue(issue, now, false)
    else this.detach(issue, now, !completed)
  }

  session({ session, action, seen }, now) {
    const owner = sessionKey(session)
    if (!owner || !["attach", "read", "finish", "abort", "check"].includes(action) ||
        !Number.isSafeInteger(seen) || seen < 0) return { state: "invalid" }
    const branch = this.one("SELECT * FROM branches WHERE owner=?", owner)
    if (!branch) {
      if (action !== "attach" || this.one("SELECT session FROM retired WHERE session=?", owner)) {
        return { state: "revoked" }
      }
      if (this.one("SELECT issue FROM branches WHERE phase='launching' LIMIT 1")) return { state: "starting" }
      return { state: "unmanaged" }
    }
    if (branch.due <= now || action === "abort") {
      this.release(branch, now, false)
      return { state: "revoked" }
    }
    if (seen > branch.sent) return { state: "invalid" }
    const rows = this.exec("SELECT * FROM events WHERE issue=? AND done=0 AND seq>? ORDER BY seq LIMIT ?",
      branch.issue, seen, batchSize)
    if (action === "finish" && !rows.length) {
      this.release(branch, now, true)
      return { state: "finished" }
    }
    const cursor = rows.at(-1)?.seq ?? seen
    if (action !== "check" && (cursor > branch.sent || branch.due < now + lease - 60_000)) {
      this.exec("UPDATE branches SET sent=MAX(sent,?),due=? WHERE issue=?", cursor, now + lease, branch.issue)
    }
    const refs = rows.sort((a, b) => a.created - b.created || a.seq - b.seq).map(reference)
    const targets = this.publications(branch.issue, cursor)
    return { state: "active", cursor, refs, targets, more: Boolean(this.pending(branch.issue, cursor)) }
  }

  reserve(now) {
    this.exec("DELETE FROM events WHERE expires<=? AND (" + expirable + ")", now)
    this.exec("DELETE FROM retired WHERE expires<=?", now)
    const jobs = []
    for (const branch of this.exec("SELECT * FROM branches WHERE due<=? ORDER BY due LIMIT 8", now)) {
      const issue = branch.issue
      if (branch.phase !== "queued") {
        this.release(branch, now, false)
        continue
      }
      const first = this.pending(issue)
      if (!first) {
        this.release(branch, now, true)
        continue
      }
      const generation = crypto.randomUUID()
      const attempt = branch.attempt + 1
      this.exec("UPDATE branches SET phase='launching',due=?,generation=?,attempt=?,sent=(SELECT MAX(seq) FROM events WHERE issue=? AND done=0) WHERE issue=?",
        now + 90_000, generation, attempt, issue, issue)
      jobs.push({ issue, generation, attempt, ref: reference(first) })
    }
    return jobs
  }

  settle(job, result, now) {
    const branch = this.branch(job.issue)
    if (!branch || branch.generation !== job.generation || branch.phase !== "launching") {
      const owner = sessionKey(result.session)
      if (owner) this.retire({ owner }, now)
      return "superseded"
    }
    const owner = sessionKey(result.session)
    if (result.state === "started" && owner) {
      this.exec("UPDATE branches SET phase='active',due=?,owner=? WHERE issue=?", now + lease, owner, job.issue)
      return "started"
    }
    if (result.state === "queued") {
      this.exec("UPDATE branches SET phase='queued',due=? WHERE issue=?", now + result.delay, job.issue)
      return "retry"
    }
    this.exec("UPDATE branches SET phase='paused',due=NULL,generation=NULL WHERE issue=?", job.issue)
    this.detach(job.issue, now, true)
    return "paused"
  }

  next() {
    const active = this.one("SELECT MIN(due) AS deadline FROM branches").deadline
    const events = this.one("SELECT MIN(expires) AS deadline FROM events WHERE " + expirable).deadline
    const retired = this.one("SELECT MIN(expires) AS deadline FROM retired").deadline
    const times = [active, events, retired].filter(n => n !== null)
    return times.length ? Math.min(...times) : null
  }
}
