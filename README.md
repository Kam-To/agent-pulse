# Agent Pulse

**Find a local coding session, see what changed, and pick up where you left off.**

One CLI for **Codex**, **Antigravity CLI** (`agy`), and **DeepSeek Harness** (`dsh`). Discover sessions you started in other clients, read recent messages, or stream changes as JSON Lines. Observation runs locally without a model call.

[简体中文](README.zh-CN.md) · [Install](#install) · [Agent support](#agent-support) · [Quick start](#quick-start) · [Automation](#automation)

## Install

### Ask your coding agent

Paste this into a coding agent with terminal access.

```text
Install Agent Pulse from https://github.com/Kam-To/agent-pulse for my user account.
Check for an existing agpulse command first. Prefer uv tool install from Git.
If uv is unavailable, use a dedicated Python virtual environment.
Verify with agpulse --help and agpulse list --json. Report the executable
path, available clients and session counts only. Keep session data local.
Do not change client settings, start the daemon or send any messages.
```

### Install it yourself

With Git and [uv](https://docs.astral.sh/uv/) installed, run the following in your terminal.

```bash
uv tool install "git+https://github.com/Kam-To/agent-pulse.git"
agpulse --help
```

If your shell cannot find `agpulse`, add the directory printed by `uv tool dir --bin` to your `PATH`.

<details>
<summary>Install from source or try it without installing</summary>

```bash
git clone https://github.com/Kam-To/agent-pulse.git
cd agent-pulse
./agpulse --help
```

To install in a virtual environment, run these commands from the checkout.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install .
agpulse --help
```

</details>

**Requirements** · Python 3.10+ and a Unix system with Unix domain sockets and `flock`. Tested on macOS. Python 3.14+ reads compressed dsh logs directly. Earlier versions need `zstd` on `PATH` for those logs. Agent Pulse uses your existing clients and sign-ins. Install only the clients you use.

## Agent support

| Capability | Codex | Antigravity CLI | DeepSeek Harness |
| --- | --- | --- | --- |
| Discover, read and watch local sessions | Yes | Yes | Yes |
| Create a session | `codex exec` | Print mode | Headless mode |
| Send to an existing session | Window, app-server or queue | Conversation ID | Session ID |
| Resume unfinished work | `codex exec resume` | Conversation ID | Session ID |
| Stop a task launched by Pulse | Yes | Yes | Yes |
| Stop work launched elsewhere | If the local app server controls the turn | Unsupported | Unsupported |
| Detect approval or input requests | Live status flags | When the index reports them | Unavailable |

Availability depends on the records each client keeps. An indexed session can have an empty transcript. A successful reply confirms the CLI turn completed. An open desktop window may refresh separately.

## Quick start

### Find the right session

```bash
agpulse list --limit 10
agpulse list --workspace "$PWD" --json
agpulse list --agent agy --include-children
```

Sessions appear in order of most recent activity. By default, Pulse hides archived Codex threads and recognized child sessions. `--include-children` adds child sessions. A workspace path includes its subdirectories. A bare name matches a directory name.

Copy a session key from the list and replace the example below. Short, unique ID prefixes work in the terminal. Use the full `key` from JSON in scripts.

```bash
agpulse read codex:01234567 -n 6
agpulse watch --session codex:01234567 --initial
```

`read` returns the latest 10 visible messages by default, including progress updates and final answers. Empty transcripts return `messages: []` and `has_messages: false`. `watch` starts with a baseline and prints changes until you press Ctrl+C. Add `--initial` to include the baseline or `--once` to print one snapshot and exit.

### Read a specific turn or follow new messages

```bash
agpulse read codex:01234567 --turn "$TURN_ID" --json
agpulse read codex:01234567 --since "$NEXT_CURSOR" -n 20 --json
agpulse read codex:01234567 --since start -n 20 --json
```

- **Exact turn.** Use the full `turn_id` from a Codex or dsh receipt. `--turn` returns the last N visible messages of that turn (default 10). It fails if there are none. It never substitutes the newest answer. Codex progress messages may have `phase: commentary`. For agy, the message's `turn_id` is the explicit input's local `step_index` when available, not its session timestamp. Messages without an identifiable turn have a null ID.
- **State.** Under `--turn`, `turn_id` and `turn_state` describe the requested turn. `latest_turn_id`, `state` and `delivery` describe the current session. Historical status is `unknown` when unavailable. A completed turn can still report a failed test.
- **Incremental read.** Save the opaque `next_cursor` from a successful JSON read. Pass it as `--since` to read strictly after the last returned message, oldest first. A normal read starts at the latest N messages. Use `--since start` to replay from the beginning. A cursor from `--turn` follows the whole session after that page. The two flags are mutually exclusive.
- **Pagination.** While `has_more` is true, continue with the returned cursor. Save it only after processing the page. An empty poll returns `messages: []` and preserves the cursor. Replaying an earlier cursor is safe and can return the same messages. No server or saved read state is required.
- **Recovery.** Cursors are bound to a session and a visible record. If that record is missing or changed, the command fails. Inspect the session before choosing a new baseline. Codex seeks into JSONL or queries the local SQLite history. agy and dsh may scan preceding records to recover turn boundaries.

### Start or continue work

```bash
agpulse create codex -w "$PWD" "Explain the failing test without editing files" --json
agpulse create agy "Summarize this project's README"
agpulse create dsh "Review the test plan" --dry-run
```

`create` runs the first turn and returns the new session ID and reply. It uses the current directory unless you pass `-w`. You can also select the client with `--agent`. To see a new ID while the first turn is running, run `agpulse list` in another terminal.

```bash
agpulse send codex:01234567 "The test server is back. Rerun the check." --dry-run
agpulse send codex:01234567 "The test server is back. Rerun the check." --json
agpulse resume agy:89abcdef
printf '%s' 'Continue the last test' | agpulse resume dsh:session-12345678 - --timeout 180
```

- **Send** adds a specific instruction to an existing session. For Codex, Pulse checks the input against a new turn and its final answer.
- **Resume** starts a new turn in the original workspace. Without a message, it asks the agent to continue unfinished work within the existing authorization and report back if it needs input or has finished. The default prompt and CLI help are currently in Chinese. Pass your own prompt to choose the language.
- **Target selection** requires an existing workspace and an idle or ended main session. Pulse rejects busy, waiting, unknown or ambiguous targets. Use a full ID or at least six unique prefix characters after any `session-` or `cmhub-` prefix. Avoid concurrent sends to the same session.

> [!IMPORTANT]
> `create`, `send` and `resume` use the client's configured model and tool permissions. They can incur charges and change files. Codex uses `--skip-git-repo-check` for non-interactive creation and explicit resume, so choose a trusted directory. Preview targets with `--dry-run`. A message may appear in process arguments even when Pulse reads it from stdin.

### Stop a turn

```bash
agpulse stop dsh:session-12345678 --dry-run
agpulse stop dsh:session-12345678 --json
```

Pulse interrupts the managed CLI process or requests an interrupt for a specific Codex thread and turn. It preserves session history. Stopping a turn cannot undo changes or guarantee that independent background tools have stopped. Pulse never guesses a target from a process name or directory.

## Automation

### Route a message and check it later

```bash
agpulse send codex:01234567 "Rerun the check" --dry-run --json
agpulse send codex:01234567 "Rerun the check" --message-id check-42 --json
agpulse receipt check-42 --json
```

The session's `state` describes work. The `delivery` object in list, read and watch describes reachability. `availability` is `blocked`, `live` (a direct route was observed), `unconfirmed` (only a queue attempt is available) or `resumable` (agy/dsh CLI). `originator` records the creator. On macOS, `host: desktop` can also come from a bundled Codex process holding the thread's writer file. Only a positive IPC response identifies a specific `window_owner`. Desktop IPC is version dependent. List and shared snapshots probe up to 40 recent Codex sessions for windows. Use standalone `read` for older targets. `--files-only` skips live probes.

Codex `send --route auto` prefers the owning GUI window, then a loaded idle app-server thread, then `codex queue --resume`. Pin `--route gui`, `--route app-server` or `--route queue` to require one path. A direct route must still match before sending. Pulse never resends through a different route after an uncertain handoff. Queue acceptance does not guarantee execution or a visible window refresh.

Use a unique, non-sensitive `--message-id` for each logical **send** (1–128 letters, digits or `._:-`, starting with a letter or digit). Without one, each invocation gets a new UUID. Reusing the same ID, target and exact input returns the stored status with `duplicate: true`. Changing the input or target under that ID fails. This applies across processes sharing the same `AGPULSE_HOME`. It does not deduplicate `resume` or `create`.

The private `deliveries.sqlite3` in `~/.agpulse` stores IDs, input hashes and delivery metadata. Receipts omit prompts and replies. For pending Codex sends, `receipt` checks new rollout events on demand. Direct sends use the acknowledged turn or client ID. Queue recovery uses a unique matching input after the recorded offset, so concurrent identical messages can be ambiguous. Inspect `read` if unsure. No daemon is required. Records remain until removed.

### Share a watcher

```bash
agpulse daemon start --interval 3
agpulse daemon status --json
agpulse list --daemon
agpulse watch --daemon --initial --json
agpulse daemon stop
```

Multiple subscribers share one scan. `agpulse daemon` defaults to `start`. Use `daemon run` for a foreground process. Stopping the daemon leaves agent tasks running. It does not start at login.

The daemon sets the polling interval for subscribers and serves the default main-session view. For `--files-only` or `--include-children`, run `list` or `watch` directly. The service holds the latest snapshot in memory and uses a private Unix socket under `~/.agpulse` (override with `AGPULSE_HOME`, mode `0700`). Use the same directory when starting and stopping a task.

<details>
<summary>Watch events and delivery receipts</summary>

`agpulse watch --json` emits one JSON object per line. Each carries `event`, observation time `timestamp`, and session fields `key`, `agent`, `id`, `title`, `cwd`, `updated_at`, `state`, `turn_id`, `child` and `delivery`. JSON timestamps use UTC. Terminal times use local time. Warnings go to stderr.

| Event | Meaning |
| --- | --- |
| `session.snapshot`, `session.created`, `session.removed` | Initial record, entry into the filtered view, or departure from it |
| `session.updated`, `session.idle` | A record changed or the client became idle |
| `turn.started`, `turn.resumed` | Execution started or resumed after waiting |
| `turn.completed`, `turn.interrupted`, `turn.failed` | The latest turn ended |
| `approval.requested`, `input.requested` | The client reports a pending decision |

Polling defaults to three seconds. Each scan emits at most one change per session. A new turn ID can signal another completion even if both snapshots show `completed`. Intermediate changes may be missed. There is no offline replay. Pulse does not infer project completion or a dependency on another person from chat text.

For `create`, `send` and `resume`, the default timeout is 120 seconds. Set `--timeout` to 1–86400 seconds. JSON receipts include the target and, when available, `reply`, `queue_id` or `turn_id`.

| Status | What to do |
| --- | --- |
| `dry_run`, `completed` | Review the preview or the completed turn. |
| `started` | A new turn was observed or acknowledged. Check its final state with `receipt`. |
| `refused` | The selected route disappeared before sending. Recheck the target. |
| `queued`, `unknown` | Check `read` or `watch` before retrying. A queued prompt may still run, even after a later resume. Pulse never retries automatically. |
| `failed`, `interrupted`, `error` | Check the client and the session before continuing. |
| `stopped`, `interrupt_requested` | For `stopped`, the managed process exited or the turn stopped. For `interrupt_requested`, verify the final state with `watch`. |
| `unsupported`, `not_running` | Use the original client or check whether the task has already ended. |

The four action commands return exit code 0 for `completed`, `dry_run`, `stopped` and `interrupt_requested`. Other outcomes return a nonzero code.

</details>

<details>
<summary>Local data sources and privacy</summary>

| Client | Default directory | Override | Source |
| --- | --- | --- | --- |
| Codex | `~/.codex` | `CODEX_HOME` | JSONL rollouts and read-only SQLite indexes. The local app server supplies live status for loaded threads unless you use `--files-only`. |
| agy | `~/.gemini/antigravity-cli` | `ANTIGRAVITY_HOME` | `conversation_summaries.db` and `brain` transcripts. The latest user input time or step identifies the turn. |
| dsh | `~/.dsh` | `DSH_HOME` | Latest `session[.vN].jsonl[.zstd]` per session directory. Tested with v4. A missing end record and a released writer lock can indicate an interrupted turn. |

File-based Codex and dsh activity becomes `unknown` after 30 minutes without updates. Client storage formats may change. Treat output as private. Even a session title may contain part of the first message. The reader excludes reasoning fields, system instructions and tool calls by default.

</details>

## Development

```bash
python3 -B -m unittest discover -s tests -v
```

Tests use temporary directories and synthetic records. The integration tests need local Unix sockets.
