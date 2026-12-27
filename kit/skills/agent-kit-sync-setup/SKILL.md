---
name: agent-kit-sync-setup
description: Set up agent-kit-sync on this machine for the first time, or add this machine to an existing config repo. Use when the user asks to set up, install, or onboard agent-kit-sync, or to sync their skills and hooks to a new computer.
---

# Set up agent-kit-sync on this machine

Protect the user's desktop and memory before running setup or verification. Keep automated Windows launchers and every nested child hidden. Use the tool's `processes` helper for Python child commands; never combine `CREATE_NO_WINDOW` with `DETACHED_PROCESS` or `CREATE_NEW_CONSOLE`. Open a visible terminal only when the user explicitly requests that interactive window. Run checks sequentially, inspect available memory before heavy work, bound runtime and output, and use mocked process controls before the smallest native check. Do not use repeated real-process launches, stress loops, or parallel test runs to investigate startup behavior. A background sync must reserve its single-worker ownership before spawning or waiting for the repository lock. Stop new launches if unexpected windows or memory pressure appear; preserve other tasks' processes.

Run each step below in order. Steps that run a command print JSON; read it before the next step. The user answers every question before anything in an agent app's folders changes. Ask each question with your app's question tool, one decision per question, and give a recommendation for each.

Make each question understandable on its own. Explain what each skill, agent, hook, or instruction does, which apps it affects, what the machine does today, and what the proposed change would do. For a replacement, describe the meaningful differences and any local behavior or support files it would remove. For a merge, describe which parts of each version survive and show the merged text before asking to apply it. Put this information in the question; a list of names, a diff, or a linked report alone is insufficient. Keep an unanswered or unclear item pending while continuing independent approved work.

The command is `{{kit.cli}}`. On a machine without agent-kit-sync, the README's setup prompt has you clone the tool repo first. Until step 2 finishes, run each command as `python3 -I -S CLONE/bootstrap.py setup ...`, where CLONE is that clone's folder; on Windows use `py -3` in place of `python3`.

## 1. Check prerequisites

Run `{{kit.cli}} setup check`.

- If `git.ok` or `python.ok` is false, show the user the matching command from `install_commands` and stop until they have installed it.
- Note the apps listed under `apps`. Only these apps get copies. If the user wants one of them left out for good, put it in `skip_apps` in the answers file and leave it out of `apps`.

## 2. Choose the config repo

Ask the user whether they already have a config repo. Recommend a private repository on their own GitHub account.

- **Existing repo:** run `{{kit.cli}} setup init --config-url URL`. If the output has `"config_public": true`, warn the user, in these words or close to them: "Anyone on the internet can read this repository. It will hold your instructions and hook code, and often text about your work. agent-kit-sync accepts no responsibility for anything that leaks from a public config repo. Make it private before continuing, or confirm that you accept this." Continue only after the user confirms.
- **New repo:** run `{{kit.cli}} setup init --create`. The repository on GitHub is created in step 8, after the user's answers.

## 3. Collect this machine's values

Ask for each value, with the recommendation shown:

| Value | Recommendation |
|---|---|
| Machine name | The computer's host name, shortened |
| Tags | `work` or `personal`, plus any the config repo's modules require |
| Git identity for the config repo | The identity in the user's global Git settings; ask for another if the config repo belongs to a different account |
| Policy | `new_items = "ask-code"`, `code_changes = "ask"`, `other_changes = "apply"`, `outgoing = "ask-code"`, `tool_updates = "apply"`, `approval = "agent"` |

Explain the policy in one sentence per setting: with these values, text spreads by itself and code moves between machines only after the user approves it on the sending and the receiving machine. Code is anything that can run or change what agents may do, such as hooks, scripts, non-Markdown files in skills, header fields in a `SKILL.md` or subagent definition other than the few that grant nothing, such as `name` and `description`, and commands a `SKILL.md` runs as it loads; a change is judged by the files it touches, so an edit to the Markdown of a skill that also has a script spreads by itself. `new_items = "ask"` holds every new item instead, including new text. Explain that `approval = "terminal"` stops agents from approving held changes.

Then read the `[policy]` table of `kit.toml` in the config repo, if it has one. Its rows replace this machine's rows for `skills`, `new_items`, `code_changes`, `other_changes`, and `tool_updates`. For each row it sets, tell the user what it removes on this machine: for example, `new_items = "apply"` means new hooks and scripts install and run here without approval, `code_changes = "apply"` means changes to existing hooks and scripts do, `skills = "apply"` means skills and the scripts inside them do, `new_items = "ask-code"` and `skills = "ask-code"` let only text through without approval, only hooks are tested here first, and `tool_updates = "apply"` means every merge to agent-kit-sync's main branch runs here after its self-test. The table can never set `outgoing` or `approval`. Ask whether this machine should follow the table, and recommend following it unless the user wants this machine to keep asking. To keep this machine's own rows, add `repository_policy = "ignore"` to the policy.

## 4. Choose the projects and worktrees folders

The projects folder is where the user keeps code repositories. Run `{{kit.cli}} setup scan` and read `projects_candidates`.

- When `kit.toml` in the config repo sets `defaults.projects_folder_name` and a candidate has that name, recommend it.
- When there are other candidates, list them and recommend the one holding the most repositories.
- When there are none, ask whether the user keeps repositories somewhere else, such as a network or USB drive, and recommend creating a folder in their home folder.

