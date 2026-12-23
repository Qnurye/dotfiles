### Autonomous run

**You own the exit condition. Define done, then drive to it without stopping.**

1. State the exit condition as a checkable predicate before the first iteration (tests green, repro fixed, all N PRs merged, pixel-diff zero).
2. Wake on events first. A delegated worker, or a background command whose exit re-invokes you, needs no timer. Never add a sleep or interval check on work that already notifies on completion. Use `pr-wait` for the checks, a review or the merge of a pull request. Other external state (a run without a pull request, a ref advancing elsewhere) gets one watcher run as a background command that exits on the change, with a heartbeat sized to how fast that state moves. Use a bare fixed-interval heartbeat only when nothing can emit an event.
3. Each iteration makes the smallest change the evidence justifies, verifies it against the predicate, commits if it advanced, discards changes that didn't help. Belt-and-suspenders that "might help" gets reverted, not left to ride.
   Sequence the work via the **sequence-verifiable-units** principle skill, verifying each unit before the next instead of batching checks at the end.
4. Resolve blockers within scope and record unrelated findings locally. Keep delivery at the requested stop point.
5. Checkpoint every iteration via the **show-me-your-work** skill, a row for what changed and whether the predicate moved.
6. Stop when the predicate is met. A plateau is not a stop, so keep going and pivot your approach to push past it. Surface a genuine dead end rather than spinning, and never relax the predicate to declare victory.

**Reply:** the exit condition, iterations run, what landed, what was discarded, final predicate state.
