# `rtl9210-flasher`

Zero-root Linux USB BOT flasher, dumper, and config tool for Realtek
RTL9210/RTL9210B bridges.

[![Python](https://github.com/pngdeity/rtl9210-flasher/actions/workflows/python.yml/badge.svg)](https://github.com/pngdeity/rtl9210-flasher/actions/workflows/python.yml)
[![License](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)
[![pre-commit](https://img.shields.io/badge/pre--commit-enabled-brightgreen?logo=pre-commit)](https://github.com/pre-commit/pre-commit)

## Overview

`rtl9210-flasher` speaks USB Bulk-Only Transport (BOT) directly over `libusb`
via `pyusb`, allowing you to inspect, back up, configure, and update Realtek
RTL9210 and RTL9210B enclosures on Linux without root privileges,
`CAP_SYS_RAWIO`, or Windows utilities.

> [!WARNING]
> Flashing enclosure firmware carries brick risk. Always:
>
> - **Back up first** using `rtl9210-flasher dump` before any write operation.
> - **Unmount any filesystems** on the enclosure before running commands; this
>   tool temporarily detaches the kernel `uas`/`usb-storage` driver.
> - **Remove the SSD** before flashing firmware when possible.
> - **Verify power stability** and connect directly to a reliable USB port.
>
> If a flash is interrupted, RTL9210/RTL9210B bridges can generally be recovered
> into ROM/bootloader mode by shorting the SPI flash pins (see the unbrick
> guides referenced in the Station-Drivers and `bensuperpc/rtl9210` docs).

## Documentation

- [docs/PROTOCOL.md](docs/PROTOCOL.md) — USB BOT framing, vendor SCSI CDBs,
  flash map, header layout, TLV format, and two-stage flashing state machine.
- [Contributing guide](CONTRIBUTING.md) — how to propose changes and get them
  merged.
- [AGENTS.md](AGENTS.md) — repository layout, commands, and working conventions.
- [TASKS.md](TASKS.md) — the task queue and how work is claimed.

## Install

### Prerequisites

- Python 3.12+
- `libusb-1.0`
- [uv](https://docs.astral.sh/uv/) (recommended for development and running
  from source)

Development tools on Arch Linux:

- Python 3.12: `pacman -S python`
- uv: `pacman -S uv`
- ruff: `pacman -S ruff`
- mypy: `pacman -S mypy`
- pre-commit: `pacman -S pre-commit`
- gitleaks: `pacman -S gitleaks`
- commitizen: `yay -S python-commitizen`
- yamlfmt: `pacman -S yamlfmt`
- rumdl: `pacman -S rumdl`

```bash
uv sync
```

### Zero-root udev rule

Install the provided rule so members of `plugdev` can access only RTL9210 main
(`0bda:9210`) and golden/recovery (`0bda:9200`) USB nodes without root:

```bash
sudo cp udev/99-rtl9210-flash.rules /etc/udev/rules.d/
sudo udevadm control --reload-rules && sudo udevadm trigger
```

(On systems using `doas`, substitute `doas` for `sudo`.) Ensure your user is in
the `plugdev` group, then replug the enclosure. Remove the rule once finished
if you no longer need direct USB access:

```bash
sudo rm /etc/udev/rules.d/99-rtl9210-flash.rules
sudo udevadm control --reload-rules
```

## Usage

All write commands default to a **dry run**. Destructive operations require
both `--apply` and `--yes`. When more than one matching enclosure is attached,
the CLI refuses ambiguous matches — filter with `--serial`, `--mfr`, `--pid`,
or `--bus`/`--address`.

You can run the CLI via `uv run rtl9210-flasher ...` or
`uv run python -m rtl9210_flasher ...`.

### Inspect and back up

```bash
# List all connected 0bda:9210 and 0bda:9200 bridges
uv run rtl9210-flasher list

# Read-only device info, firmware version, boot mode, JEDEC ID, and TLV config
uv run rtl9210-flasher --serial <SERIAL> info

# Dump header+config, main payload (CRC32-checked), and golden region
uv run rtl9210-flasher --serial <SERIAL> dump --out-dir backups

# Verify currently flashed main payload against a .bin or vendor .zip image
uv run rtl9210-flasher --serial <SERIAL> verify --image /path/to/fw.zip
```

### Two-stage firmware update

```bash
# Optional: verify write and 0->1 internal erase on the erased scratch sector
uv run rtl9210-flasher --serial <SERIAL> write-test --apply --restore

# Stage 1 (while in main mode 2, 0bda:9210): flash golden/recovery firmware
# Preview first (dry run):
uv run rtl9210-flasher --serial <SERIAL> flash-golden --image /path/to/golden.bin
# Apply and reboot into golden mode (0bda:9200, mode 3):
uv run rtl9210-flasher --serial <SERIAL> flash-golden --image /path/to/golden.bin --apply --yes

# Stage 2 (while in golden mode 3, 0bda:9200): flash main firmware
# Preview with optional Linux stability tuning (dry run):
uv run rtl9210-flasher --pid 0x9200 flash-main \
  --image /path/to/main.zip \
  --set ASPMDIS=0x01 \
  --set EN_U1U2=0x00 \
  --set DISK_IPS_THRES=0x00
# Apply and reboot back into main mode (0bda:9210, mode 2):
uv run rtl9210-flasher --pid 0x9200 flash-main \
  --image /path/to/main.zip \
  --set ASPMDIS=0x01 \
  --set EN_U1U2=0x00 \
  --set DISK_IPS_THRES=0x00 \
  --apply --yes
```

Pass `--member <name.bin>` if a `.zip` archive contains multiple matching `.bin`
images.

### Configuration and recovery commands

```bash
# Edit TLV config fields in place while preserving board-specific settings
uv run rtl9210-flasher --serial <SERIAL> set-config \
  --set ASPMDIS=0x01 --set EN_U1U2=0x00 --apply --yes

# Restore the 0x800-byte TLV config block from a raw config or header dump
uv run rtl9210-flasher --serial <SERIAL> restore-config \
  --src backups/header_cfg_0xAC004000.bin --apply --yes

# Issue E3/0x30 DATA-OUT restart and wait for re-enumeration
uv run rtl9210-flasher --serial <SERIAL> restart
```

Common TLV keys tuned for Linux USB link stability:

| Key              | Tag    | Value  | Effect                                |
| ---------------- | ------ | ------ | ------------------------------------- |
| `ASPMDIS`        | `0x13` | `0x01` | Disable PCIe ASPM power-saving states |
| `EN_U1U2`        | `0x1D` | `0x00` | Disable USB U1/U2 link power states   |
| `DISK_IPS_THRES` | `0x15` | `0x00` | Disable idle power-down threshold     |

## Development

Pre-commit hooks enforce formatting and linting. Install them after cloning:

```bash
pre-commit install
pre-commit install --hook-type commit-msg
```

Run checks from the repository root:

```bash
uv run pytest
uv run ruff check . && uv run ruff format --check .
uv run mypy src/
rumdl check .
python3 scripts/audit.py
```

## Task tracking

This project uses [TASKS.md](https://github.com/tasksmd/tasks.md) for agent and
human task tracking.

### Format

Tasks live under four priority headings:

```
## P0  — System broken or users blocked. Drop everything.
## P1  — Core work that should ship. Default for planned features.
## P2  — Valuable but not blocking. After P0 and P1 are clear.
## P3  — Someday. Kept for reference, not actively worked.
```

Each task is a Markdown checkbox:

```markdown
- [ ] Short imperative description (@claimant)
  - **ID**: auth-fix
  - **Tags**: backend, auth
  - **Details**: Why the change is needed and what it must accomplish
  - **Acceptance**: Definition of done
  - **Verification**: The runnable command that demonstrates it
  - **Files**: `src/auth/refresh.ts`
  - **Touches**: `src/auth/refresh.ts`, `tests/auth/`
  - **Estimate**: 2h
  - **Risk**: Refactoring the token path — Mitigation: land behind a flag
  - **Parent**: auth-overhaul
  - **Surfaced-by**: standing-audit-gap-loop
  - **Blocked by**: other-task-id
  - **Blocked**: needs-user-approval — reason the queue cannot clear
```

`**Acceptance**` is the criterion for done. `**Verification**` is the procedure
that demonstrates it — a command whose exit status decides the question, not a
restatement of the criterion. A task whose Verification cannot be run is not
ready; finish specifying it before starting.

`**Files**` lists everything relevant, including read-only references.
`**Touches**` is the subset the task writes. Two tasks with disjoint `Touches`
sets can run in parallel; overlapping sets conflict and must be sequential.

`**Blocked by**` references other task IDs. `**Blocked**` records a constraint
outside the queue — an approval, a credential, a policy refusal — so a blocked
task is skipped visibly instead of silently.

`**Estimate**` is a rough size (`30m`, `1h`, `2-3d`), used to tell work that fits
one session from work that needs breaking up. `**Risk**` pairs the thing that
could go wrong with how it is contained. `**Parent**` groups a task under a
larger one without making it a sub-task, so it stays separately claimable.
`**Surfaced-by**` records provenance: the audit, sweep, or lint that produced the
task, so a later reader can tell queued findings from requested work.

#### Fields agents write, not authors

Three fields exist for work in progress and are managed by whoever claims the
task. Do not pre-fill them; do not hand-edit them on someone else's claim.

- `**Plan**` — a nested checklist of the steps the agent intends to take. It is
  progress state, not a specification, and it is deleted with the task.
- `**Research**` — notes accumulated while investigating, appended under a dated
  subheading. Kept separate from `Details` so a reviewer can tell the author's
  intent from an agent's findings.
- `**Last-enriched**` — the date (`YYYY-MM-DD`) research was last added to a
  blocked task. It gates re-research to once a week per task.

### Rules

- **Completed tasks are removed**, never checked off. Put `closes <task-id>` in
  the commit message so `git log --grep='^closes '` still reports completion.
- **Sub-tasks** use nested `- [x]` checkboxes to track progress. Parent owns all
  sub-tasks.
- **Promote to separate tasks** when steps can be parallelized or span multiple
  sessions. Use `**Blocked by**:` for dependencies.
- **Claim tasks** by appending `(@your-name)` before starting work. A claim
  whose agent is gone is stale, not free: ask before taking it.
- **Add new tasks** you discover during implementation — use P2 if unsure of
  priority.

### Keeping the queue honest

A queue nobody audits fills with work that was never real and misses work that
was never filed. Create a `standing-audit-gap-loop` task whenever the queue has
not been swept in a while.

When every remaining task is blocked, an agent should research rather than idle:
append to `**Research**` under a dated subheading, stamp `**Last-enriched**`,
and leave `**Blocked**` alone. See [AGENTS.md](AGENTS.md) for the full protocol.

### Validation

```bash
npx @tasks-md/lint TASKS.md
```

## Inline annotations

A `TODO` marks planned work. A `FIXME` marks broken behaviour and a `HACK` a
fragile workaround; both are debt, so either fix them or file them as a task in
[TASKS.md](TASKS.md). `BUG` marks a defect known to affect users and should
never be merged unresolved.

Write the tag in uppercase followed by a colon and an imperative description,
and cite an issue when one exists.

```text
// TODO: implement retry logic (#42)
// FIXME: panics on empty input
```

Resolve `FIXME`, `BUG`, and `HACK` before merging, or convert them into a task;
no CI check enforces this here.

## Commit convention

Commit messages follow the
[Conventional Commits](https://www.conventionalcommits.org/) specification:

```text
<type>[optional scope]: <description>

[optional body]
```

| Type       | When to use                                |
| ---------- | ------------------------------------------ |
| `feat`     | New feature                                |
| `fix`      | Bug fix                                    |
| `docs`     | Documentation only                         |
| `style`    | Formatting, no logic change                |
| `refactor` | Code restructure                           |
| `perf`     | Performance improvement                    |
| `test`     | Add or correct tests                       |
| `chore`    | Tooling, dependencies, maintenance         |
| `ci`       | CI/CD configuration                        |
| `build`    | Build system or external dependencies      |
| `revert`   | Revert a previous commit                   |

Subject line must be ≤72 characters. Wrap body at 72 characters.

Breaking changes: append `!` after the type/scope (e.g. `feat!:` or
`feat(api)!:`) and add `BREAKING CHANGE:` footer.

When a commit completes a task from TASKS.md, add `closes <task-id>` as the
last line of the body. It is what distinguishes a commit that finished tracked
work from an untasked change, and it is the only record that survives the
task's removal.

## Acknowledgments

- [`aardbol/rtl9210-linux`](https://github.com/aardbol/rtl9210-linux) for prior
  Linux RTL9210 protocol research and TLV tag references.
- [`bensuperpc/rtl9210`](https://github.com/bensuperpc/rtl9210) for firmware
  archiving, configuration documentation, and unbrick references.
- The Station-Drivers RTL9210 community for SPI flash layout notes and firmware
  changelogs.

## License

Apache-2.0 — see [LICENSE](LICENSE) for details.
