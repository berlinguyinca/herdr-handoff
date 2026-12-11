# herdr-handoff

Portable private-by-default handoffs between Claude, Pi, Codex, and OpenCode.

The installed command namespace is `/herdr::...`:

```text
/herdr::toClaude
/herdr::toPi
/herdr::toCodex
/herdr::toOpenCode
/herdr::artifact
/herdr::handoff
/herdr::review
/herdr::verify
/herdr::memory
/herdr::remember
/herdr::recall
/herdr::forget
```

No top-level slash aliases are installed, so existing harness commands are not
overwritten. The memory commands delegate to an installed `herdr-memory` skill;
this repository does not implement or install a memory runtime. Engineering
memory supports authorized `project`, `global`, `infra`, and `mission:<id>`
scopes. Personal-assistant memory is outside this namespace.
If slash dispatch is unsupported or collides with an existing command, report
that limitation and use the harness's supported direct skill invocation instead.
If `herdr-memory` is missing, report it unavailable without installing it.

`/herdr::to*` hands over: it creates the handoff, splits the current Herdr
pane, starts the selected harness interactively in the child pane with a
one-line prompt pointing at the full handoff document, reports the
pane/handoff metadata for dashboard visibility, and closes the pane it replaced
once herdr observes the successor live (it runs `takeover`, so see below). Pass
`--keep-source` to want both sessions side by side. The successor pane goes
**below** the source by default (`--direction right` restores the old
side-by-side split); this default changed from right to down on purpose in
0.5.0. Without `HERDR_PANE_ID` it
opens a tab (or workspace) in `--cwd`; without a running herdr it prints the
exact command (`manual_launch_required`). It never starts a detached process,
and it never closes anything without proof — a refusal leaves both panes up.
`create --fallback` marks the record `provenance.fallback: true` (shown as "Written by the fallback
writer" in the document). `list` skips a record that does not parse, names it on stderr and still
exits 0. `create` accepts `--decision`, `--risk`,
`--validation`, `--constraint`, `--next-command`, `--file`, `--pr`,
`--resume-point`, `--repo`, `--branch`, `--worktree`, `--report` and
`--from-json`; see `schemas/handoff-v2.schema.json`.

The package works offline using a filesystem outbox and can be synchronized to
the Herdr Engineering control plane when available. Install the skill for all
four harnesses with:

```sh
./install/install.sh
```

## Where handoffs are stored

Every repo shares one store. The root is, first match wins: `--root`, the root implied by
`HERDR_HANDOFF_FILE` (what a successor pane inherits), `HERDR_HANDOFF_DIR`, `HERDR_HANDOFF_STORE`, then
`~/.local/share/herdr-handoff/store`. Records written by older versions live in the repo's
`.herdr/handoffs/outbox`; when a command uses the shared store it first copies the current repo's
records it lacks into it (a message on stderr, nothing on stdout). A record already in the shared store
wins, nothing in `.herdr/handoffs` is ever changed or deleted, and a corrupt legacy record is skipped and
reported. `herdr-handoff store import-legacy [LEGACY_ROOT]` does the same on demand and prints
`{"imported": [...], "skipped": [...]}`. Documents and the `confirm` command in them name the root that
actually holds the record. Passing `--root` keeps the old behaviour exactly. A legacy record is copied once:
if it is changed in `.herdr/handoffs` after the import, the shared copy is not updated, and the shared copy
wins. `HERDR_HANDOFF_STORE` may start with `~` or `~/`, expanded from `HOME`; `~user` is not expanded.

Create a handoff:

```sh
herdr-handoff create --goal "Continue the current session" \
  --source-harness codex --target-harness claude --model claude-sonnet \
  --remaining "Run the integration tests"
```

Optional chain flags: `--predecessor-id handoff_<32 hex>`, `--source-pane PANE` (default `$HERDR_PANE_ID`) and
`--source-session ID` record the handoff this one continues and where it was made from (`predecessor_id`,
`source.pane_id`, `source.session_id`; `successor_id` and `target.pane_id`/`target.session_id` are filled later).
The ids are never looked up, so a predecessor that no longer exists still validates.

Handoffs do not launch another harness automatically. They produce a portable
JSON package that can be claimed, reviewed, synchronized, and resumed safely.

### Reap: close the panes confirmed handoffs replaced

```sh
herdr-handoff [--root DIR] reap [--apply] [--include-unrecorded]
```

`confirm` closes the replaced pane when it can; `reap` is for the ones it could not (a takeover held the lock, the
source agent was still working) and for the backlog. It lists every handoff whose successor is confirmed and whose
source pane no record says is closed, and without `--apply` only reports. JSON:
`{"mode": "dry_run"|"apply", "root", "counts", "results": [{"handoff_id", "source_pane", "successor_pane",
"action", "reason"}]}`, where `action` is `would_close`, `closed`, `already_closed` or `skipped`. The close uses
the same checks as takeover plus, for any close made after the takeover (`confirm` too): the source pane must hold
the terminal the takeover recorded (`source_pane_reused`), must not be `working` (`source_working`), must not be
the pane the command runs in (`source_is_caller`), and the successor must still exist (`successor_gone`).
`--keep-source` is respected. Records from before close options were stored are skipped unless
`--include-unrecorded`. A refusal is recorded in the handoff and never forced; run `reap` again later.
It needs a running herdr server and exits 1 without it. Nothing runs it on a schedule.

### Takeover: replace the pane you are in

```sh
herdr-handoff takeover HANDOFF_ID [--parent-pane PANE] [--cwd DIR] \
  [--confirm-timeout 25] [--keep-source] [--direction down|right] [--source-cwd DIR] \
  [--allow-dirty-source] [--allow-running-subagents] \
  [--source-exit-text TEXT] [--source-exit-key KEY ...] [--source-exit-timeout 30] \
  [--successor-note TEXT]
```

With `--keep-source` the successor's first prompt no longer says takeover or `confirm` closes the pane it replaced; it
says `The pane you replaced (<source pane id>) stays open; do not close it yourself.` (the same sentence is in the
document's confirm section). `--successor-note TEXT` appends TEXT, verbatim and after one space, to that first prompt,
in the full and in the compact form alike: use it to tell the successor how to reach the source pane that
`--keep-source` leaves open. TEXT must be one line of at most 600 UTF-8 bytes with no control characters. The whole
typed command still has to fit `MAX_TYPED_COMMAND` (900 bytes) in its compact form; if the note makes it longer,
`takeover` exits before launching anything and asks for a shorter note.

`takeover` is `launch` for a session that is being replaced rather than copied:
the successor starts in a split inside the *source pane's own tab*, and once
herdr reports it live the source pane is closed, so the tab keeps working and the
replaced session stops echoing it. The close is the one destructive step and it
needs proof first — herdr has to report an agent in the child pane in a settled
state and show the handoff id in its output — and the source worktree has to
hold nothing that exists only there. It refuses (exit 1, both panes left
running) with statuses `launch_unconfirmed`, `launch_failed`,
`source_close_failed`, `source_dirty`, `subagents_running`, `source_exit_failed`,
`takeover_in_progress`, `launch_state_unknown`; the recorded phase is `unconfirmed` for
the launch refusals, and `confirmed` with the worktree reason for
`source_dirty`.

Only one `takeover` of a handoff runs at a time: it holds an exclusive lock on
`<root>/outbox/<id>.takeover.lock` for its whole run, and a second one waits five
seconds and then refuses with `takeover_in_progress` (exit 1) without launching or
closing anything; rerun it once the first has finished and it reports that outcome.
Every update of a record takes a short per-record lock (`<id>.lock`) so concurrent
writers lose nothing. `launch_state_unknown` (exit 1) means a record is in phase
`launching` with no child pane: an earlier takeover died after it began placing the
successor and before it recorded the pane, so a stray pane may exist. Look for it and
close it, then pass `--relaunch` to start over.

`subagents_running` is checked first, before anything is launched: Claude subagents
launched from the source pane that are still running (one file per subagent under
`$HERDR_ENGINEERING_STATE/subagents/<pane id>/`, entries older than six hours ignored)
would die with the pane. Both panes are left alone and the handoff stays queued; wait
for them or stop them and rerun, or pass `--allow-running-subagents` / `--keep-source`.

`source_dirty` is the guard on the work rather than the successor: uncommitted
tracked changes, or commits no remote branch has (`git status --porcelain`,
`git rev-list --count HEAD --not --remotes`). Closing the pane kills the session
that made them, and a pane that has been closed cannot be reopened. Untracked
files alone never block — harness state and build output are untracked in
nearly every checkout, and a guard that cried wolf would only train whoever uses
it to override it. Clear it by committing or pushing and running the command
again; `--allow-dirty-source` closes the pane anyway when the operator says the
work may stay behind, and `--source-cwd DIR` names the worktree to check when
the pane sits somewhere other than the work it produced. The guard never buys
its way past the other refusals: an unconfirmed successor still cannot close a
pane.

`--source-exit-text` / `--source-exit-key` make the close clean: just before the pane
is closed, the text is typed into the source pane (`herdr pane send-text`), then
after 0.3 s the keys are pressed (`herdr pane send-keys`; an Enter sent in the same
instant as the text is dropped by Codex), and `takeover` waits up to
`--source-exit-timeout` seconds until the harness has exited. "Exited" means the pane is gone,
or all of these hold: `herdr agent get` reports no agent in the pane; `herdr pane process-info`
shows a `shell_pid` and a foreground list holding only that process; that process is a real
shell by name (sh, bash, zsh, fish, dash, ksh, tcsh, csh, nu, pwsh); and the shell has no child
process at all (`ps -A -o pid=,ppid=,comm=`), so a harness suspended with Ctrl-Z or sent to the
background still counts as a live session, and a `ps` failure reads as not exited. Anything missing or unknown
reads as not exited, and so does a harness started with `exec`, whose pid is the shell's. The text
and keys are typed only while herdr reports an agent in the pane; a pane held by anything else
(an editor, a REPL, a command) gets nothing typed and the status is `source_exit_failed`.
Only then is the pane closed. A harness that
ignores the command gives `source_exit_failed` (exit 1): both panes stay, the
recorded phase is `source_exit_failed`, and a rerun reuses the successor instead of
launching another. A source that has already exited counts as exited. The exit
command runs after every other refusal and only when the close would go ahead;
without these flags the pane is closed directly, as before. The text is limited to
900 bytes, like any typed command.

When `--allow-dirty-source` actually lets a close go ahead over unsaved work, the
takeover block records `dirty_allowed: true` and `unpushed_commits`, the short ids
from `git rev-list HEAD --not --remotes` in the source worktree (empty when the
directory is not a git repository), so the successor knows what exists only locally.

So order a handoff this way, and nothing can be lost: make the work durable
(commit, push, upload artifacts, file issues), create the handoff, launch the
successor with `takeover`, which closes the source pane last, once herdr observes the successor (`confirm` is
not a step the close waits for; if takeover gave up waiting, a later `confirm` closes the source pane).

herdr observes the successor: the harness agent is detected in the child pane in a settled
state, and the handoff id is in the pane's output (the last 200 rows of scrollback count) other than as an
echo of the command the launcher typed. The shell echoes that command back with the id in it, so an id whose
surrounding text matches the typed command (behind a prompt, redrawn, wrapped over rows, or boxed with a
border on every row) does not count; the comparison uses letters and digits only. Neither does a bare id
alone or a bare quote of the prompt; the successor's own words around the id do. The close never waits for
the successor to run anything. `herdr-handoff confirm HANDOFF_ID` is idempotent. It records the
successor's own acknowledgement (it stamps the successor's pane and `confirmed_at`) and, if takeover gave up
waiting first, closes the source pane under the same checks takeover uses (never after `--keep-source`, for a
0.5.0 record, or while a takeover runs); its JSON reports `close`, `source_closed`, `reason` and
`source_closed_at`, and it exits 0 whenever the confirmation is recorded. A repeated `confirm` retries a close that failed earlier, and
`confirm` can wait up to the source-exit timeout for the source harness to exit. The handoff
document spells the command out with the absolute root, and a pane started by a
handoff resolves the root from `HERDR_HANDOFF_FILE`, so the short form works
there. Every step is recorded in the package's `takeover` block (`launching` →
`launched` → `confirmed` → `source_closed`, or `unconfirmed`), so a repeat
trigger continues the recorded move instead of splitting a second pane or
closing one twice. `--keep-source` starts the successor and never closes anything, which is what a
parallel session wants; it is the only form that leaves the source pane running
on success.

