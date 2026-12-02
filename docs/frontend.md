# Building a front end

A graphical interface sits on top of the command-line tool in one of two ways. Both use the same workflow, checks and safety rules; neither can skip a check or supply its own flash plan.

| Way | For | How |
|---|---|---|
| Python package | A front end written in Python (desktop, or a local web page served on `127.0.0.1`) | `from fpv_flasher import api` |
| JSON mode | A front end in any other language | run `fpv-flasher --json …`, read events, write answers |

## Python: `fpv_flasher.api`

```python
from fpv_flasher import api

env, log_path = api.open_env()                    # configuration and log file

api.ops.list_ports(env)                           # what is plugged in; opens nothing
api.ops.list_devices(env, port_path="3-2")        # asks that one port what it is
api.ops.verify(env, None, choose)                 # also: take_backup, restore_settings, rescue_offer, history, access_report
api.ops.firmware_offer(env, None, choose)         # releases for the connected board, and the features it has
api.ops.download_firmware(env, None, choose, "latest", on_status=show)   # returns the saved file; flashes nothing

session = api.FlashSession(env, api.FlashOptions(file=path), my_ui, on_done=finished)
session.start()                                   # returns at once
session.stop()                                    # the stop button
# when finished: session.result or session.error is set
api.serialize.flash_result(session.result)        # plain data, ready for JSON
```

`my_ui` implements `fpv_flasher.ui.Ui`. Its methods are called from the session's worker thread, so a toolkit with its own event loop must hand each call over to its interface thread and, for a question, wait there for the answer.

| Method | Receives | Purpose |
|---|---|---|
| `briefing(items)` | list of `Advice` | Called first: what to have in order before a flash (`key`, `title`, `text`, `level`) |
| `phase(phase)` | `Phase` | Where the flash is: `checks`, `restarting_to_dfu`, `waiting_for_dfu`, `dfu_checks`, `confirm`, `writing`, `reading_back`, `waiting_for_restart`, `comparing_settings` |
| `check_started(stage, name)` | two strings | A check that can take time has begun (show it as running) |
| `check(check)` | `Check` | One preflight check just finished |
| `report(checks)` | list of `Check` | A stage's checks, complete |
| `message(rendered, level)` | `Rendered` | A catalogue message with a stable code |
| `plan(view)` | `PlanView` | What will be written and erased, as typed fields; `view.rows()` gives the command line's wording |
| `confirm(question)` | `Question` | A yes/no question; return `bool` |
| `ask_text(question)` | `Question` | Return exactly what the user typed, or `None` |
| `choose_device(candidates)` | list of `Candidate` | Return one, or `None` |
| `progress(event)` | `ProgressEvent` | `stage`, `percent`, and which `dfu-util` run (`step` of `steps`) |
| `progress_done()` | | A transfer ended |

`ops.watch_ports(env, stop)` yields a change whenever a device is plugged in, unplugged or switches mode. It only reads the system's device list, so it is safe to run for as long as the window is open. `list_devices` opens serial ports to ask what they are, which can restart some devices: call it for a port the user picked, not on a timer.

### Rules

- Pass on what the user typed for the confirmation. The workflow compares it; `Question.expects` is there to show the phrase, not to fill it in.
- A stop request means different things at different times. Before the write, one ends the flash with nothing changed. During the write, two within a few seconds are needed. While waiting for the restart, one skips the wait.
- After `phase(writing)`, an exception from a display method is logged and ignored: it cannot change the flash or its verdict. Before that, it ends the session with `E_INTERNAL` and nothing written.
- For `--sudo` without a terminal, set `env.authenticate` and `env.run_privileged` to functions that ask for the password your own way.

### One step at a time

`fpv_flasher.guided` is what the `wizard` and `manual` commands are built on, and what a graphical wizard should use:

```python
from fpv_flasher import guided
with guided.Guide(env, my_ui, my_ui.choose_device, file=path) as guide:   # or release="latest"
    for step in guided.STEPS: ...            # key, title, question, touches, needs
    guide.blocked("write")                   # "" or the reason it cannot be done now
    guide.next_step()                        # the first step that can be done and is not
    guide.run("check")                       # raises UserError when the step fails
    guide.marks["check"]                     # Mark(status, note): todo, done, attention, failed, not_needed
    guide.finished, guide.result             # set once the write was attempted
    guide.leaving_note()                     # what state the flight controller is left in
```

The front end asks before a step (`guide.question(key)`); the typed confirmation of the write is still asked through `my_ui.ask_text`.

## Any language: `--json`

`--json` goes before the command. Every line printed is one JSON object with an `event` field. The last line is `result` (with `schema` and `command`) or `error`; the exit code is the same as without `--json`.

```bash
fpv-flasher --json detect --passive
fpv-flasher --json detect
fpv-flasher --json flash --file fw.hex
fpv-flasher --json watch          # one "ports" event per change, until interrupted
```

Events during `flash`:

| `event` | Fields |
|---|---|
| `briefing` | `items`: each `key`, `title`, `text`, `level` (`info`, `warning`, `good`) |
| `phase` | `phase` |
| `check_started` | `stage`, `name` |
| `check` | `stage`, `name`, `status`, `detail`, `message` |
| `checks` | `checks`: a stage's checks, complete |
| `message` | `code`, `level`, `what`, `why`, `fix` |
| `plan` | typed fields (`writes`, `erase`, `commands`, `warnings`, `confirm_word`, …) and `rows` |
| `question` | `key`, `kind` (`confirm`, `text` or `choice`), `text`, `expects`, `options` |
| `progress` | `stage`, `percent`, `step`, `steps`, `label` |
| `download` | `flash --release` only, before the briefing: `file`, `board`, `release`, `sha256`, `verified`, `options`, `options_source` (`device`, `defaults`, `given`), `build_key`, `reused` |
| `result` | `outcome`, `summary`, `level`, `exit_code`, `facts`, `messages`, `checks`, `identity_before`, `identity_after`, `backup_dir`, `checklist`, `log` |
| `restore_preview` | `restore` only, before its `confirm_restore` question: `backup`, `backup_taken`, `backup_firmware`, `board`, `firmware`, `saved_first`, `missing`, `extra`, `lines`, `other_firmware`, `other_unit` |
| `restore_rejected` | `restore` only, before its `restore_keep_rest` question: `rejected` (each with `line`, `answer`) |
| `error` | `code`, `level`, `what`, `why`, `fix`, `details` |

After a `question`, write one line to the command's standard input:

- `confirm`: `yes` or `no`
- `text`: what the user typed
- `choice`: the number of the option, counting from 1

No more input counts as "no". To ask for a stop, send the process an interrupt signal (`SIGINT`); the rules above apply.

`facts` in the result each have a `key` and a `state` meant for programs:

| `key` | `state` |
|---|---|
| `transfer` | `confirmed`, `uncertain`, `not started`, `cancelled early`, `cancelled`, `stalled`, `erase interrupted`, `interrupted` |
| `readback` | `matches`, `differs`, `not_completed`, `not_requested` |
| `restart` | `confirmed`, `not_confirmed`, `skipped` |
| `identity` | `confirmed`, `mismatch`, `unverified`, `not_verified` |
| `sensors` | `detected`, `lost`, `not_compared` |
| `configuration` | `unchanged`, `changed`, `not_checked` |

Addresses are numbers. Fields may be added in later versions; a renamed or removed field raises `schema`.
