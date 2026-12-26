---
name: agent-kit-sync-add
description: Add a skill, subagent definition, hook, instruction section, setting, or support file to Agent Kit Sync when the user requests a shared or machine-local installation.
---

# Add something to agent-kit-sync

Keep a repository-specific skill in its repository so it travels with a clone. When the user asks to create or update that skill, do the work in the repository. Ask about, suggest, or set up personal installation for the skill only when the user explicitly requests it. Otherwise, skip the installation steps below.

1. Ask the user which module it belongs to. A module groups items that work together, such as a rule's instruction section and the hook that enforces it. Recommend an existing module when one fits; otherwise suggest a short lowercase name with hyphens.
2. Ask whether it should sync to every machine or stay on this one. Recommend a local module for anything about one employer, one machine, or one service only this machine runs. For a personal installation limited to named repositories, use the config repository module and set the machine scope with tags as needed.
3. Cross-platform portability across macOS, Windows, and Linux is a hard requirement: nothing that runs on Windows may break on macOS, or vice versa, unless the module explicitly restricts platforms with `requires.os`. For a hook or script, or a skill or support file that holds one, follow the `portable-scripts` skill first. It is required: report its macOS, Windows, and Linux verdict to the user, and stop until every system the module installs on passes or the user decides otherwise.
4. For a personal installation limited to named GitHub repositories, follow the project skill and subagent steps below. For other items, run `{{kit.cli}} add PATH --module MODULE`. Add `--local` for a local module. For one section of `CLAUDE.md` or `AGENTS.md`, add `--heading "HEADING"`; the original text is wrapped in markers in place. For a hook, add `--events` with the events it handles, such as `pre_tool_use,stop`, and `--tests` with its test files; a synced hook without tests is refused.
5. Open the module's `module.toml` and check the new entry:
    - For a hook, set `tools` to the tools it handles, `timeout`, and `on_failure` (`closed` only when the action must not proceed if the hook fails), and check that its tests are listed under `tests`.
    - For a skill whose `SKILL.md` mentions paths, use placeholders such as `{{kit.literal home}}` and list the file under `templates`.
    - For a subagent definition, write a header field that only one app understands with that app's name in front, such as `claude.tools`. Put body lines that only some apps should see between a `{{kit.literal only claude}}` line and a `{{kit.literal end}}` line; this works in Markdown files only.
    - For a hook that runs only while one subagent works, set the hook's `events = []` and call it from the subagent definition with `{{kit.literal hook MODULE/HOOK}}`.
6. Run `{{kit.cli}} test MODULE`. Fix every failure before you sync, including a line the portability check reports. Then run `{{kit.cli}} sync`. For a project skill or subagent, verify the expected installed files and check `{{kit.cli}} status` for alerts.

## Personal installation for named repositories

Use these steps only when the user explicitly requests personal installation limited to specific GitHub repositories. Step 4's `add` command creates a global item, so make the project entry directly in a registered module instead. Keep all source edits in the config repository. Copy the skill source into the module, including `SKILL.md` and its required supporting files. For a module named `review`, the source can be `modules/review/skills/AB-review/SKILL.md`. Ensure `kit.toml` registers the module.

Add an entry to `modules/review/module.toml`. This example targets machines tagged `personal`, excludes machines tagged `work`, and applies to a single repository. Use the requested repository names and the machine tags that match the user's scope. Omit `requires` if no tag restriction was requested. Put `requires` before all item tables.

```toml
requires = { tags = ["personal"], exclude_tags = ["work"] }

[[project_skills]]
name = "AB-review"
dir = "skills/AB-review"
repositories = ["example-org/sample-app"]
```

A subagent uses `[[project_agents]]`, with the same source file as `[[agents]]`. `apps` is optional and narrows the module's apps.

```toml
[[project_agents]]
name = "pre-merge-reviewer"
file = "agents/pre-merge-reviewer.md"
repositories = ["example-org/sample-app"]
apps = ["claude", "codex"]
```