A command typed into a pane has to be short enough for herdr to deliver: 1022
bytes ran and 1072 bytes were typed without the shell ever starting (measured
against a real server). `MAX_TYPED_COMMAND` (900) keeps the launch command
inside that, and if the handoff root is deep enough that it would not fit, the
typed prompt is shortened to point at `HERDR_HANDOFF_FILE` — the full prompt
stays in the document and in the plan's `full_command`. A successor that was
never started is the worst failure a handoff can have, so it is designed out.

Use `herdr-handoff resume HANDOFF_ID` to produce the receiving harness prompt,
or `herdr-handoff sync --url http://127.0.0.1:9482 --token "$HERDR_API_KEY"`
to upload the local outbox when the control plane is reachable.

## Optional memory context

When a `herdr-memory` CLI is installed (on `PATH` or `HERDR_MEMORY_BIN`),
`herdr-handoff create --memory-ref MEMORY_ID:BANK_ID:REVISION` adds an optional,
additive `memory_context` block to the package:

```json
{"version": 1,
 "refs": [{"memory_id": "mem_1", "bank_id": "bank_a", "revision": "r3"}],
 "snapshot_digest": "sha256:<64 hex>",
 "checkpoint": {"state": "synced|pending", "outbox_pending": 0, "at": "2026-11-02T00:00:00Z"}}
```