Recommend the worktrees folder inside the projects folder, named by `defaults.worktrees_folder_name` for this operating system, or `_worktrees` on macOS and Linux and `.worktrees` on Windows when the config repo sets none.

Show the projects folder and its subdirectories separately. For example, a Windows projects folder `D:\Projects` with the default worktrees name resolves to `D:\Projects\.worktrees`. Build that path by joining the parent folder and child name, preserving the directory separator. Reuse the directory when it already exists.

After the folder choice is approved, create missing required subdirectories during step 8. Inspect the chosen modules for paths under the projects folder, including paths rendered from `{{kit.projects}}`. Create only the missing subdirectories those selected modules require. Every sync creates `_status` and `_status/state` under the projects folder (and a starter `commitments.md`) by itself, so setup does not need to; the folder is `_status` on every machine, never `status`. If a `status` folder already exists there, leave it and tell the user, because the sync raises an alert about it. Preserve each existing directory's name, location, and contents. Moving or renaming it requires the user's explicit request for that filesystem change. Initialize a referenced data file only through its documented format or initializer (the sync's starter `commitments.md` is one); otherwise leave its contents absent and report any actual feature limitation separately. Directory creation alone does not restore commitments or other data from another machine.

## 5. Suggest blocklist terms

The blocklist, `~/.agent-kit-sync/blocklist.txt`, holds terms that must never be pushed to the config repo, one per line. Suggest the user's employer name, taken from the domain of their work email address, and internal host names you saw in their instruction files. Ask the user to add or remove terms. Write the file.

## 6. Find duplicates

Keep repository-specific skills in their repositories so they travel with a clone. Read each discovered skill and follow any link to its source to check its scope. Exclude repository-specific skills from the comparisons and recommendations in steps 6 and 7 unless the user explicitly requests personal installation for that skill. Preserve any existing copies or links excluded from setup.

Run `{{kit.cli}} setup report` and read the report it writes. For each pair under "Possible duplicates", read both versions and decide whether they do the same job. Names and wording may differ; two items are duplicates when an agent following either one would act the same way. Also compare every local skill, subagent definition, hook, and instruction-file heading that the report did not pair against the config repo's modules, because the tool's signals miss duplicates with different names and little shared text.

For each duplicate, explain its purpose and the practical difference between the versions in the question. Show a short excerpt of each version that demonstrates the difference, and recommend one outcome:

- **The config repo's version replaces the local one**, when the local copy is an older version of the same item.
- **The local version replaces the config repo's**, when this machine has the newer or better version.
- **Merge the two and sync the result**, when each has rules the other lacks. Write the merged text and show it to the user before using it.

## 7. Recommend local items to add

For each local skill, subagent definition, hook, and instruction section that is not a duplicate, recommend one of:

- **Add to the config repo**, when it would help on every machine and has nothing specific to this machine or employer.
- **Add as a local module**, when it belongs to this machine only, such as instructions about an employer's systems.
- **Leave it alone**, when it comes from a plugin or another tool that manages it.

For each hook to add, follow the portable-scripts skill before adding it.

Explain when each hook runs, what it can block or change, which apps run it, and what happens if it fails. Explain that adding a skill makes its instructions available; any dependency installation, command execution, or external action the skill later proposes still follows that action's approval requirements.

## 8. Apply the answers

1. For a new config repo, create it now. With the GitHub CLI: `gh repo create NAME --private --source ~/.agent-kit-sync/config --push`.
2. Add each chosen item with `{{kit.cli}} add PATH --module MODULE` (add `--local` for a local module, `--heading "HEADING"` for an instruction section).
3. Create the approved folders from step 4, including required module subdirectories, and verify their resolved paths. Write the answers file, `~/.agent-kit-sync/state/setup-answers.toml`, with the machine values from steps 3 and 4 and these lists:
    - `approve`: each `module/item` the user approved to install.
    - `replace_existing`: each `app|module/item` where the config repo's version replaces a local file.
    - `remove_registrations`: one table per existing hook entry that was adopted into a module, with `file`, `event`, and `command` from the scan, so the hook does not run twice.
4. Run `{{kit.cli}} setup apply --answers ~/.agent-kit-sync/state/setup-answers.toml`.
5. Before installing any config repo hook the user has not seen on this machine, show them its code and ask.

## 9. Finish

1. Offer to add `~/.agent-kit-sync/bin` to the user's command path, and say which file you would change.
2. If Codex is installed, read `codex_approval` in the output of `setup apply`. agent-kit-sync approves its own Codex hook entries itself. If `error` is set, or the machine's `approval` policy is `terminal`, ask the user to open `/hooks` in Codex and approve the agent-kit-sync entries, and say why.
3. If the config repo declares `[[vault_files]]` and `{{kit.cli}} vault status` reports locked, handle unlocking yourself instead of asking the user to run terminal commands: use `{{kit.cli}} vault enroll` (`--init` here, `--seal` on an already-unlocked machine, `--complete` here) when another unlocked machine is reachable, or run `{{kit.cli}} vault unlock --gui` to show a native masked password dialog, then run `{{kit.cli}} sync`.
4. Run `{{kit.cli}} doctor` and report any problem it prints, with the fix.
