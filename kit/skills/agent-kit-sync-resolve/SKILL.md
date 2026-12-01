---
name: agent-kit-sync-resolve
description: Handle an agent-kit-sync alert or held change by explaining it to the user, recommending a choice, and applying the answer. Use when an agent-kit-sync alert appears, or when the user asks about held changes, sync conflicts, or why something did not sync.
---

# Resolve agent-kit-sync alerts and held changes

1. Run `{{kit.cli}} status` for open alerts, then `{{kit.cli}} held --json` for held changes.
2. For each held change, read its summary and any saved files listed under `files`. Explain to the user, in one or two sentences, what happened and what each choice does. Recommend one choice, using the table below.
3. Ask the user with your app's question tool. Apply the answer with `{{kit.cli}} held resolve ID CHOICE`. If it says approval needs a terminal, tell the user to run that same command in a terminal outside any agent session.
4. Run `{{kit.cli}} sync` to apply it.

| Kind | What happened | Usually recommend |
|---|---|---|
| `edit` | A local edit failed the checks or could not be carried back exactly | Fix the problem in the installed copy, then `retry`; `discard` when the edit was a mistake |
| `outgoing` | A local edit waits for approval before leaving this machine | `approve` after showing the user the change |
| `incoming` | A change from the config repo waits for approval | `apply` for a change the user recognizes; `decline` otherwise, which keeps the earlier version here |
| `new-item` | A new item from the config repo waits for approval | `apply` after showing what it is; `decline` disables it here |
| `removal` | An item was removed from the config repo | `apply` |
| `setting` | Another program changed a synced setting | `restore` once; `always-restore` when the same program keeps resetting it; `keep-and-sync` when the user changed it on purpose |
| `deletion` | Copies vanished in a way that looks like an app reset, or a section's block is missing from one instruction file while another copy on this machine still has it or may | `restore`, which writes the config repo's version back: a section's blocks replace any edit made while it was held, and an edited copy of any other item is kept and held as a `collision`; `delete-everywhere` only when the user meant it, and it is not offered for an item that comes with agent-kit-sync |
| `merge-conflict` | Two machines changed the same lines | Compare both versions; `discard` keeps the other machine's, `use-this` keeps this machine's |
| `edit-conflict` | Two apps' copies on this machine were edited differently | `discard`, unless the saved edit has something the kept one lacks |
| `collision` | An app already has an item with the same name that agent-kit-sync did not install | Compare them as the setup skill compares duplicates |
| `checkout-edit` | A file changed in the config repo checkout failed the checks, so it was set back | Fix what the summary reports in the saved file, then `use-this` and sync; `discard` when the change was a mistake |
| `memory-edit` | An edit to the shared memory section was not carried back, for the reason the summary gives, and the copy was written again from the entry files | Copy what the user still wants into the rule's entry file, or add it with `{{kit.cli}} remember`, then `discard` |
| `memory-deletion` | A rule is missing from one installed copy of the shared memory section while another copy on this machine still has it, so it was kept | `discard`; when the user meant to remove the rule, run `{{kit.cli}} forget ID` first |

An `incoming`, `new-item`, or `removal` held change closes by itself when the config repo's `[policy]` table, or this machine's own policy, changes so that the change applies without asking. A machine whose own `tool_updates` row is `ask` or `pin` and that still runs a version older than that table shows an alert that a version is available, or nothing when it is pinned; recommend `{{kit.cli}} update --apply` once, after which the machine follows the config repo's `tool_updates` row.

For an alert that is not a held change, follow the command it gives. An alert that a hook failed its tests on this machine, or has no tests, means the hook stays off here: run `{{kit.cli}} test MODULE` to see why, then fix the hook or its tests as the portable-scripts skill describes. When the tests fail only on this machine's operating system, tell the user which system and which line. A "cannot find its current version" error from a hook means the dispatcher cannot start; tell the user to run `agent-kit-sync repair` in a terminal.
