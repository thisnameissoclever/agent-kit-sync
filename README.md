# agent-kit-sync

agent-kit-sync keeps your coding-agent setup the same on every computer you use. It syncs skills, subagent definitions, hooks, sections of instruction files such as `CLAUDE.md` and `AGENTS.md`, and chosen agent settings, through a private Git repository you own. When an agent edits one of those files on any machine, the edit reaches the other agent apps on that machine and then every other machine.

A hook is a program an agent app runs automatically at set moments, such as before every tool call. Hooks run with your own permissions, which is why most of this README is about who can change them and when.

## Contents

- [Keep your config repo private](#keep-your-config-repo-private)
- [What reaches each agent app](#what-reaches-each-agent-app)
- [Requirements](#requirements)
- [Set up the first machine](#set-up-the-first-machine)
- [Add another machine](#add-another-machine)
- [How syncing works](#how-syncing-works)
- [What deletion does](#what-deletion-does)
- [Checks before anything is pushed or installed](#checks-before-anything-is-pushed-or-installed)
- [Add something to sync](#add-something-to-sync)
- [Project hooks](#project-hooks)
- [Repository subagents and skills in every app](#repository-subagents-and-skills-in-every-app)
- [Cursor subagents](#cursor-subagents)
- [Instruction sections](#instruction-sections)
- [Hooks](#hooks)
- [Agent settings](#agent-settings)
- [Per-machine changes](#per-machine-changes)
- [The status folder](#the-status-folder)
- [Shared memory](#shared-memory)
- [Updates to agent-kit-sync itself](#updates-to-agent-kit-sync-itself)
- [When something goes wrong](#when-something-goes-wrong)
- [Cloud sessions](#cloud-sessions)
- [Commands](#commands)
- [Uninstall](#uninstall)
- [Security](#security)
- [Current limits](#current-limits)
- [Contributing](#contributing)
- [License](#license)

## Keep your config repo private

Your config repo holds instructions and hook code that run with your permissions, and usually text about your work. Keep it private. Setup checks whether the repository can be read without signing in. If it can, setup warns you before it continues.

agent-kit-sync accepts no responsibility for anything that leaks from a public config repo, or from any config repo.

## What reaches each agent app

| Item | Claude Code | Codex | Cursor | Antigravity | Kiro |
|---|---|---|---|---|---|
| Skills | `~/.claude/skills/` | `~/.agents/skills/` | Reads the Claude Code and Codex folders | `~/.gemini/config/plugins/agent-kit-sync/skills/` | Reads the Codex folder `~/.agents/skills/`; `~/.kiro/skills/` when Codex does not get the skill |
| Subagent definitions | `~/.claude/agents/` | `~/.codex/agents/` (TOML) | `~/.cursor/agents/`, and a written-only plugin copy ([Cursor subagents](#cursor-subagents)) | `~/.gemini/config/plugins/agent-kit-sync/agents/` | `~/.kiro/agents/` (JSON) |
| Project skills, in a named repository | `.claude/skills/` | `.agents/skills/` | `.agents/skills/` | `.agents/skills/` | Reads `.agents/skills/` |
| Project subagents, in a named repository | `.claude/agents/` | `.codex/agents/` (TOML) | Reads the Claude Code and Codex folders, or else `.cursor/agents/` | `.agents/agents/` | `.kiro/agents/` (JSON) |
| Instruction sections | `~/.claude/CLAUDE.md` | `~/.codex/AGENTS.md` | `~/.cursor/rules/agent-kit-sync--*.mdc`, written only | `~/.gemini/config/plugins/agent-kit-sync/rules/agent-kit-sync--*.md`, written only | `~/.kiro/steering/agent-kit-sync--*.md`, written only |
| Sections for named repositories | Copies under `installed-project-sections/`, sent as added context at session start | The same | Through Claude Code's registration, with the copy rendered for Cursor | The same, through the plugin's hook | The same, through its hooks file |
| Agent settings | `~/.claude/settings.json` | `~/.codex/config.toml` | Not yet | Not yet | Not yet |
| MCP servers | `~/.claude.json` | `~/.codex/config.toml` | `~/.cursor/mcp.json` | `~/.gemini/config/mcp_config.json` | `~/.kiro/settings/mcp.json` |
| Encrypted vault files | Repository checkouts (gitignored) or `~/.agent-kit-sync/local/secrets/` | Same | Same | Same | Same |
| Hooks | Registered in `settings.json` | Registered in `hooks.json` | Runs Claude Code's hooks | Registered in plugin `hooks.json` | `~/.kiro/hooks/agent-kit-sync.json` (CLI V3 only) |

`CLAUDE_CONFIG_DIR`, `CODEX_HOME`, and `KIRO_HOME` move Claude Code's, Codex's, and Kiro's folders, and agent-kit-sync follows them; like Kiro, it ignores a `KIRO_HOME` that is relative, a drive or filesystem root, your home folder, or a folder above it. A machine gets copies only for the apps its `machine.toml` lists. Setup lists the apps it finds. An app installed later is added by a sync only where [`new_apps`](#apps-installed-later) is `apply`; otherwise `status` and `doctor` name it, and you add it to `apps`, then run `agent-kit-sync sync` and `agent-kit-sync repair`.

A module whose `apps` list leaves Kiro out installs nothing into Kiro's folder. Kiro CLI still reads `~/.agents/skills/`, so a skill such a module gives Codex reaches Kiro that way. For a module that installs into both Codex and Kiro, Kiro reads Codex's copy of a skill, so a `{{kit.only kiro}}` block in that skill does not reach Kiro, and lines marked for Codex do. An agent-kit-sync without Kiro support cannot load the config repo at all once any module lists `kiro` in `apps`: its sync installs and carries back nothing. With the `tool_updates` policy `apply`, a sync fetches the new tool before it loads the config repo, so the run after that one works; a cloud machine and the quiet sync after a file edit do not update. With `ask` or `pin`, run `agent-kit-sync update --apply` on that machine. In a `{{kit.only}}` line, `kiro` fails only the module that has it on an older version, which keeps its previous copies. An older version also copies a `kiro.tools` or `kiro.model` header line into Claude Code's agent file. Update every machine before using any of these.

## Requirements

You need Git and Python 3.9 or later.

| System | Check | Install |
|---|---|---|
| macOS | `git --version` and `python3 --version` | `xcode-select --install`, or `brew install git python` |
| Windows | `git --version` and `py -3 --version` | `winget install --id Git.Git -e` and `winget install --id Python.Python.3.13 -e` |
| Linux | `git --version` and `python3 --version` | Your distribution's package manager, such as `sudo apt install git python3` |

Every hook call starts Python once. On an Apple silicon Mac in November 2026, a tool call with no matching hook took 78 ms with the Python 3.9 that macOS includes and 49 ms with Python 3.14, so setup recommends the newest Python on the machine.

## Set up the first machine

Paste this into Claude Code or Codex:

> Clone the agent-kit-sync repository, REPO_URL, into a temporary folder. Then read `kit/skills/agent-kit-sync-setup/SKILL.md` in that clone and follow it to set up agent-kit-sync on this machine.

Replace REPO_URL with the address of this repository, or of your fork, from the **Code** button on its GitHub page.

The agent asks you, each with a recommendation:

- which config repo to use, or whether to create a private one;
- this machine's name, tags, and Git identity for the config repo;
- the [policy](#per-machine-changes) for what this machine applies by itself;
- where your projects folder and worktrees folder are;
- which terms must never reach the config repo, such as your employer's name.

Before you have answered every question, setup only creates `~/.agent-kit-sync`, reads the machine, and tests this machine's existing hooks with a temporary home folder. Nothing in any agent app's folders changes until then.

## Add another machine

Use the same prompt. The agent compares what the machine already has with your config repo. For each pair of items that do the same job, whatever their names, it shows you both and recommends one of three outcomes:

- your config repo's version replaces the local one;
- the local version replaces the config repo's;
- the two are merged, and the result syncs everywhere.

It also lists the machine's other skills, hooks, and instruction sections, and recommends which to add to the config repo, which to keep on this machine only, and which to leave alone. Nothing is replaced or removed without your answer, and each replaced file is backed up first.

Each approval question explains what the item does, which apps it affects, and how the proposed version changes the machine's current behavior. For a merge, the agent explains which parts of each version it will keep and shows the merged text before applying it. Reports and diffs provide supporting detail.

## How syncing works

Automated child commands use the shared hidden-process launcher on Windows, and hooks execute one at a time. After an editor reports a write, automatic sync starts for managed files, the config checkout, and new files inside installed global skills. When the write's destination cannot be determined, sync runs to avoid missing an edit. Automatic sync reserves a single background worker before spawning; busy triggers record pending work instead of creating waiting processes. The worker keeps that ownership through edit debouncing and sync. Pending changes are handled by its bounded loop or the next trigger or explicit sync. Tests and self-tests disable automatic sync. These bounds cover the tool's own launchers; hook programs must also hide and bound their nested children.

A sync runs in the background when a session starts, after an agent writes a file, and at the end of a turn when an installed copy changed. You can also run `agent-kit-sync sync`. A sync that succeeds prints nothing and adds nothing to any agent's context.

A run does these steps in order:

1. Find edits to installed copies, and settings that another program changed.
2. Carry each edit back to the module it came from, and check it.
3. Rewrite the other copies of that item in every app on this machine.
4. Commit what passed, and merge what other machines pushed.
5. Apply this machine's policy, including any rows the config repo sets for every machine, to incoming changes, then install them.
6. Push.

```mermaid
flowchart LR
  A[Agent edits a skill in Codex] --> B[Edit carried back to the module]
  B --> C[Checks pass]
  C --> D[Claude Code copy rewritten]
  C --> E[Committed and pushed]
  E --> F[Next sync on another machine installs it in every app]
```

Local copies are rewritten before the push, so an edit reaches every app on this machine even without a network connection.

When the copies of one file in two or more apps were edited differently before a sync, the edit saved last is carried back, and each other one is saved in a held change of kind `edit-conflict`. `discard` keeps the carried edit; `use-this` writes the saved one into the copy it came from, for the next sync to carry back instead. When a copy was deleted in one app and edited in another, the edit stays, and the held change reports the deletion. When the item's edit is held instead, for example because it fails a check or waits for outgoing approval, the held change saves every edited copy. `discard` and `approve` are refused once when a copy changed after the hold: the held change saves that edit too, and the same command then works. What a resolved edit change saved stays in `state/resolved/ID` in the kit folder.

## What deletion does

Deleting an installed copy deletes that item from the config repo and from every machine. To remove something from one machine only, run `agent-kit-sync disable MODULE/ITEM`. A missing copy of an item disabled on this machine is never read as a deletion.

With `outgoing = "ask-code"`, the deletion of an item that holds code, such as a hook, waits for approval before it leaves this machine. Approving it deletes the item from the config repo, and the next sync pushes that; discarding it writes the installed copy back. Deleting a script from inside a skill waits the same way, and deleting a Markdown file, or a whole skill made only of Markdown, is carried back without asking. With `outgoing = "ask"`, every deletion waits. Approving an edit that waits before it leaves this machine is refused when the config repo changed its files since it was held, or when an earlier version of agent-kit-sync held it; save the edit somewhere else, discard it, sync, and make the edit again.

A machine also judges a removal that reaches it through its own config repo checkout as an incoming removal. When its `code_changes` or `other_changes` row is `ask`, the removal of an item that holds code waits for approval there too, whether the item was removed by editing `module.toml` in that checkout or by `agent-kit-sync undo`. This is intended: the machine approves a removal of code the same way whichever route it took. A removal whose installed version this machine cannot read counts as a removal of code, and while it waits, the item's whole module stays as installed.

agent-kit-sync holds a deletion for your decision instead when an agent app's whole folder is missing, when more than three items vanish in one run, or when another machine edited the same item since this machine last synced. It also holds one when a section's block is missing from `CLAUDE.md` or `AGENTS.md` while another copy on this machine still has it, because something that rewrote one file is more likely than a choice to delete the section everywhere. The other copy can be the block in the other file, or the section's Cursor or Antigravity rule file. A file whose agent-kit-sync markers do not pair up may still have the block, so it counts as having it. To delete a section everywhere, delete its block from each of `CLAUDE.md` and `AGENTS.md` that has it, and its rule files. A rule file removed on its own is written again at the next sync and is never a deletion. A block missing from one file does not by itself delete a section while another copy on this machine has it, may have it, or was edited in the same sync. A held deletion offers `restore`, which writes the config repo's version back: a section's blocks replace any edit made while it was held, and an edited copy of any other item is kept and held as a `collision`. It also offers `disable-here`, which removes the item from this machine only, and `delete-everywhere`, except for an item that comes with agent-kit-sync itself. A held deletion closes by itself at the sync that brings another machine's deletion of the same item, and that sync removes the item from this machine, unless the item is pinned, in which case it stays at its pinned version, or this machine's policy asks before that removal, in which case the removal waits for approval: an item that holds code waits when either `code_changes` or `other_changes` asks, and any other item waits when `other_changes` asks. `agent-kit-sync undo` reverses this machine's most recent run that changed anything, including on other machines for changes this machine pushed.

## Checks before anything is pushed or installed

Every check runs on your machine. Nothing uses a hosted service.

| Check | Fails on | Applies to |
|---|---|---|
| Format | A module file that cannot be read, a missing file, or an unknown placeholder | Everything |
| Machine-specific values | This machine's home folder, user name, or host name; a path under any user's folder; a drive letter; a fixed interpreter path such as `/opt/homebrew/bin/python3` | Your own files |
| Blocklist | Any term in `~/.agent-kit-sync/blocklist.txt` | Your own files |
| Secrets | Text shaped like a GitHub token, cloud key, private key, or API key | Your own files |
| Python syntax | A Python file that does not compile | Everything |
| Portability | A script line that fails on macOS, Windows, or Linux, such as starting `npx` without a shell, a test that writes a `#!/bin/sh` program, a fixed `/bin/sh` path, PATH entries joined with `:`, or a module only one system has | Your own scripts, for each system the module installs on |
| Hook tests | A synced hook with no tests, or tests that fail or cannot run on this machine | Your own hooks, before each push, and every hook before each install |

An edit that fails is held on this machine and never committed. The blocklist is a plain text file with one term per line; edit it any time.

A hook test that runs past 900 seconds is run once more, after the machine's 1-minute load average falls to its core count when it was above it. The wait ends after 5 minutes. Where the system reports no load average (Windows), the test runs again at once. A test that exits nonzero is a failure and is never run again. When the second run also times out, the load at that moment decides the result: above the core count, it is `timed out under load`, with the load seen; at or below it, the test failed, because the load does not explain the delay. Where no load is reported at that moment, the result is `timed out` and says the cause is unknown. A timed-out test never counts as a pass: a hook waiting to install stays uninstalled or at its earlier version, and the pre-push check holds the edit. `agent-kit-sync test` exits 0 when every test passes, 1 when any test failed, and 3 when none failed and some timed out.

The portability check reports only patterns it knows, and the tests run only on the machine running them, so a hook is tested on Windows only when a Windows machine installs it. That machine runs the tests before it installs a new or changed hook, and keeps the hook off with an alert when they fail there. The tests see only the files the machine installs for the hook's module, so a hook that needs a file held for approval, disabled, or not listed in `module.toml` fails them. When any item of a module changes, every hook of the module is tested again, and a new version of the module that breaks a working hook is not installed until it is fixed. A module that belongs on fewer systems can say so with `requires = { os = ["macos"] }`; it then installs only there, and the portability check looks only for problems there. A line the check reports that is safe, because it only names a program or only runs on one system, can carry the comment `agent-kit-sync: portable because REASON`; `agent-kit-sync test` lists every such line.

## Add something to sync

Run `agent-kit-sync add PATH --module MODULE`, or ask an agent, which follows the bundled `agent-kit-sync-add` skill. Add `--local` to keep it on this machine only.

A module is a folder in your config repo that groups items that work together, such as a rule's instruction section, the hook that enforces it, and that hook's tests. A minimal module:

```text
modules/writing/
  module.toml
  sections/plain.md
  skills/review/SKILL.md
```

```toml
description = "Writing rules"

[[sections]]
name = "plain"
file = "sections/plain.md"

[[skills]]
name = "review"
dir = "skills/review"
```

A request to install a personal skill or subagent for specific repositories uses a separate table in a registered module's `module.toml`. For example, keep the skill source at `modules/review/skills/AB-review/SKILL.md` in the config repository and add this to `modules/review/module.toml`.

```toml
requires = { tags = ["personal"], exclude_tags = ["work"] }

[[project_skills]]
name = "AB-review"
dir = "skills/AB-review"
repositories = ["example-org/sample-app"]

[[project_agents]]
name = "pre-merge-reviewer"
file = "agents/pre-merge-reviewer.md"
repositories = ["example-org/sample-app"]
apps = ["claude", "codex"]
```

`[[project_agents]]` takes the same source file as `[[agents]]`. Its `apps` list is optional and narrows the module's apps. Place `requires` before the item tables. The example includes machines tagged `personal` and excludes every machine tagged `work`, even when it has both tags. Set tags to match the intended machines or omit `requires`. Each repository must be a distinct literal GitHub `owner/repository` pair. Global `[[skills]]` and `[[agents]]` entries cannot set `repositories`, and an older agent-kit-sync ignores the project tables, so it never installs these items for every project.

The projects folder must contain a direct child named `sample-app`, ignoring case. Its effective Git origin must identify `example-org/sample-app`. That folder is the main checkout. The sync installs the items in it and in every linked worktree of it, wherever the worktree sits. A worktree counts when its folder exists and its Git files and the main checkout's point at each other. A worktree may be reached through a symbolic link or a Windows junction: the sync follows it to the real folder and refuses links only below that. The main checkout itself must be reached without one.

| Item | Claude Code | Codex | Cursor | Antigravity | Kiro |
|---|---|---|---|---|---|
| Skill `AB-review` | `.claude/skills/AB-review/` | `.agents/skills/AB-review/` | `.agents/skills/AB-review/` | `.agents/skills/AB-review/` | `.agents/skills/AB-review/` |
| Subagent `pre-merge-reviewer` | `.claude/agents/pre-merge-reviewer.md` | `.codex/agents/pre-merge-reviewer.toml` | `.cursor/agents/pre-merge-reviewer.md`, only when neither Claude Code nor Codex gets the item | `.agents/agents/pre-merge-reviewer.md` | `.kiro/agents/pre-merge-reviewer.json` |

An app gets its file when this machine has the app and the module and item name it. Kiro reads `.agents/skills/` in a project, so a project skill gets no second copy for it. Kiro's copy of a project subagent is the same JSON as its global one, and an edit of it is not carried back, as for the other project copies. Whether Codex and Cursor load project subagents from these folders has not been checked against a running app, and no Kiro session has run one.

Edit the source in the config repository. A sync leaves alone a file that Git tracks, that is reached through a link below its checkout, that was edited, that agent-kit-sync did not install, or that Git will not ignore, and raises one alert for each item and repository, naming how many checkouts are affected and an example. It asks Git again immediately before it writes or removes a file; a file committed in the instant after that check is not noticed. In a linked worktree only, a file that already holds exactly what the sync would write is recorded as installed. It keeps a rule for each managed file in Git's local `info/exclude`, which covers every worktree, so the copies stay out of repository status unless the repository's own ignore rules say otherwise. A `.gitignore` that negates a destination, such as `.claude/*` followed by `!.claude/agents/` and `!.claude/agents/*`, overrides that rule: a sync then does not write the file there, and reports a file already installed as one `git add -A` would include. Remove the negation for that file, or add a later `.gitignore` line that ignores it, then sync again. `uninstall` prints the path of each project file it has a record of and leaves in place, including one in a worktree that is away and one it could not remove. A file the checkout hook placed that was edited before any sync recorded it is not listed. Once Git no longer lists a removed worktree and its files are gone, the next sync forgets its copies without an alert. A worktree that Git still lists but whose folder is away, as on a drive that is not mounted, keeps its copies and records until it returns. So does every worktree while the repository's worktree list cannot be read. A sync and `uninstall` cannot reach a checkout that is away, so its files are still there when it returns; the next sync handles them, but after `uninstall` you remove them yourself. Undo leaves the copies for the next sync. After syncing, check the provider's skill or agent list in the intended repositories and an unrelated one. Run `agent-kit-sync status`, which lists each project item with its repositories and the number of worktrees holding a copy, and any alerts.

Claude Code lists a project subagent only when its file exists before the app starts, so a sync that runs later is too late for a new worktree. For each repository with a project item, a sync therefore writes two settings into that repository's own Git configuration: `hook.agent-kit-sync.event = post-checkout` and `hook.agent-kit-sync.command`. When `git worktree add` creates a worktree, Git runs the command, which copies the bytes already installed for that repository into it. It renders and downloads nothing and replaces no file. An ordinary checkout or branch switch starts no Python. The command prints nothing and always succeeds, giving up after 900 seconds, even when Python or the kit folder is missing, so it cannot fail the Git command; problems it can record go to `logs/place-project-items.log` in the kit folder. It runs beside a `core.hooksPath` hook. Git older than 2.54 ignores these settings, so there the next sync fills the worktree; `status` and `doctor` say which applies. A sync removes the settings when the repository has no project item left, and `uninstall` removes them everywhere. A `hook.agent-kit-sync` value that agent-kit-sync did not write is left alone.

Every item of a module needs its own name, even when the items are of different kinds: a section and a hook cannot both be called `orchestrator-mode`. Every record of an item, such as its installed version, your approval, and a held change, is kept under `MODULE/NAME`, so a shared name would make the two items read each other's records as changes. A module that shares a name stops the sync with a `config` alert: installed items stay as they are, but nothing installs or is pushed until one item is renamed.

Text in sections and subagent definitions can use placeholders, which become this machine's values: `{{kit.home}}`, `{{kit.projects}}`, `{{kit.worktrees}}`, `{{kit.module}}`, `{{kit.app}}`, `{{kit.os}}`, and `{{kit.cli}}`. `{{kit.hook MODULE/HOOK}}` becomes the command that runs one synced hook, for a hook that belongs inside a subagent definition. In a skill, placeholders are replaced only in the files listed under `templates`. A support file, which installs under the kit folder's `installed/MODULE/` for hooks and agents to read, works the same way: list its templates relative to its folder, or write `templates = true` when its `path` is a single file. `{{kit.app}}` has no value in a support file, because one copy serves every app. Write `{{kit.literal home}}` to show a placeholder literally.

Lines that only some apps should see go between two marker lines, each alone on its line, in a Markdown file:

```markdown
{{kit.only claude cursor}}
A hook in this file runs every shell command in a read-only sandbox.
{{kit.end}}
```

The listed apps' copies show the block with a comment line at each edge, `<!-- agent-kit-sync only claude cursor -->` and `<!-- agent-kit-sync end only -->`, and the other apps' copies leave the whole block out. A line added in a copy between the comment lines stays in the block; a line added outside them reaches every app. An edit that changes a comment line, or moves a line from one side of one to the other, is held; make that change in the module's file. A block cannot sit in a subagent definition's header; write a field for one app with that app's name in front, such as `claude.tools`.

A files item normally installs under the kit folder's `installed/MODULE/`. Give it `projects_path` to keep one file at a fixed place inside this machine's projects folder instead, for a data file that rules and hooks read from there:

```toml
[[files]]
name = "exclusions"
path = "exclusions.md"
projects_path = "_status/exclusions.md"
```

`path` must be a single file, and `projects_path` must be a file path inside the projects folder, written with forward slashes (no `..`, no drive letter, no leading slash). The file follows the same rules as any synced file: an edit made on this machine is carried back to the config repo, and a change from another machine that conflicts with a local edit is held with this machine's version saved. A file that already exists at that place with different contents, and that agent-kit-sync did not write, is left as it is and held as a collision; the choices are the usual ones for a collision (`config-replaces-local` backs the existing file up first). `config-replaces-local` approves the replacement for that place only, and the approval ends when sync stops tracking the file. When a `projects_path` item stops applying to this machine (through `requires` or `exclude_tags`, disabling, removal, a changed `projects_path`, or uninstall), sync removes an unmodified file and restores any pre-existing file it backed up before replacing it, without removing folders in the projects tree. If the file was edited locally since sync last wrote it, or is no longer a regular file, sync stops tracking it, leaves it in place, and raises an alert. `projects_path` may not start with `status`, may not be `_status/state/commitments.md`, and may not be empty or `.`. When the projects folder is moved or unmounted, the missing file is not read as a deletion; the next sync writes the file again where the projects folder now is, and holds it as a collision if a different file is already there. The module fails with an error, and keeps what it installed earlier, while this machine's projects folder does not exist.

These files never sync: `.DS_Store`, `Thumbs.db`, `desktop.ini`, `__pycache__`, `*.pyc`, `.pytest_cache`, `node_modules`, `.git`, and editor backups. A module can add patterns with `ignore = [...]`. An item that waits for approval or is pinned keeps the files its own version of `module.toml` listed, so a change to `ignore` reaches it only with the rest of its change.

Before adding a hook or script, have an agent follow the bundled `portable-scripts` skill. It finds anything that works on only one machine or operating system, reports a verdict for macOS, Windows, and Linux, and offers a rewrite with tests. Add a hook with its tests: `agent-kit-sync add hooks/guard.py --module MODULE --events pre_tool_use --tests tests/test_guard.py`.

## Project hooks

A hook that should run only in certain repositories goes in `[[project_hooks]]`. It takes the same fields as `[[hooks]]` and also requires `repositories`:

```toml
[[project_hooks]]
name = "no-force-push"
file = "hooks/no_force_push.py"
events = ["pre_tool_use"]
tools = ["shell"]
tests = ["tests/test_no_force_push.py"]
repositories = ["example-org/sample-app"]
```

It is installed, tested, approved, and registered like any hook, through the one dispatcher entry per event. The dispatcher runs it only when the session's working folder, or a workspace folder, belongs to a main checkout that the last sync accepted for one of those repositories, or to a linked worktree of it. This is the matching that sections for named repositories use. Claude Code's `CLAUDE_PROJECT_DIR` is matched too. It reads Git's own files and starts no process.

A session folder can be unknown: it is missing, cannot be read, or the app gave none. A hook with `on_failure = "closed"` then runs, because it guards something. Any other project hook is skipped, `logs/project-hooks.log` in the kit folder says why once, and `status` shows the last of those messages.

The repository's main checkout must be a direct child of the projects folder, in a folder with the repository's name. An `origin` written with an SSH host alias instead of `github.com` does not match. A hook pinned to a version that does not run it for these repositories stays unregistered, and `status` says so. A repository cloned after the last sync is covered from the next sync. `status` and `doctor` say where each project hook runs.

The check follows the folder, not the files a tool call touches, so a session in another repository that edits files in a named one does not run the hook. `{{kit.hook MODULE/HOOK}}` runs a hook wherever the item that holds it is used, including a project hook. `[[hooks]]` cannot set `repositories`, and an older agent-kit-sync ignores the `project_hooks` table, so it never runs the hook everywhere. After this computer accepts a hook as a project hook, a pin to an earlier `[[hooks]]` version does not register it for every session.

## Repository subagents and skills in every app

Subagents and skills that live in a repository stay there. A `[[project_mirrors]]` item makes them available to the other apps by committing generated copies to that repository and pushing them to its primary branch:

```toml
[[project_mirrors]]
name = "sample-copies"
repositories = ["example-org/sample-app"]
kinds = ["agents", "skills"]
exclude = ["codex:agents/pre-merge-reviewer", "skills/release"]
commit_trailers = ["Changelog: none"]
skip_marker = "[skip ci]"
```

| Field | Meaning |
|---|---|
| `repositories` | GitHub `owner/repository` pairs. Each needs a main checkout in the projects folder |
| `kinds` | `agents`, `skills`, or both |
| `exclude` | `agents/NAME`, `skills/NAME`, or `APP:agents/NAME` for one app. Copies it made earlier are deleted. Several apps read `.agents/skills`, so excluding a skill for one of them leaves that folder without it |
| `commit_trailers` | Lines added at the end of each commit message. `Co-Authored-By` is refused |
| `skip_marker` | A line that asks the server not to run checks; `[skip ci]` by default, and `""` for none |

The module's `apps` list picks the target apps. It does not depend on which apps a computer has, so that two computers write the same files. As with any module, a computer that has none of those apps skips it.

| App | Subagent copy | Skill copy |
|---|---|---|
| Claude Code | `.claude/agents/NAME.md` | `.claude/skills/NAME/` |
| Codex | `.codex/agents/NAME.toml` | `.agents/skills/NAME/` |
| Antigravity | `.agents/agents/NAME.md` | `.agents/skills/NAME/` |
| Cursor | `.cursor/agents/NAME.md`, only when `.claude/agents` and `.codex/agents` have none | `.agents/skills/NAME/` |
| Kiro | `.kiro/agents/NAME.json` | `.agents/skills/NAME/` |

Sources are `.claude/agents/NAME.md` and `.agents/agents/NAME.md` for subagents, and `.claude/skills/NAME/` and `.agents/skills/NAME/` for skills. `.claude` wins when both exist. An app that already has a file written by hand keeps it; for Kiro, a hand-written `.kiro/agents/NAME.md` counts too. A subagent written only as `.codex/agents/NAME.toml` is not copied; `status` says so.

A copy holds the name, the description, and the body. It never holds `model`, because one app's model name means nothing to another. A subagent whose `tools` hold no `Edit` or `Write` gets `sandbox_mode = "read-only"` for Codex and `readonly: true` for Cursor, and otherwise `workspace-write`; a subagent with no `tools` list can edit. `permissionMode: plan` and `readonly: true` also make a copy read-only. Antigravity gets `subagent: true`, `mainAgent: false`, and its native tool names: `Read`, `Grep`, and `Glob` map to `read_file`, `Bash` maps to `run_command`, `Edit` maps to `edit_file`, `Write` maps to `write_file`, and `WebFetch` and `WebSearch` map to `search_web`; other tools are left out, and disallowing any source tool removes every Antigravity tool it maps to. Kiro gets a JSON agent file holding the Kiro tools that the source's tool names stand for, written by the same converter that writes your own subagents for Kiro; a tool with no Kiro counterpart is left out, and a source that the converter refuses gets no Kiro copy.

A copy never allows more than its source. When an app cannot express a limit, that app gets no copy, an earlier unedited copy is deleted, and `status` says why:

- The header fields that may be left out are `model`, `color`, `effort`, `memory`, `skills`, `background`, `subagent`, and `mainAgent`. Any other field that is not described here, such as `hooks` or `mcpServers`, means no copy at all.
- Codex and Cursor can only choose between a sandbox that reads and one that writes, and both run commands. They get no copy of a subagent whose `tools` lack `Bash`, that limits a tool to certain uses, that disallows anything besides editing tools, or that disallows some editing tools and keeps others.
- No Claude Code or Kiro copy is made from a source that names a tool with no Claude Code name, as a `.agents` source can, or whose `tools` list is empty.
- A list or header written in a form the tool does not read means no copy.

Skills are read the same way, from the `SKILL.md` header. `name`, `description`, `license`, `metadata`, `version`, `compatibility`, `when_to_use`, `argument-hint`, `arguments`, `allowed-tools`, `model`, `effort`, `shell`, and `user-invocable` limit nothing. A Claude Code copy also keeps `disable-model-invocation`, `disallowed-tools`, `hooks`, `context`, `agent`, and `paths`. A skill that sets one of those gets no copy in `.agents/skills`, which Codex, Antigravity, Cursor, and Kiro all read, and a skill with any other field gets no copy at all. An `agents/openai.yaml` that sets `allow_implicit_invocation` to false counts as a limit too.

Cursor also reads `.claude/agents` and `.codex/agents`. When it relies on a file there that it would have got no copy of, `status` says so.

Codex and Cursor cannot take away web access, MCP tools, or starting other agents, so a read-only or shell-only `tools` list does not remove those there. Antigravity shares `read_file` across `Read`, `Grep`, and `Glob`, and `search_web` across `WebFetch` and `WebSearch`, so allowing one of those source tools grants the shared Antigravity tool, while disallowing any of them removes it. A source that holds a `{{kit}}` placeholder is not copied, because its value differs between computers. A skill that holds a symbolic link, a submodule, a Git LFS file, or a file over 1 MB is not copied, and `status` says why.

### Starting a repository

Nothing is committed to a repository until you start it, once. Until then `agent-kit-sync status` shows an alert that names both commands. Like any change that waits for your decision, it is quiet and appears in no session:

```
agent-kit-sync mirrors --dry-run
agent-kit-sync mirrors --start example-org/sample-app
```

The dry run prints what would be committed from the last fetched primary branch, and writes and pushes nothing. After the first commit, the manifest on the branch records that the repository was started, so your other computers go ahead without asking. Deleting the manifest from the branch stops the mirror until it is started again, and the copies already there then count as files written by hand, so delete them too if you want new ones.

### Commits and pushes

Each sync asks `origin` for its primary branch and fetches it into `refs/agent-kit-sync/mirror/`, moving none of your refs and writing no `FETCH_HEAD`; only just before a push is your `origin/<primary>` tracking branch moved forward to what was fetched, so that a `pre-push` hook compares with the current branch; it stays there if the push fails. It never reads a working folder. When the subagent and skill folders there have not changed, it does nothing more. Otherwise it builds one commit with Git's plumbing commands and a private index file, so your checkout, index, branch, and files stay as they are. It then pushes with an ordinary `git push`, without force. A successful push moves that tracking branch on to the new commit, and your own branch is behind until you pull.

The push happens after the sync has let go of its lock, so a slow push holds up no other work. Each repository has its own lock, and a second sync skips a repository that is being worked on. A push may take 60 minutes; then the whole process tree of the command is ended and the remote is asked what it holds. A commit it holds, also under later commits, counts as pushed.

Every push comes from a temporary linked worktree checked out at the new commit, under the kit folder, so the repository's `pre-push` hooks run as that commit has them, and see it checked out and clean. That holds even when your own checkout is on a commit from before the hook existed. No checkout hook runs when the worktree is made, nothing is installed in it, and it is removed afterwards, also after a crash at the next sync. Dependencies are not installed there. A hook that needs them then refuses the push, or, if it is written to pass when its tool is missing (as Lefthook's generated hook is), checks nothing for this push. agent-kit-sync cannot see what a hook checks. The push is told the hooks folder your checkout's Git uses, also one set by an `includeIf` or in the checkout's own worktree configuration. A folder among your checkout's files, relative or absolute, means the same folder inside that worktree, so the new commit's hook files run; a folder under `.git/` or outside your checkout is used as it is. Only when the worktree's own Git would look for the hook somewhere else, as with an absolute folder among your checkout's files or an `includeIf` that does not match the worktree, does the push carry the folder with `git -c core.hooksPath`, and then Git commands that the hook itself runs see that value too. A hooks folder that the new commit holds no file of, such as Husky's generated `.husky/_`, is copied from your checkout into the worktree when Git ignores it and it holds only files, at most 200 and 5 MB in all. Nothing is pushed, and an alert says why, when your checkout has a `pre-push` hook that the worktree would not run: the folder cannot be copied, its `pre-push` is not committed while other files there are, the new commit lacks a `pre-push` script that your checkout has beside a generated folder, or a `hook.<name>` entry does not reach the worktree. One case is left to Git: when your Git configuration resets a `hook.NAME.event` for linked worktrees, as through an include that matches them, the push goes out without that hook, as from your own linked worktrees. `hook.NAME.enabled = false` set only for linked worktrees stops the push instead.

If another push landed first, it fetches and builds again, at most three times. A network or server error is tried again with a growing delay, up to six hours, without an alert, except that a push with a `pre-push` hook that does not finish within 60 minutes raises one. If the server or a hook refuses, the branch is gone, or your credentials are rejected, an alert gives the reason, including the last lines the hook printed; a refused push is tried again when the primary branch updates (backing off from one minute up to six hours on repeated refusals for the same watched folders), when the watched folders change, or after `agent-kit-sync repair`. The author is the `user.name` and `user.email` set in that repository's own Git configuration, else `[git_identity]` in `machine.toml`. With neither, an alert asks for one.

Two safeguards stop computers from undoing each other. When the branch returns to a state this computer has already corrected, with no subagent or skill changed by anyone since, it stops that repository and raises one alert; a change to a source or `agent-kit-sync repair` starts it again. It also makes at most six commits to a repository in a day.

### The manifest

The committed file `.agents/agent-kit-sync-copies.json` lists each copy with its source and the hashes of both. Only a listed file whose bytes are unchanged is updated or deleted, and only by the mirror that made it. When a source is deleted, its unedited copies are deleted, and the commit message lists each one with its source. A copy that someone edited leaves the list and is from then on a file written by hand; an alert says so once. A file that is not listed is never touched. To stop one copy, add it to `exclude`; deleting a copy by hand only makes the next sync write it again. Renaming the module or the mirror leaves the earlier copies to the old name, which no longer updates them.

A new mirror, and a change to one, is approved like any item, and counts as code because it pushes commits. While a computer runs a definition of a mirror that differs from the config repo's (held, pinned, declined, or not yet pushed), that mirror does not run there, so it cannot undo another computer's copies. `disable` stops a mirror and leaves the committed files. `undo` and `uninstall` leave them too. Cloud sessions run no mirrors. `agent-kit-sync status` lists each mirror, its repositories, the copies it maintains, and what it skipped.

### Settings and MCP servers have no project scope

`[[settings]]` and `[[mcp_servers]]` cannot name repositories. Each app keeps its project settings and project MCP servers in a file that the repository itself owns and commits, so writing there would change a shared file with one person's choices, and most apps ask you to trust such a file before using it. Put them in the repository, or set them for your user account. `files` items support other items, and `vault_files` already name a repository.

## Cursor subagents

Each subagent for Cursor is installed as `~/.cursor/agents/NAME.md`. That is the copy to edit: a change in it syncs like any other. Programs that embed the Cursor SDK and the `cursor-agent` command-line app do not read that folder, but they can load the agents of a local plugin, so agent-kit-sync writes a second copy with the same bytes to `~/.cursor/plugins/local/agent-kit-sync/agents/NAME.md`. A program that embeds the SDK loads it only when its `local.settingSources` includes `"plugins"` or `"all"`; the SDK's default loads no plugins. Project subagents in a repository need no plugin copy.

Cursor ignores `model` and `tools` in a plugin's agents, so a subagent loaded that way uses the model of the session that starts it (read in the code of the desktop app, the command-line app, and the SDK). The desktop app reads both folders and uses the `~/.cursor/agents` copy of a name first.

The plugin copies are written only, never read back. An edit made in one is saved to the kit folder's `state/backups/cursor-plugin/`, replaced, and reported in an alert for a day. The plugin folder also holds `.cursor-plugin/plugin.json` and `agent-kit-sync-files.json`, the record of the files agent-kit-sync wrote there. A file the record does not name, at a subagent's name, is left alone with an alert, and so is the whole folder when its `plugin.json` names another plugin. A Cursor team administrator can turn local plugins off, and then only the desktop app sees these subagents. The plugin goes away when no subagent for Cursor is left, when Cursor is removed from the machine's apps, and on uninstall.

## Instruction sections

Each section is written into an instruction file between two marker lines:

```markdown
<!-- agent-kit-sync begin writing/plain -->
Write plainly.
<!-- agent-kit-sync end writing/plain -->
```

agent-kit-sync changes only text between its own markers. New sections are added at the end of the file; move a block anywhere and it stays there. A section can have different wording for one app with `variants = { codex = "sections/plain.codex.md" }`.

Cursor does not read `~/.claude/CLAUDE.md`. agent-kit-sync writes each section meant for Cursor as its own rule file, `~/.cursor/rules/agent-kit-sync--MODULE--ITEM.mdc`, which Cursor applies to every chat. Cursor does not follow `@path` lines, so each line that names a file agent-kit-sync installs, such as `@{{kit.module}}/writing-style.md`, is replaced by that file's text, and a line that names a path agent-kit-sync does not install raises an alert. Lines inside code fences, and `@` lines inside the imported file, stay as they are. Cursor reads only the first 102,400 bytes of a rule, so a longer section is split into `--partN` files, at blank lines where it can; a code fence cut in two is closed and opened again. These rule files are written only, never read back: edit the section in `CLAUDE.md` or `AGENTS.md`, or the installed file, and the change reaches every app. An edit made in one of these rule files, including to its header, is saved to the kit folder's `state/backups/cursor-rules/`, replaced, and reported in an alert for a day; removing one changes nothing, and the next sync writes it again. agent-kit-sync recognizes its own files by a marker line that names the file, so a file at one of these names that it did not write is left alone with an alert, and no other rule file is touched. Uninstalling, or removing Cursor from the machine's apps, removes only agent-kit-sync's rule files. Cursor reads these files only for a workspace inside your user folder; for a workspace elsewhere, such as on another drive, the session-start hook tells the agent to read them.

For Antigravity, agent-kit-sync writes a managed plugin at `~/.gemini/config/plugins/agent-kit-sync/` (with `plugin.json` and `rules/agent-kit-sync--MODULE--ITEM.md`), leaving `~/.gemini/GEMINI.md` untouched for your own rules. Like Cursor's rule files, Antigravity's plugin rules expand `@path` imports of installed support files, split under Antigravity's 24,000-byte per-file limit, are output only (edits are saved to `state/backups/antigravity-rules/` and replaced), and are removed cleanly on uninstall or when Antigravity is removed from `apps`.

Kiro gets each section as a steering file, `~/.kiro/steering/agent-kit-sync--MODULE--ITEM.md`, with `inclusion: always`. Like Cursor's rule files, these expand `@path` imports of installed support files, are written only (edits are saved to `state/backups/kiro-steering/` and replaced), and are removed on uninstall or when Kiro leaves `apps`. No other steering file is touched. Kiro warns about an always-included file over 40,000 characters, and about all of them together over 100,000, and keeps loading them; `doctor` says when agent-kit-sync's files pass either number. A set of sections near 80 KB stays under the total, but any single section over 40,000 characters draws the warning.

### Sections for named repositories

A section in a `[[project_sections]]` table is meant for the repositories it names. A module sets the names once with `projects = ["sample-app", "sample-backend"]`, and a section can narrow that list with its own `projects`. A module that sets `projects` can hold only scoped sections; a module without it can mix `[[sections]]` and `[[project_sections]]`, and each scoped section then lists its own repositories. A name is one literal folder name inside your projects folder, spelled exactly as the folder is. `[[sections]]` refuses `projects`, so an older agent-kit-sync, which ignores the new table, never installs a scoped section for every project.

A scoped section adds nothing to `CLAUDE.md`, `AGENTS.md`, a rule file, or a checkout. When at least one named repository is on the machine as a main checkout (the folder where the repository was cloned, as opposed to a linked worktree made from it), a sync writes copies of the section under `installed-project-sections/` in the kit folder. It writes one copy for each app that will read it and for each set of settings for that app. A second `CODEX_HOME` or `CLAUDE_CONFIG_DIR` is a second set, called a profile here. Every repository that qualifies shares those copies. A repository qualifies when its folder sits in the projects folder under the configured name and is a main checkout: a linked worktree or a bare repository does not qualify. agent-kit-sync reads Git's files directly to decide this.

Edit a scoped section in the config checkout, never in an installed copy. A sync restores an edited or deleted copy from the config repo and saves the edit under `state/backups/`, with an alert. The config repo changes only through edits made in the config checkout.

Copies go away when the section is disabled or removed from the config repo, and when `uninstall` (with or without `--without-sync`) or `undo` runs. `uninstall` saves an edited copy under `state/backups/` first. `undo` of the run that first scoped a section puts the section back in the instruction files.

A sync run with another profile's settings leaves that profile's copies while the section still installs for the same app, and copies of a profile that is no longer used stay until the section stops installing. A sync also removes any `.md` file in `installed-project-sections` that no record names, after saving it under `state/backups/`. It leaves a link, a file it cannot read, and the files of a module that failed to plan or has a held change, which a sync leaves as it installed them.

A sync retires a copy for a lost repository only when the loss of the last repository that needs it is confirmed. An unmounted volume leaves an empty folder behind, so an empty projects folder, an empty folder where the checkout was, a mount point that became an ordinary folder, a folder that cannot be read, and a checkout whose `.git` entry was removed while the Git folder it recorded still holds a repository all keep the copy and raise an alert that names the reason. A sync compares what it finds with what it accepted last time, so a name that was never accepted is simply absent. The doubt ends when the checkout returns, when the volume mounts again, or, for an empty projects folder, when the folder holds any other entry; the alert then closes. If the repository is gone for good, take its name out of the section's `projects` in the config checkout or disable the section on this machine.

A section that moves from `[[sections]]` to `[[project_sections]]` leaves the instruction files at the first sync that applies its scoped version, whether or not a named repository is on the machine. A held or declined move keeps the global block until then. After that, a pin to an earlier version that was still a `[[sections]]` entry leaves the section installed nowhere on that machine, and a pin to an earlier scoped version installs the copies for the repositories that version names.

agent-kit-sync keeps one record per instruction file of what it last wrote into each block, and compares a file only with its own record. A machine can see two folders for one app, for example when a second `CODEX_HOME`, `CLAUDE_CONFIG_DIR`, or home folder is set in some sessions. A sync in either folder then writes the current text there, and an edit made in either folder is carried back, but one folder's text is never read as an edit to the other's. Only the folders a sync sees get records; the next sync in a folder that has none writes the current text into it, as for any block it has not written before. A block that went missing from a file with a record is still held when another copy on this machine has it.

Records made before this change were one per app, with no file. A sync keeps such a record for the first file whose block is exactly what the record says. It cannot tell which file the record was made for, so it does not guess for any other file that has no record of its own. The config repo's text is written over the block, or the block is removed when the config repo no longer has the section, and nothing is carried back, so old text never reaches the config repo because of a record. The exception is text that is neither the record's nor the config repo's: it may be an edit made just before the update, so it is saved in a held change of kind `edit-conflict`, whichever folder the sync reaches first. For a block that was overwritten, `discard` keeps the config repo's text and remembers the discarded text, so no other folder saves it again, and `use-this` puts the saved text back into the block for the next sync that sees that folder to carry back. For a removed block only `discard` is offered. A block missing from the file is written, not read as a deletion. The old record stays in the index, marked as used, so that every other folder of the app is judged the same way, and it is never used to carry an edit back. `agent-kit-sync uninstall --without-sync` removes a block that has no record of its own only when it holds the old record's text, and leaves an edited block as it is. An older version of the tool does not know these records. Run on a machine with two folders for one app, after both folders have records, it can again read the stale folder's text as an edit and commit it over newer text in the config repo, which is the incident this change prevents. Update agent-kit-sync on every machine.

`agent-kit-sync status` shows the size of each instruction file. Codex reads its global `AGENTS.md` in full; its 32 KiB limit applies only to `AGENTS.md` files in project folders, which agent-kit-sync does not write. Codex reads `AGENTS.override.md` instead of `AGENTS.md` when that file exists, and `agent-kit-sync doctor` reports it.

### How a session gets sections for named repositories

The dispatcher that every app already runs at session start reads the installed copies and adds the ones that apply to the session as added context, before the first model request. Nothing is written into a checkout, an instruction file, or a rule file. A copy applies when the folder the session opened, or any workspace folder, belongs to a repository with the same Git folder as a main checkout that the last sync accepted for one of the names the section lists. The check reads Git's own files and starts no process.

- A linked worktree works at once, wherever it sits (under `~/.local/share/worktrees/sample-app/`, in `sample-app/.claude/worktrees/`, or anywhere else), because its Git files point at the main checkout's Git folder. A new main checkout qualifies at the next sync.
- A clone of the same remote in another folder has a Git folder of its own and gets nothing. A repository nested inside a named one, and a submodule, is a repository of its own and gets nothing from its parent.
- When the named main checkout is gone or cannot be read, a worktree that survives it gets nothing.
- A workspace with several folders loads the union of what each folder earns, each section once. A folder that belongs to no named repository adds nothing and removes nothing, so a workspace holding `sample-app` and an unrelated repository still gets `sample-app`'s sections, and they apply while you work in the unrelated one.
- Each copy also has to pass three checks. It sits under the profile of the settings that registered the hook, with no link anywhere below `installed-project-sections/`, and its text hashes to the value the sync recorded. An edited copy is not delivered until the next sync saves the edit and rebuilds it.
- A line that imports an installed support file, such as `@/path/to/installed/sample-rules/style.md`, is replaced by that file's text, except inside a code fence. A hook's added context does not follow `@` imports by itself. When a section imports anything else, or the sections that apply do not fit in what is left of 10,000 characters after the context other hooks add and a margin of 1,000 (10,000 is Cursor's measured limit, applied to every app because Codex's own budget has not been verified), the session is given the paths of the copies to read in full instead. The project's text comes after what other hooks say when it fits. Otherwise, the list of copies comes first so it survives an app cutting the end of the added context. If the list itself exceeds the limit, it can still be cut; `doctor` does not report that case.

| App | Delivered at | Child agents | What has been checked |
| --- | --- | --- | --- |
| Claude Code | `SessionStart`, which fires again on resume, clear, and compaction | `SubagentStart`, registered only while a copy needs it | The dispatcher's answer to saved startup input, with fake homes. No real session has confirmed it. |
| Codex | `SessionStart` | `SubagentStart`, registered only while a copy needs it; Codex runs it only after the entry is approved | The same. |
| Cursor | Claude Code's `SessionStart` entry, with the copy rendered for Cursor under Claude Code's profile | None. agent-kit-sync adds no context to Cursor's child-agent event, because it has not verified that Cursor reads it. | The same. A machine with Cursor and without Claude Code has no registration yet, and `status` and `doctor` say so. Cursor's cloud agents are not checked. |
| Antigravity | `SessionStart`, through the plugin's hook, as injected steps | None. The dispatcher has no Antigravity child-agent event. | A saved startup request and response only. |
| Kiro | `SessionStart` in the hooks file, CLI V3 only. Text near 3,000 characters or more is given as a list of copies to read | None. Kiro has no child-agent start event; before CLI 3.12, `SessionStart` also runs in sub-agent sessions | The dispatcher's answer to saved startup input. No real session has confirmed it. |

A session that starts outside a matching repository and later works inside one gets none of these sections. Start a new session in the checkout; the same holds for a coordinator that works from another folder. A resumed conversation can keep the text it had. Nothing reaches a session of Claude Code started with `--bare`, an Agent SDK client that leaves out user settings, or an app that has disabled or not approved its hooks.

`agent-kit-sync status` and `doctor` say what each section does on this machine, which routes are registered, and which copy is not delivered and why. With neither repository on the machine, `status` shows where it looked:

```text
Section sample-rules/emulator, meant for sample-app, sample-backend: no repository it names is on this machine (sample-app: no folder named sample-app in /home/me/Projects; sample-backend: no folder named sample-backend in /home/me/Projects).
```

With `sample-app` cloned, it shows:

```text
Section sample-rules/emulator, meant for sample-app, sample-backend: installed for sample-app.
Section sample-rules/release, meant for sample-backend: no repository it names is on this machine (sample-backend: no folder named sample-backend in /home/me/Projects).
```

## Hooks

Each agent app gets one registered command per event, the dispatcher, which runs every synced hook for that event. Changing a hook's code never changes an app's settings. Codex runs a hook entry only after it is approved, and it keeps each approval as a hash of the entry, so changing an entry, such as its timeout, withdraws the approval. After registering, agent-kit-sync approves its own entries through Codex's app server, `codex app-server`: it approves an entry only when the entry is in this machine's Codex `hooks.json`, alone in its group, and every field of it equals what agent-kit-sync writes there, then lists the entries again to confirm. Every other hook still needs your approval in Codex's `/hooks` screen. On a machine whose `approval` policy is `terminal`, agent-kit-sync leaves its own entries for you to approve there too. If the approval fails, an alert says why, every later sync tries again while the alert is open, and `agent-kit-sync repair` always tries again. Each Claude Code entry normally holds its whole command in one string, so a program that rewrites `settings.json` and keeps only each entry's `type` and `command` leaves it working, and the next sync puts back its timeout. Cursor, which runs these entries too, also keeps only the command. On Windows, Claude Code runs the command in Git Bash and Cursor runs it in PowerShell, so every part of it is quoted in a way both read the same. Without Git Bash, Claude Code runs hooks in PowerShell, and the entry says so with `"shell": "powershell"`. When the path to Python or to agent-kit-sync holds an apostrophe together with `$`, a backtick, a typographic double quote, or two backslashes in a row, no quoting suits both, and the entry keeps its arguments in `args`, which Claude Code runs and Cursor cannot. `agent-kit-sync doctor` reports an entry that runs only Python with no script, which is what an entry with its arguments stripped looks like, an entry Cursor cannot run, and a PowerShell entry that has lost its `shell` field.

Codex gives the `SessionEnd` dispatcher three seconds total. Longer `timeout` values on individual synced hooks do not extend that limit.

```toml
[[hooks]]
name = "no-rm"
file = "hooks/no_rm.py"
events = ["pre_tool_use"]
tools = ["shell"]
protocol = "native"
timeout = 600
on_failure = "open"
tests = ["tests/test_no_rm.py"]
```

| Field | Values |
|---|---|
| `events` | `session_start`, `user_prompt`, `pre_tool_use`, `post_tool_use`, `stop`, `subagent_start`, `subagent_stop`, `pre_compact`, `session_end` |
| `tools` | `shell`, `read`, `write`, `edit`, `search`, `web`, `task`, `mcp`; leave it out for every tool |
| `exclude_tools` | A list of canonical tool kinds to skip on `pre_tool_use`, such as `["read", "search"]`; applies only to recognized native tool names. Unknown names, MCP calls, wrappers, malformed input, and failed translations still run the hook. Reads and searches with fields that may carry commands or edits also run it. Other events are unaffected. Can be combined with `tools`. |
| `protocol` | `native`: the hook reads and writes the app's own format, as an existing Claude Code or Codex hook does. `kit`: the hook reads one translated event and writes `{"decision": "allow" | "deny" | "ask" | "continue", "reason", "agent_context", "user_message"}`, the same on every app |
| `args` | Arguments for the hook, such as `["--app", "{{kit.app}}"]`. Placeholders become this machine's values, and `{{kit.app}}` becomes the app that runs the hook. A placeholder with no value on a machine keeps the module off that machine, with an alert |
| `runtime` | `python` (default), `node`, or `bash` |
| `tests` | Test files, run as separate programs; required for every synced hook |
| `timeout` | Seconds before the hook is stopped, 300 when left out. The limit only catches a stalled hook, so set it several times the longest plausible run on a busy computer. Each app's entry for an event allows its hooks' limits added together plus 60 seconds, and at least 120 |
| `on_failure` | `open`: a crash or timeout is reported and the action continues. `closed`: the action is blocked |
| `fork` | `true` runs a `python` hook in a forked copy of the dispatcher instead of a fresh interpreter, which saves the interpreter start (often the whole cost of a hook, and the usual cause of a timeout on a busy machine). The hook still gets its own process, environment, folder, input, output, exit code, and timeout (a hung hook is killed), so `os._exit()` and `sys.exit()` behave as before. The hook must use only the standard library, because the dispatcher runs with `-I -S`: no site-packages and no `PYTHONPATH`. It also must not start threads that outlive its work, and on macOS must not use network proxy lookup (`urllib`, `http.client` through a proxy), which can crash after a fork. Without `os.fork` (Windows) or with `AGENT_KIT_SYNC_NO_FORK=1`, the dispatcher starts a subprocess as before. Default `false` |

On Windows, Bash requirements, hooks, and shell tests use the Git Bash selected by `CLAUDE_CODE_GIT_BASH_PATH`, a standard Git installation, or the Git installation on PATH, in that order. If none is found, they use Bash on PATH. On macOS and Linux they use Bash on PATH.

A hook fails when it exits with a code other than 0 or 2, prints output the dispatcher cannot read, or runs past its timeout. Where an app cannot ask the user to confirm, `ask` becomes `deny` with a reason telling the agent to ask.

When only one `native` hook runs for an event and it does not fail, the dispatcher returns that hook's output, error text, and exit code unchanged, so an existing hook behaves as it did when the app ran it directly. Two cases change the output: agent-kit-sync adds its own alerts, and `ask` becomes `deny` as above. Alerts about something broken join JSON output; alerts that only wait for your decision do not. Plain-text context at session start or prompt submission is returned in the app's JSON form with the alerts added. An alert that cannot be added, after exit code 2 or plain text on other events, is shown at the session's next event. When several hooks run, the dispatcher combines their answers, and a refusal from any hook wins.

Cursor runs the entries in Claude Code's settings but sends its own input: event names such as `preToolUse`, tool names such as `Shell` and `MCP:<tool>`, and transcripts in its own format. When the input has Cursor's `cursor_version` field, the dispatcher gives each hook the input Claude Code would send instead: Claude Code's event and tool names, an MCP tool as `mcp__cursor__<tool>`, file fields named `file_path` and `content`, the shell command's own folder or else the workspace folder as `cwd`, and a copy of the transcript's messages in Claude Code's format, kept in the kit folder's `state/cursor/` folder and removed at a Cursor session start once a week old. Cursor's transcript holds no tool results, so a hook cannot see the answer to a question the agent asked with a question tool. Cursor shows every edit to a file as a `Write` of the whole new text, so a hook sees an edit to an existing file of up to 1 MB of UTF-8 text as an `Edit` from the old text to the new; a larger file stays a `Write`. The answer gets Cursor's own fields, such as `permission` and `additional_context`, next to Claude Code's. Cursor shows the user only the message of a refused tool call or prompt, so a notice meant for the user goes there when there is one, and to the agent on session start, prompt, and tool events otherwise. When the agent stops, Cursor has no place for a notice, so it is dropped, and an alert waits for a later event. Cursor drops added context longer than 10,000 characters, so longer context is cut to fit, and the note at its end gives the path of a file with the whole text. Each registered tool matcher also lists Cursor's names for the same tools.

Antigravity runs the dispatcher entries registered in its managed plugin's `hooks.json` (`SessionStart`, `PreInvocation`, `PreToolUse`, `PostToolUse`, and `Stop`) and sends camelCase payloads with `toolCall` arguments and its own `transcriptPath` format. The dispatcher translates those inputs to Claude Code's format (including mapping Antigravity tools such as `run_command`, `read_file`/`view_file`, `write_file`/`write_to_file`/`edit_file`/`replace_file_content`/`multi_replace_file_content`, and MCP calls, converting whole-file overwrites on existing files to `Edit`, deduplicating `PreInvocation` once per user turn, gating `Stop` on `terminationReason`, and keeping translated JSONL transcripts in `state/antigravity/`). Responses translate back into Antigravity's JSON contract (`allow`, `deny`, native `ask`, `overwrite`, `continue` on stop, and `injectSteps` for context and alerts on `SessionStart` and `PreInvocation`).

Kiro runs the entries agent-kit-sync writes to `~/.kiro/hooks/agent-kit-sync.json` (version `v1`), one command for each event a hook needs. The tool keeps any entry you add to that file and touches no other hooks file. Kiro's [hooks documentation](https://kiro.dev/docs/hooks.md) says only the CLI V3 engine and IDE 1.0 read these files. A V2 session runs none of them, including a local headless run (`--no-interactive`) without `--v3`, and Linux with an older glibc, which starts V2 ([how Kiro picks an engine](https://kiro.dev/docs/cli/agent-harness/)). Programs that drive Kiro through `kiro-cli acp` use V3 by default, and T3 Code starts it with `--agent-engine=v3`, so those sessions read the file. Whether the editor reads the global file is not confirmed. The dispatcher gives each hook Claude Code's tool names. For Kiro's file tools it also gives Claude Code's argument names: `file_path`, `content` (writes and appends), `old_string`, and `new_string` (replacements and appends), and a hook that changes one of them changes Kiro's argument. `semantic_rename` and `smart_relocate` reach edit hooks under Kiro's names, with `file_path` for the renamed file and for a move's destination; a guard on a move's source must read `sourcePath`. An MCP tool ID from Kiro is lowercase, with spaces and hyphens as underscores, other punctuation removed, and at most 64 characters. The dispatcher restores the name of a server agent-kit-sync manages, but not the tool's own name, so a hook that compares an exact MCP tool name such as `mcp__sample-server__look-up` sees `mcp__sample-server__look_up`.

Kiro reads answers differently for each event, and the dispatcher translates: a refused tool call, a rejected prompt, and a request to keep working are written as JSON with exit code 0; context at session start and prompt submission is plain text; `ask` becomes `deny`; and since Kiro's Stop input has no `stop_hook_active`, the dispatcher sets it itself, registering a prompt hook to end the count. Kiro CLI 3.8.1 runs Stop once for each prompt, and a turn that a Stop hook asked for ends without another Stop, so there `stop_hook_active` stays false and a Stop hook cannot loop; the dispatcher's limit of five continued turns guards only an engine that runs Stop again. Kiro's Stop input also has no transcript path and no reply text, so a Stop hook that checks the reply finds nothing to check and passes; `doctor` says so. Alerts reach a session only at its start and on a prompt that no hook rejects. A hook that fails and lets a tool call through cannot be shown in the session, so it is written to `logs/kiro-hooks.log` in the kit folder, and `doctor` points there. There is no `subagent_start` event. A hook can block or change a tool call only from CLI 3.4.0, reject a prompt from 3.7.0, and report a finding after a tool call from 3.10.3; `doctor` names what an older CLI cannot do. Kiro does not document which shell runs a hook on Windows. Each path in the command is written so that it needs no quoting, using the short (8.3) form of a path that holds a space; where Windows gives none, the entries are left out and `doctor` says so. The Kiro editor blocks a tool call or prompt when a hook exits with any code but 0, so an entry for an event that no hook fails closed on also exits 0 when Python, the launcher, or the tool is missing or the dispatcher crashes: on Windows as `cmd /d /c "... || exit 0"`, elsewhere with `|| exit 0`. A compaction entry keeps exit code 2, and only while the launcher is there, because that code cancels the compaction. The wrappers assume that Kiro starts a hook in cmd on Windows and in `sh` elsewhere. The Windows forms were also run in PowerShell; Git Bash would not read them. Which shell Kiro CLI or the Kiro editor starts, and how a live Kiro session treats these commands, is not verified. An entry for an event with a fail-closed hook keeps the plain command. No real Kiro session has run these hooks yet.

If Python moves, such as after an upgrade, the registered commands cannot start. Run `agent-kit-sync repair` in a terminal; the command falls back to any `python3` on the path, or run `python3 ~/.agent-kit-sync/launcher.py repair` directly.

## Agent settings

```toml
[[settings]]
app = "claude"
key = "env.MAX_MCP_OUTPUT_TOKENS"
value = "10000"
```

`key` is a dotted path. With `mode = "contains"` and a list value, agent-kit-sync makes sure the list has those entries and leaves other entries alone. It changes only its own keys. In Codex's `config.toml` it edits one line and keeps comments.

When another program changes a synced setting, agent-kit-sync holds the change and asks whether to keep it and sync it, restore the synced value, or always restore it on this machine.

## Per-machine changes

`~/.agent-kit-sync/machine.toml` holds what only this machine knows. Its policy decides what the machine does by itself:

| Setting | Values | Recommended |
|---|---|---|
| `skills` | `apply`, `ask-code`, or `ask`; omit to use the other policy rows | Set `ask-code` to sync new skills that hold no code and skill changes that touch no code automatically, or `apply` to sync every new skill and skill change automatically |
| `new_items` | `apply`, `ask-code`, or `ask` | `ask-code` |
| `code_changes` | `apply` or `ask` | `ask` |
| `other_changes` | `apply` or `ask` | `apply` |
| `outgoing` | `push`, `ask-code`, or `ask` | `ask-code` |
| `tool_updates` | `apply`, `ask`, or `pin` | `apply` |
| `approval` | `agent` or `terminal` | `agent` |
| `new_apps` | `apply` or `ask`: whether a sync adds every installed app that `apps` and `skip_apps` leave out; `ask` when neither this file nor `kit.toml` sets it | `ask` |
| `repository_policy` | `follow` or `ignore`: whether the config repo's [policy rows](#policy-for-every-machine) replace this machine's | `follow` |

Code means anything that can run or change what agents may do without asking: hooks, scripts, non-Markdown files in skills and files items, tests, executable files, a skill's `SKILL.md` or a subagent definition that can grant tools or run commands, as described below, and settings under `hooks`, `permissions`, `env`, and keys agent-kit-sync does not recognize. Everything else, such as instruction sections and Markdown files, is text. The general `code_changes = "ask"` policy holds incoming code changes for approval. The `skills = "apply"` policy authorizes incoming skill additions and updates automatically; outgoing approval and checks still apply.

`ask-code` installs a new item without asking when it holds no code, and holds a new item that holds any code: a new instruction section, a skill or files item made only of Markdown, or a subagent definition without code fields installs; a new hook, a skill with a script or an `agents/openai.yaml` file, or a subagent definition that grants tools waits for approval. `apply` installs every new item and `ask` holds every new item.

A change is judged by the files it touches, in both directions. A change to the `SKILL.md` of a skill that also has a script is text, and a change to the script is code. A change to the body or description of a subagent definition is text, and a change to a code field in its header, such as `claude.tools` or `codex.sandbox_mode`, or to a `{{kit.hook}}` placeholder, is code. A file added, removed, or made executable is code when it is code before or after the change. A change to an item's own entry in `module.toml` is code when the item holds code before or after it. An incoming change is judged against the version this machine installed, so a code change waiting for approval stays code when a later commit changes only text in the same item.

This machine's own edit to an item installs here at once. A change from another machine to the same item, whether it arrives in the same sync or while one waits, is judged against the version installed here with only that edit laid over it, so it follows these rows like any incoming change, and the edit stays installed while it waits. `decline` pins the item at that version, edit included, and an edit made here after a decline moves the pin with it, so the declined change is not asked about again until you run `agent-kit-sync override MODULE/ITEM remove`; an edit to a file that the declined change also touched is held instead. Moving the pin rewrites the machine file without its comments, as other commands that write it do. After `apply`, `agent-kit-sync undo` pins the item at the version it had before that sync, so it reverses the other machine's change and keeps an edit made here in an earlier sync. These versions are kept as local Git references in the config repo checkout and never pushed, so a fresh clone of the checkout loses them; an item whose installed version one of them named then counts as changed in code from a version this machine cannot read, so when this machine's policy asks before installing a code change to it, it is held and its module stays as installed until you decide, and a pin on one of them keeps its module as installed until you remove or replace the pin.

A skill's `SKILL.md` and a subagent definition are code when their header has a field outside a short list of fields that grant nothing, when their header cannot be read exactly, or when they hold a command that Claude Code runs as it loads a skill. Subagent definitions are checked for the same commands as a precaution. The fields that grant nothing are `name`, `description`, `when_to_use`, `argument-hint`, `arguments`, `disable-model-invocation`, `user-invocable`, `paths`, `metadata`, `license`, `compatibility`, `version`, `model`, and `effort` in a `SKILL.md`, and `name`, `description`, `model`, `effort`, and `color` in a subagent definition, with or without an app's name in front. Any other field is code, such as `allowed-tools`, `hooks`, `shell`, `tools`, `permissionMode`, `codex.sandbox_mode`, or a field an app adds later. A header cannot be read exactly when anything comes before its opening `---` line, including a byte order mark, a zero-width or no-break space, or a blank line, when its opening or closing line holds more than `---`, when it has no closing line, or when a line at its left edge is not a field name followed by a colon and then a space or the end of the line, a `- ` list item, a `#` comment, or a blank line. A command is `` !`command` `` at the start of a line or after a space, or a code block opened with ```` ```! ```` or `~~~!`, with or without spaces before the `!`; a `!` anywhere else, such as in prose about the `!` operator, is text. A change to one of these files is code when it adds, removes, or changes a code field, a command, or a `{{kit.hook}}` placeholder, or when either version's header cannot be read exactly, and text otherwise.

A config repo change to a module's `apps` or `requires` is judged by what it would install or remove on this machine as the machine is now. Code it would install where it was not installed before waits when `code_changes` is `ask`, and text waits when `other_changes` is `ask`; a skill follows the `skills` row instead when that row is set. What it would remove follows the rule for removals in [Policy for every machine](#policy-for-every-machine). A change to the machine itself, such as an app added to or removed from its machine file or a new tag, does not by itself ask, and neither does a change that installs and removes nothing here now. A difference that only a missing runtime or a disabled item or module hides is judged when that runtime appears or the item or module is enabled, and can ask then. A change made in this machine's own config repo checkout is judged the same way. While such a change waits, the whole module stays as installed, and every other incoming change to that module waits with it, text updates included; other modules install as usual. `held` lists it as an `incoming` change named after the module. `apply` installs the module with the fields as they were when the change was held, so a later change to them asks again. `decline` keeps installing the module with the fields this machine accepted before, while its other changes follow the usual rules; a later change to the fields asks again, and `status` lists each declined module. When this machine has no earlier fields for the module, for example because it cannot read the module version it installed, `decline` instead keeps the module exactly as installed, and its other changes keep waiting. To be asked again about a declined change, run `agent-kit-sync override MODULE remove`. When the config repo goes back to the fields this machine has, an earlier `apply` or `decline` is forgotten, so the same change made again asks again. `agent-kit-sync undo` does not reverse a change to a module's fields that this machine accepted. A version of agent-kit-sync older than this one forgets which fields a machine accepted; after updating again, the machine takes them from the module version it last installed, or, for a module whose every item is pinned, from its config repo checkout as the sync finds it.

With `approval = "terminal"`, approving a held change needs `yes` typed in an interactive terminal outside an agent session. An agent that can run commands in a terminal of its own could still type it, so treat this setting as a guard against mistakes, not against a determined agent.

Set `skills = "apply"` under `[defaults]` in the shared `kit.toml` to sync skill additions and updates across machines without individual approval requests, or `skills = "ask-code"` to sync that way only new skills that hold no code and updates that touch no code. A machine can override that choice with `skills = "ask-code"` or `skills = "ask"` under its own `[policy]`. A `kit.toml` must not set `ask-code` for any row while a machine that syncs from it runs a version of agent-kit-sync older than that value, because the older version refuses the whole config repo until it updates. This policy applies only to skills; hooks and settings keep their existing approval rules. Existing checks, pins, disabled items, and local-edit protection still apply. Obsolete incoming skill-approval requests close automatically when the skill is accepted by policy. Invalid shared policy values are reported before installation; sync preserves installed configuration and can fetch a corrected repository version on a later run.

### Apps installed later

Set `new_apps = "apply"` under `[defaults]` in the shared `kit.toml`, not under `[policy]`, and each sync adds every supported app it finds on a machine to that machine's `apps`, then installs for it and registers its hooks in the same run. A newly pushed value takes effect one sync later, because the app is added before the config repo is fetched. A machine's own `new_apps` row under `[policy]` replaces the shared value. Cloud machines are left as they are. The sync report names each added app, a background run writes the same line to `logs/sync-background.log`, and `status` keeps naming it. Adding an app rewrites the machine file without its comments.

To keep an app out of one machine, list it in the machine file, outside any table:

```toml
skip_apps = ["kiro"]
```

A skipped app is never added, and `status` and `doctor` stop naming it. If an app is in both lists, `apps` wins. To remove an app a machine already syncs to, add it to `skip_apps` and remove it from `apps`; the next sync removes the skills, subagents, and agent settings it installed there. Sections in `CLAUDE.md` and `AGENTS.md`, hook entries in Claude Code and Codex, and MCP server entries stay; delete them by hand.

An added app is treated as at setup: a different file where a skill or subagent would go is left alone and held, while a synced agent setting or MCP server replaces one of the same name. A skill folder of the same name with no conflicting file receives the skill, and its other files become part of the skill at the next sync.

### Policy for every machine

A `[policy]` table in the shared `kit.toml` sets rows for every machine at once. Its rows replace each machine's own rows, including rows the machine file sets explicitly:

```toml
[policy]
skills = "apply"
new_items = "apply"
code_changes = "apply"
other_changes = "apply"
tool_updates = "apply"
```

The table can set only `skills`, `new_items`, `code_changes`, `other_changes`, and `tool_updates`. It can never set `outgoing` or `approval`, which stay with each machine. A machine that should keep its own rows sets `repository_policy = "ignore"` under its own `[policy]`; the default is `"follow"`.

The order, with each step replacing the one before it: the built-in defaults, `defaults.skills` in `kit.toml`, the machine file's `[policy]` rows, and then the `[policy]` rows of `kit.toml` unless the machine ignores them. Disabled and pinned items stay as they are under any policy, so an item declined earlier stays off until you enable it. A synced hook still installs only after its tests pass on the machine. The removal of an item that holds code, such as a hook, judged on the version the machine installed, applies without asking only when both `code_changes` and `other_changes` are `apply`, because it removes the item's text too; the removal of any other item follows `other_changes`. The `skills` row does not decide removals.

When a sync brings a changed `[policy]` table, changes held under the earlier rows install in the same sync, and their held entries and alerts close. A `tool_updates` row takes effect one sync later, because each run decides whether to update itself before it fetches the config repo.

A `kit.toml` whose `policy` is not one table, or that sets an unknown row, a row it may not set, or a value a row does not accept, is refused before anything installs, with the file and the key named. Each machine then ignores the whole `[policy]` table, including its valid rows, keeps its own rows, and can still fetch the correction. A `kit.toml` that cannot be read or parsed is handled the same way, and `status` and `doctor` say that the machine ignores its defaults and `[policy]` table. A misspelled row in a machine file is accepted, so it cannot stop that machine from syncing, but `status` and `doctor` name it. `status` and `doctor` show each row's value and where it came from.

An edit to the `[policy]` table in a machine's config repo checkout is committed and pushed at the next sync, like any other checkout edit that passes the checks, with no approval step; the `outgoing` setting does not apply to it. Anyone who can push to the config repo can set these rows for every machine that follows them. A machine that should keep its own rows sets `repository_policy = "ignore"`.

The machine file also sets this machine's projects folder and worktrees folder. When it sets no projects folder, agent-kit-sync uses a folder in the home folder named by `defaults.projects_folder_name` in `kit.toml`, or `Projects` when that is not set. When it sets no worktrees folder, agent-kit-sync uses a folder inside the projects folder named by `defaults.worktrees_folder_name`, or `_worktrees` when that is not set (`.worktrees` on Windows). `agent-kit-sync doctor` shows each folder it uses this way.

The worktrees name is a child directory: with projects in `D:\Projects`, the Windows default is `D:\Projects\.worktrees`. Setup reuses existing directories and creates missing required subdirectories after you approve the parent folder.

Declining a new item disables it on this machine. Later syncs leave disabled modules and items out of incoming approval requests and close any earlier incoming request for them. Saved local edits still wait for their own decision. Enabling a previously declined item asks for approval again before its first installation when `new_items = "ask"`.

An override changes one module or item on this machine only:

| Command | Effect |
|---|---|
| `agent-kit-sync disable MODULE/ITEM` | Not installed here |
| `agent-kit-sync override MODULE/ITEM replace --file FILE` | A local file is installed instead |
| `agent-kit-sync override MODULE/ITEM prepend --file FILE` | Local text goes before the synced text |
| `agent-kit-sync override MODULE/ITEM append --file FILE` | Local text goes after the synced text |
| `agent-kit-sync override MODULE/ITEM pin` | Stays at the current version until you remove the pin |

`replace`, `prepend`, and `append` do not change a Codex subagent: Codex's copy is still written from the synced file, with no notice. For a Kiro subagent they apply to the Markdown that the JSON is made from.

A local module has the same layout as any module, lives in `~/.agent-kit-sync/local/modules/`, and never syncs. Use it for anything about one employer or one machine.

## The status folder

Every machine keeps its status files in `_status` inside the projects folder, with the same name on every operating system. Rules and hooks in a config repo can point at `{{kit.projects}}/_status/exclusions.md` and `{{kit.projects}}/_status/state/commitments.md`. Each sync does this before it installs anything:

- It creates `_status` and `_status/state` when they are missing, and creates the projects folder itself when it is missing and its parent folder exists. It never moves, renames, merges, or deletes an existing folder.
- It creates `_status/state/commitments.md` when that file is missing. The starter file says it is this machine's company-commitments list, that it has not been gathered yet, and that the open-loops sweep fills it. An existing file is never touched, and the list's contents never sync, because each machine gathers its own.
- When a folder named `status` also exists in the projects folder, it leaves that folder alone and raises the alert `status-folder-retired`, which names `status` and `_status`. Ask the user whether `status` holds files to copy into `_status`, then let the user remove it.
- When it cannot create a folder or file, it raises the alert `status-folder-create` with the error.

A config repo can also keep the exclusions list itself in sync with a files item that sets `projects_path = "_status/exclusions.md"`; see "Add something to sync".

Sync refuses any config item whose installed text refers to `{{kit.projects}}/status/` (the retired name), so one machine's edit cannot rename the folder for the others. The module that holds the reference keeps what it installed earlier, and the error names the source file and the line within the text it installs. This check is always on. A machine that still has a `state/status-directory-migration.json` receipt from an earlier version also refuses references to the source folders that receipt records while those folders are missing.

## Shared memory

`agent-kit-sync remember "RULE"` adds a rule to a shared memory section that every app on every machine reads. `agent-kit-sync forget ID` removes one. Each app's own project memory stays on its machine.

## Updates to agent-kit-sync itself

Each sync fetches this repository's main branch. A new version is installed beside the running one and runs a self-test, and only then becomes current; a failing version is never used. The two previous versions are kept. Set `tool_updates = "ask"` to approve each update with `agent-kit-sync update --apply`, or `"pin"` to stay where you are. A `tool_updates` row in the config repo's `[policy]` table replaces the machine's own row, but only a version that knows that table reads it. A machine whose own row is `"ask"` or `"pin"` and that runs an older version therefore needs `agent-kit-sync update --apply` once; after that it follows the config repo's row.

## When something goes wrong

A change that waits for your decision, such as a held change or an available update that this machine's policy asks about, is quiet. It raises no desktop notification and puts no line in any session or in any agent's context. It waits in `agent-kit-sync status` and `agent-kit-sync held` until you ask an agent to look at it, and the agent then follows the bundled `agent-kit-sync-resolve` skill. An edit in the config repo checkout that failed the checks and was set back is not quiet, because the edit did not take effect: it is reported like any other problem.

An alert about something broken, such as a failed sync, a hook that fails its tests, or an unfinished merge in the config repo checkout, raises a desktop notification and appears in open main sessions (one line shown to you and one line telling the agent which command shows it). Repository-specific alerts (mirror and project item alerts) appear in-session only in that repository, in `agent-kit-sync` itself, and in non-repository main sessions. Delegated child threads, and native subagent calls that Claude Code or Codex marks as subagents, receive no in-session alerts. Cursor documents subagent fields only on its subagent start and stop events, so a Cursor subagent's tool calls can still receive them, and suppression is not verified for Antigravity or Kiro native subagents. Desktop notifications and `agent-kit-sync status` remain global. When you ask an agent to resolve an alert, it follows the bundled `agent-kit-sync-resolve` skill.

| Command | Use |
|---|---|
| `agent-kit-sync status` | Each policy row and where it came from, open alerts, held changes, skipped modules, file sizes, and items not in your config repo |
| `agent-kit-sync held` | Each held change and its choices |
| `agent-kit-sync held show ID` | Each file a held change saved, where it is, and what it holds |
| `agent-kit-sync held resolve ID CHOICE` | Apply a choice |
| `agent-kit-sync doctor` | Check prerequisites, registrations, and Codex approvals |
| `agent-kit-sync repair` | Register the dispatcher again, after Python moved |
| `agent-kit-sync undo` | Reverse the most recent run that changed anything |

Two examples of held changes:

- **Another program reset a setting.** `held` shows `setting`, with the new value. Choose `always-restore` if the same program keeps doing it.
- **Two machines changed the same lines.** `held` shows `merge-conflict`. The other machine's version is installed, and this machine's is saved; choose `use-this` to keep this machine's instead. If a sync was killed during the merge and you finished it by hand, the checkout holds the version you committed, and `use-this` still writes this machine's saved one.

When a sync is stopped during its merge, for example by a shutdown, and you finish that merge yourself, keep or delete each file that one machine had deleted and the other had edited. For a file you keep, the next sync adds back a missing entry in `module.toml` or `kit.toml`, so the item stays installed.

When Git cannot read the config repo, for example on a machine out of memory, agent-kit-sync shows Git's error, leaves undone whatever depends on that read, and tries again at the next sync. A damaged branch in the config repo checkout, such as a branch file a crash left empty, stays an error until you repair the checkout.

While the config repo checkout has a conflicted file, or a merge, cherry-pick, revert, rebase, or `git am` that is neither finished nor canceled, even one that stopped without a conflict, or a detached HEAD (no branch checked out), a sync does not commit, merge, install, or push, so conflict markers never reach another machine and a detached commit is never pushed over the branch. The commands that would write there refuse: `add` to a synced module, `remember`, `forget`, `undo` of a run that made commits, and the `held resolve` choices that change the checkout. `uninstall --yes` stops too, before it removes anything, because its last sync cannot save your edits in the checkout. The alert and `status` name the state. In the checkout folder, resolve each conflicted file, stage it with `git add`, and finish, or cancel:

| State | Finish | Cancel |
|---|---|---|
| Merge | `git commit` | `git merge --abort` |
| Cherry-pick | `git cherry-pick --continue`, or `--skip` | `git cherry-pick --abort` |
| Revert | `git revert --continue`, or `--skip` | `git revert --abort` |
| Rebase | `git rebase --continue`, or `--skip` | `git rebase --abort` |
| `git am` | `git am --continue`, or `--skip` | `git am --abort` |
| Conflicted files only, as after `git stash pop` | `git add` or `git rm` each file | No Git command cancels it |

For a detached HEAD, the alert gives the commands that check a branch out again. When the commit checked out is on no branch, the first of them, `git branch kept-commits`, keeps it.

`--skip` leaves out the commit or patch the operation stopped on, as when Git says nothing is left to commit. Canceling discards work done in the operation, such as conflict resolutions, and can remove commits it already made. If you did not start it, cancel it only if nobody needs that work. For conflicted files with no operation, `git reset --merge` puts them and every staged change back to the last commit; run it only if nobody needs those changes or they are saved elsewhere, as a conflicted `git stash pop` keeps its stash in `git stash list`.

## Cloud sessions

agent-kit-sync does not support cloud sessions, such as Claude Code on the web. A cloud session starts from a fresh copy of the repository it works on and does not read your home folder's skills, subagent definitions, hooks, or instructions, so nothing agent-kit-sync installs on your machines reaches it. To use a skill or subagent definition in a cloud session, commit it to that repository's `.claude` folder.

## Commands

| Command | What it does |
|---|---|
| `sync` | Run a sync now |
| `status` | Show alerts, held changes, and what is installed |
| `held` | List, show, and resolve held changes |
| `mirrors --dry-run` | Print what the project mirrors would commit, writing and pushing nothing |
| `mirrors --start OWNER/REPO` | Allow the first commit to a repository, then sync |
| `add PATH --module MODULE` | Add an item |
| `disable`, `enable` | Turn a module or item off or on here |
| `override` | Set or remove an override |
| `which PATH` | Show which item an installed file came from |
| `remember`, `forget` | Manage shared memory |
| `vault` | Unlock, lock, add, inspect status, or diff encrypted vault bundles |
| `test [MODULE]` | Run module tests without pushing; exits 3 when tests only timed out |
| `doctor` | Check this machine's setup |
| `repair` | Register the dispatcher with this machine's Python |
| `undo` | Reverse the most recent run |
| `update` | Show or apply a held tool update |
| `install` | Install from a config repo without questions |
| `setup` | The steps the setup skill runs |
| `uninstall` | Remove agent-kit-sync from this machine |

## Uninstall

`agent-kit-sync uninstall --yes` runs one last sync so your latest edits reach the config repo. It stops before removing anything, shows why, and exits with an error when that sync fails, when commits in the config repo checkout are not pushed, when held changes wait, or when the checkout has a conflicted file or an unfinished merge, cherry-pick, revert, rebase, or `git am`. It also stops when Git did not answer in time about an edit or a vault file, because the change may not be in the config repo yet; run it again. Offline, the sync cannot fetch, so uninstall stops; the sync has already committed the edits it could carry back in the config repo checkout, and uninstall works once the machine is online again.

`agent-kit-sync uninstall --yes --without-sync` removes agent-kit-sync without that sync and past all of those stops, for a machine that cannot sync, such as a broken installation. Edits not yet synced are then not carried back to the config repo. Copies, instruction blocks, and settings edited since agent-kit-sync last wrote them are left as they are, and the config repo checkout, with any commit it has not pushed, and the held changes stay in the kit folder. It still needs a `machine.toml` it can read, because that file says where agent-kit-sync installed.

When it goes ahead, uninstall removes its marked blocks, the setting keys it added, its hook registrations, its checkout hook in each repository, and the files it installed. It restores the files and values those replaced. Everything else in those files stays as it is. The kit folder, `~/.agent-kit-sync`, stays so you can inspect its backups and logs; delete it yourself. An app session that was open during the uninstall can still hold the removed hooks. The sync they start, and the checkout hook, do nothing until a command that installs is run: `sync` without `--background`, `setup apply`, `setup register`, `install`, `repair`, or `mirrors --start`. `update`, `setup check`, `setup scan`, and `setup report` leave this as it is. `uninstall` without `--without-sync` runs such a sync first, so one that then stops on a held change or a failed sync leaves the tool installed and the block ended, and one that goes on sets the block again. `status` and `doctor` say when it is in effect.

## Security

Code reaches your machines in four ways:

- Anyone who can push to your config repo can change what runs on every machine that syncs from it.
- An agent on any of your machines can edit a hook, including an agent misled by text it read, such as a web page.
- This repository's main branch reaches every machine with `tool_updates = "apply"`. Changes go through pull requests, and pull requests from anyone but the owner need the owner's approval. Relevant local checks and independent review with fresh context are the default before merging. Hosted tests run only when explicitly requested and are not required to merge; other branch protections still apply. See [CONTRIBUTING.md](CONTRIBUTING.md).
- A plugin enabled by a synced setting is installed and updated by its agent app, outside agent-kit-sync's checks.

Your protections are the checks, the policy settings `code_changes`, `outgoing`, `tool_updates`, and `approval`, the blocklist, and the public repository warning.

A `[policy]` table in `kit.toml` removes the per-machine protections of the rows it sets on every machine that follows it. Each row governs its own kind of code, and code then installs and runs on those machines without approval: `new_items = "apply"` covers every new item, including new hooks and scripts, except a skill when the `skills` row is set, because a skill then follows `skills`; `new_items = "ask-code"` covers only new items that hold no code; `code_changes = "apply"` covers changes to existing hooks, scripts, and other code, and, together with `other_changes = "apply"`, removals of items that hold code; `skills = "apply"` covers new and changed skills, including the scripts inside them, whatever `new_items` and `code_changes` say, and `skills = "ask-code"` covers only new skills that hold no code and skill changes that touch no code. Only a hook has to pass its tests on a machine before it installs there; scripts are not tested. `other_changes = "apply"` covers text changes and removals of items that hold no code. With `tool_updates = "apply"`, every merge to this repository's main branch runs on those machines after its self-test. The table can never set `outgoing` or `approval`, so each machine still decides what leaves it and how held changes are approved. An edit to the table in any machine's config repo checkout is committed and pushed at the next sync with no approval step, like any other checkout edit that passes the checks, and anyone who can push to the config repo can set these rows for every machine that follows them. To keep a machine's own rows, set `repository_policy = "ignore"` under `[policy]` in its `machine.toml`. A machine that runs a version older than the `[policy]` table and has its own `tool_updates` row set to `ask` or `pin` keeps that version until you run `agent-kit-sync update --apply` on it once. Each app's own hooks screen shows only the dispatcher, so it does not show synced hook code. agent-kit-sync relies on your machine's own Git credentials for repository access. When you enable encrypted vault syncing (`[[vault_files]]`), each machine stores its vault passphrase in the operating system credential store (Windows Credential Manager, macOS Keychain, or Linux Secret Service with a restricted `0600` file fallback); encrypted bundles use AES-256-GCM with scrypt key derivation and never commit plaintext secrets to the config repo.

## Current limits

- Cursor's, Antigravity's, and Kiro's settings are not supported yet.
- Kiro subagents are written as JSON, which Kiro CLI 3.8.1 lists (it ignores Markdown agent files), with `name`, `description`, `prompt`, `tools`, `permissions`, and `model` only. `permissions` is always an empty rule list, `{"rules": []}`, which allows and denies nothing. Without it, a Kiro CLI that starts its V3 engine [upgrades](https://kiro.dev/docs/cli/v3/upgrade-agent.md) a file naming `web_fetch` in place, adding the whole `web` category and a rule that allows reading files; with it, `kiro-cli agent upgrade` 3.8.1 leaves the file alone. It reports a copy that names a tool such as `web_fetch` as out of sync, and Kiro's upgrade menu can [rebuild](https://kiro.dev/docs/cli/v3/upgrade-agent.md) such a file if you choose it there; the next sync holds a rebuilt copy as your edit. `agent-kit-sync status` does not list the `.json.bak` file such an upgrade left beside a copy. Nothing is pre-approved, and `kiro.model` is the only way to set a model. No `resources` are added: the [agent configuration reference](https://kiro.dev/docs/custom-agents/configuration-reference.md) says custom agents inherit steering files, skills, and `AGENTS.md`, while the [steering](https://kiro.dev/docs/steering.md) and [skills](https://kiro.dev/docs/skills.md) pages say they do not load by default. No real Kiro session has settled which is right.
  - **What a Kiro copy follows.** What a source allows is the limits Claude Code reads (plain fields and `claude.` fields) plus any app's read-only setting. `kiro.tools` is the author's explicit grant for Kiro: it can grant more than `tools`, denials and read-only settings still apply on top of it, and it waives nothing else. This rule is for Kiro's copy. Claude Code permission rules in settings, and instructions in the body, do not carry over.
  - **Every header field must be understood, or there is no Kiro copy.** These are converted: `tools`, `claude.tools`, `disallowedTools`, `claude.disallowedTools`, `permissionMode`, `claude.permissionMode`, `readonly`, `cursor.readonly`, `codex.sandbox_mode`, `kiro.tools`, and `kiro.model`. These change nothing a subagent may do: `name`, `description`, `model`, `effort`, `color` (the last three also with any lowercase prefix other than `kiro.` in front, even a misspelled app name), `autoCompactWindow`, `claude.autoCompactWindow`, `codex.model_reasoning_effort`, and `experimental` or `claude.experimental` holding only `cacheTtl`. `antigravity.tools`, `antigravity.subagent`, `antigravity.mainAgent`, and `codex.sandbox_mode` set to `workspace-write` or `danger-full-access` are left out, but only when the header states a tool list (`tools`, `claude.tools`, or `kiro.tools`); without one there is no Kiro copy. Any other field gets no Kiro copy, among them `hooks`, `mcpServers`, `skills`, `memory`, `maxTurns`, `isolation`, `background`, `initialPrompt`, another `kiro.` field, and a misspelled name. So a subagent with `hooks` has no Kiro copy.
  - **Also refused:** a header that cannot be read exactly (it must start with `---`, hold each field as `key: value` at the left margin, and close with `---`), a field written twice, both `tools` and `claude.tools`, `permissionMode: dontAsk` (Claude Code denies what would prompt, and Kiro would ask a person instead), an unknown `permissionMode`, `readonly`, or `codex.sandbox_mode` value, a `tools` or `disallowedTools` entry that does not read as a tool name, a denied name that is neither a Claude Code tool nor an MCP name, a denied wildcard other than `*`, `mcp__*`, or `mcp__SERVER__*`, and a result with no tool at all, because what Kiro does with an empty `tools` list is not documented.
  - **Tools.** With no tool list, the copy gets `@builtin`, which does not include MCP servers. In a tool list, `Glob`, `Grep`, `LS`, `WebFetch`, and `WebSearch` each become one Kiro tool: `file_search`, `grep_search`, `list_directory`, `web_fetch`, and `remote_web_search`. Those names come from Kiro's [built-in tools](https://kiro.dev/docs/tools.md) page; `kiro-cli agent validate` 3.8.1 accepts any name, so they are not verified on that version. `Read` becomes the category `read`, `Write`, `Edit`, `MultiEdit`, and `NotebookEdit` become `write`, `Bash` and `PowerShell` become `shell`, and `Agent` and `Task` become `subagent`, although Kiro has finer file and shell tools. So `Read`, `Write`, `Edit`, `Bash`, or `Agent` grants its whole category: `Read` alone can also search files, and `Edit` alone can also delete them. Whether Kiro's `read` category includes its `code` tool, and whether that tool can change files, is not verified in a live session. `BashOutput`, `KillShell`, and `KillBash` only read or stop a shell that is already running, so allowing one grants nothing. Another Claude Code tool with no Kiro selector, such as `TodoWrite`, grants nothing, and neither does a scoped rule such as `Bash(git:*)`. When `kiro.tools` is not set, `doctor` names the listed tools that Kiro has no way to grant; it does not name one that a denial or a read-only setting removes.
  - **Denials and read-only settings.** A denial of any tool in a category removes the whole category, also from `kiro.tools`, and so does a denied scoped rule. Denying `BashOutput`, `KillShell`, or `KillBash` removes `shell`. Both fields of each pair count: `disallowedTools` and `claude.disallowedTools`, `permissionMode` and `claude.permissionMode`, `readonly` and `cursor.readonly`. `permissionMode: plan`, `readonly: true`, and `codex.sandbox_mode: read-only` remove `write`, `shell`, and `subagent`, since a subagent could write for it. `web` and an MCP server that a tool field names stay.
  - **What happens on a refusal.** When the module's own file is refused for one of the reasons above, only the Kiro copy is left out: the other apps' copies are written as usual, an installed Kiro copy is removed, and an alert says why the subagent is not available in Kiro on this computer. The exception is a Kiro copy that was edited and whose edit cannot be carried back: the whole subagent is then held, so the other apps' copies do not get the source change until the held change is resolved. Another error in the file, such as a bad placeholder, stops the module's sync as before. A local `replace`, `prepend`, or `append` override is applied to the Markdown after the module's own file converts: the file is filled in first, and the local text is taken as written. A replacement file is a whole subagent file. When the override leaves a file that is refused, the alert says to fix the override. An earlier Kiro copy that was edited on this computer is kept, and so is one that could not be removed; the alert says which, that Kiro still uses it, and that it may allow more than the new source. An edit of an overridden Kiro copy is not carried back.
- Kiro's skills page says CLI 3.7.1 and later reads `.agents/skills`; it says nothing about the Kiro editor, so a skill that Codex gets may not appear there.
- Sections for named repositories reach only a session that starts inside a matching repository, and a real client session has not yet confirmed delivery for any app. Cursor-only machines and Antigravity child agents have no route.
- Skills from other repositories, such as public skill collections, cannot be added as sources yet.
- Project mirrors need Git 2.29 or later.
- A new worktree gets its project items at creation only with Git 2.54 or later. A clone made after the last sync gets them at the next sync.
- A project mirror has not been checked against running apps: whether each app loads the copies, including the Antigravity tool names, is untested.
- `uninstall` cannot remove files from a main checkout or linked worktree that is away at the time.
- While a main checkout is reached through a symbolic link or junction, as when the projects folder has become one, its project files and those in its linked worktrees stay as they are and stay active. They are not updated or removed, and the alert counts the checkouts.
- Test results cover only the systems on which the tests actually ran. The optional **Tests** workflow can test agent-kit-sync on Linux, macOS, and Windows on demand. Your own hooks are tested on Windows only when a Windows machine installs them.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md).

## License

MIT. See [LICENSE](LICENSE).
