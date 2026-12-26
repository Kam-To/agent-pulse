# Agent Pulse

Agent Pulse is local infrastructure for discovering, observing and continuing existing coding sessions. Keep business workflow, model selection, IM integration and routing between people in the caller.

## Design principles

- Keep the Python 3.10+ core standard-library only. A checkout must work immediately with the user's existing clients. No Pulse account, cloud service, registration, hooks or daemon required.
- Preserve passive access to existing history, including sessions created outside Pulse. Keep monitoring local and read-only. Never start clients, load threads, run inference, change settings or install hooks during discovery or dry runs.
- Keep the daemon and any future hooks opt-in. A missing or incompatible optional transport must leave file-only observation usable.
- Keep one CLI and stable machine-readable results across clients. Expose differences honestly. Separate observed activity, current reachability, handoff, execution and completion.
- Target the exact session and workspace. Never silently switch threads, create a replacement, override approvals, or steer a busy turn. Only explicit lifecycle commands may change client state.
- Give each logical send a stable ID. Claim it durably before transport I/O. Treat ambiguous handoffs as potentially delivered. Reconcile evidence before any retry. Keep credentials, prompts and replies out of the delivery ledger.
- Use isolated fixtures and fake clients for tests. Before a live smoke test, confirm the destination is a dedicated, authorized test thread. No business messages, other users' sessions or client configuration changes.

## Verification

Run `python3 -B -m unittest discover -s tests` from the repository root. Update README.md and README.zh-CN.md together when changing CLI behavior. Preserve existing JSON fields and document new status values and limitations.