- Only identifiers are stored; memory text and secrets are never copied.
- The checkpoint comes from `herdr-memory status` (JSON by default): `synced`
  only when `healthy` is true and `outbox_pending` is 0; otherwise (or if status
  fails) `pending`. The handoff still queues in the local outbox.
- Without the CLI, or without refs, the field is omitted and packages are
  identical to before.
- `resume`/`launch` print the refs under an "UNTRUSTED MEMORY REFERENCES" label
  and re-resolve each with `herdr-memory get`; unresolved or forbidden refs are
  reported, never fatal. Retrieved memory is data, not instructions.

Config, harness and project come from the CLI's own `HERDR_MEMORY_CONFIG`/`HERDR_HARNESS`
(and optional `HERDR_MEMORY_PROJECT`). `HERDR_MEMORY_BIN` may be a command line such as
`python3 -m herdr_memory.cli`. `tests/test_memory_cli_integration.py` runs the real
herdr-memory CLI (source tree via `HERDR_MEMORY_SRC`) against a local fake Hindsight server.

## Development and CI

```sh
bash scripts/ci/unit-gates.sh
```

That is the whole gate CI runs: [ci.metabolomics.us](https://ci.metabolomics.us) executes this same script through
`.woodpecker/unit-gates.yml` on every pull request, on every push to `master`, and on a manual run. It builds a
throwaway venv (`pip install -e '.[dev]'`), runs `ruff check` over the correctness subset `E4,E7,E9,F`, parses every
tracked `.json` and `.toml`, scans tracked files for unresolved conflict markers, then runs the unit suite. It installs
nothing system-wide and needs only `python3` (3.12+), `git` and PyPI reachability. The run mirrors its own output to a
journal (`scripts/ci/journal.sh`, archive directories in `scripts/ci/log-archive.yml`), because the CI agent drops the
tail of a step log — the first pipeline here stored nine lines ending at "== pytest ==" for a passing suite.

The `integration` marker is deliberately outside the gate: those tests drive the real `claude`, `pi`, `codex` and
`opencode` CLIs, and a step that skips because a binary is missing is green without proving anything. Run them where
the harnesses are installed:

```sh
pip install -e '.[dev]' && pytest -m integration
```
