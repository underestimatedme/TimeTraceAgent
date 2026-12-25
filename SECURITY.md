# Security policy

## Supported versions

| Version | Supported |
| --- | --- |
| latest 0.6.x release (current `main`) | yes |
| older | no, please upgrade |

Security fixes land on `main` and ship in the next release.

## Reporting a vulnerability

Please report privately to **security@atlaspaces.com**. Do not open a public
issue for anything that could put users' code, credentials or accounts at risk.

Include what you can: affected version or commit, steps to reproduce, the
impact you expect, and whether you would like to be credited. We aim to
acknowledge within 3 working days and to agree on a fix and disclosure date
with you. Please give us a reasonable time to ship a fix before disclosing.

In scope: the runner in this repository (`timetrace`), its handling of prompts from
the phone, the sandbox and worktree isolation of AI tool runs, credential
handling, and what it sends to the TimeTrace cloud. The iOS app and the cloud
service have their own reporting path through the same address.

## What leaves this computer

To the TimeTrace cloud (`cloud_base_url`, HTTPS only), authenticated with this
computer's runner token:

- **Pairing:** the computer's name (hostname), platform (`darwin`) and timetrace version.
- **Inventory:** for each registered repository an opaque id (hash of its
  path), its folder name and default branch name; for each AI tool its name,
  whether it passed the zero-spend check, whether the binary is installed and
  the subscription tier (e.g. `max`, `plus`).
- **Repositories you could register:** so that a repository can be picked on the
  TimeTrace web, the inventory also lists up to 60 Git repositories found next to
  the registered ones and directly under `~/Projects`, `~/projects`,
  `~/Developer` and `~/code`: name and **absolute path**
  (`timetrace/web_workspace.py`). Nothing inside them is read.
- **Quota readings:** percent used, reset time and window length per quota
  window, grouped by an opaque 8-hex digest of the tool account.
- **Material to review a delivery:** when a run delivers a commit in a registered
  repository, the diff of that delivery (redacted, cut at 18,000 bytes, lock
  files left out) and up to 4 changed `.html`, `.md` or `.txt` files of at most
  8,000 bytes each (`timetrace/review_artifacts.py`). Documents a run declares as
  its results are sent as text, at most 64 KiB in total, and files it declares
  are uploaded as they are: at most 5 per run, 20 MB each
  (`timetrace/results.py`).
- **Web previews:** when the delivered commit holds a browser app (an
  `index.html` at the root or in `dist/`, `build/` or `out/`), its page, scripts,
  styles and images, at most 120 files and 1.4 MB (`timetrace/app_preview.py`).
- **READMEs of project folders:** for a registered parent folder, the names of
  its direct subfolders and up to 2,048 bytes of each one's README, redacted
  (`timetrace/project_directories.py`).
- **Task events:** status (`running`, `completed`, `failed`, …), timestamps,
  error messages, up to 1000 characters of the model's final message, and, when
  `upload_output_tail` is `true` (the default), up to 8000 bytes from the end of
  the run log. Every text field is passed through secret redaction first
  (`timetrace/redact.py`). Paths and code that appear in those texts are sent.
  The event that ends a run (finished, failed, interrupted, paused for quota,
  cancelled or stopped) also reports the tokens the run used, as the
  tool printed them: four counts (input, output, cache read, cache write) and
  the model name, capped at 64 characters (`timetrace/usage.py`).
- **Local AI sessions (off by default; on only after you enable it on the
  TimeTrace web 设备 page):** for each Claude Code / Codex session you ran in a
  registered workspace, one metadata record: tool, a SHA-256 digest of the
  session id, workspace id, model, git branch name, start/end time, prompt
  count, token totals and the number of files edited. No conversation text of
  any kind, not even a title (the record's title is always empty), and no
  command output, file paths or file contents (`timetrace/local_sessions.py`).

The AI tools themselves (Claude Code, Codex) talk to their vendors as they
always do; timetrace does not change what they send. timetrace itself never calls
Anthropic, and never reads Claude Code's login (`~/.claude/.credentials.json` or
its Keychain item): the plan and sign-in state come from `claude auth status`, and
quota from what Claude Code prints in a run or hands to its status line.

## What never leaves this computer

- Claude Code and Codex logins: OAuth tokens, refresh tokens, API keys, the
  Keychain items and auth files they live in.
- The rest of your repositories: only what is listed above is sent, never a
  whole repository. Task branches are never pushed.
- Full run logs (only the redacted tail, and only if `upload_output_tail` is on).

Turn uploads of run output off with:

```sh
timetrace config set upload_output_tail false
```

Redaction is best effort: it recognises common credential formats, not every
possible secret. If your repositories hold secrets in unusual formats, switch
the tail off.

## Hardening notes for self-hosters

`cloud_base_url` must be `https://` (plain `http://` is accepted only for
`localhost` / `127.0.0.1` test servers). The client refuses redirects and
responses larger than 1 MiB. See `docs/SECURITY_REVIEW.md` for the full review
and threat model.