Each `repositories` value is a distinct literal GitHub `owner/repository` pair. The configured projects folder must contain a direct child named `sample-app`, ignoring case. Check its effective Git origin with `git -C PATH remote get-url --all origin` and confirm it resolves to the allowed GitHub repository. The main checkout and every linked worktree of it receive the files. A skill goes to `.claude/skills/AB-review/` for Claude and `.agents/skills/AB-review/` for Codex, Cursor, Antigravity, or Kiro. A subagent goes to `.claude/agents/NAME.md` for Claude, `.codex/agents/NAME.toml` for Codex, `.agents/agents/NAME.md` for Antigravity, and `.kiro/agents/NAME.json` for Kiro; Cursor gets `.cursor/agents/NAME.md` only when neither Claude nor Codex gets the item. With Git 2.54 or later, a new worktree gets the files as `git worktree add` creates it; with an older Git, at the next sync. `{{kit.cli}} status` says which applies and counts the worktrees.

After syncing, check each intended checkout in the provider's skill list. For Codex, request `skills/list` with each checkout in `cwds` and `forceReload` set to true. Verify the skill's name, enabled state, repository scope, and local path. For a subagent, check the app's agent list after starting it in the checkout. Check that an unrelated checkout has no such entry. If discovery fails, inspect the installed files, machine tags, project folders, Git origins, and sync alerts. Edit the source in the config repository for later changes.

## Hooks and copies for named repositories

A hook that should run only in certain repositories uses `[[project_hooks]]`: the fields of `[[hooks]]` plus `repositories`, added by hand to a registered module's `module.toml`. It needs tests like any hook. After the sync, `{{kit.cli}} status` says where it runs.

When the user wants the subagents and skills stored in a repository to reach the other apps, use `[[project_mirrors]]`. Tell the user first that each sync commits generated copies and pushes them directly to the repository's primary branch.

```toml
[[project_mirrors]]
name = "sample-copies"
repositories = ["example-org/sample-app"]
kinds = ["agents", "skills"]
```

Optional fields are `exclude` (`agents/NAME`, `skills/NAME`, or `APP:agents/NAME`), `commit_trailers`, and `skip_marker`. The module's `apps` list picks the target apps. Nothing is committed to a repository until it is started. After the sync, which fetches the primary branch and raises an alert naming both commands, run `{{kit.cli}} mirrors --dry-run` and show the user what it would commit. Only when the user agrees, run `{{kit.cli}} mirrors --start OWNER/REPO`. A repository whose branch already holds `.agents/agent-kit-sync-copies.json` is started already, and deleting that file stops the mirror. After the sync, check `{{kit.cli}} status` for skipped items and alerts. A subagent gets no copy for an app that cannot express its limits.

`settings` and `mcp_servers` cannot name repositories. Put those in the repository's own files, or set them for the user account.

A setting is added by hand to `module.toml`:

```toml
[[settings]]
app = "claude"
key = "env.EXAMPLE"
value = "1"
```

Use `mode = "contains"` with a list value for a list that other software also adds to.

## Encrypted credential vault and MCP servers

To sync ignored secret files (`.env`, `.env.local`, signing keys, or shared credentials across machines), unlock the vault once per machine with `{{kit.cli}} vault unlock` and add a file with `{{kit.cli}} vault add PATH --module MODULE` (pass `--repository OWNER/REPO --target RELPATH` for files belonging to repositories not yet cloned locally). Repositories not cloned on a machine are skipped cleanly without creating empty directories.

For cross-app MCP servers, declare `[[mcp_servers]]` in `module.toml` and reference decrypted secrets from `~/.agent-kit-sync/local/secrets/` with `secret_env`:

```toml
[[mcp_servers]]
name = "supabase"
transport = "stdio"
command = "npx"
args = ["-y", "@supabase/mcp-server-supabase@latest"]
secret_env = { SUPABASE_ACCESS_TOKEN = "supabase.env:SUPABASE_ACCESS_TOKEN" }
```

Managed `stdio` servers run through `{{kit.cli}} run-mcp MODULE/NAME`, injecting `secret_env` at launch time without writing plaintext credentials into agent config files.
