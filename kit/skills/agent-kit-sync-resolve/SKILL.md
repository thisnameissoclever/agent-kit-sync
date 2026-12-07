---
name: agent-kit-sync-resolve
description: Handle an agent-kit-sync alert or held change by explaining it to the user, recommending a choice, and applying the answer. Use when an agent-kit-sync alert appears, or when the user asks about held changes or what is waiting for their decision, sync conflicts, or why something did not sync.
---

# Resolve agent-kit-sync alerts and held changes

A change that waits for the user's decision, whether a held change or an available update, raises no alert in a session. Do not run these steps for one unless the user asks about it.

1. Run `{{kit.cli}} status` for open alerts, then `{{kit.cli}} held --json` for held changes.
2. For each held change, read its summary, and run `{{kit.cli}} held show ID` to read any files it saved. Explain to the user, in one or two sentences, what happened and what each choice does. Recommend one choice, using the table below.
3. Ask the user with your app's question tool. Apply the answer with `{{kit.cli}} held resolve ID CHOICE`. If it says approval needs a terminal, tell the user to run that same command in a terminal outside any agent session.
4. Run `{{kit.cli}} sync` to apply it.

When `discard` or `approve` on an `edit` or `outgoing` change is refused because a copy changed after the hold, the held change now saves that edit too. Show it to the user, ask again, and run the command again only after they answer.

| Kind | What happened | Usually recommend |
|---|---|---|
| `edit` | A local edit failed the checks or could not be carried back exactly; every edited copy is saved with it | Fix the problem in the installed copy, then `retry`; `discard` when the edit was a mistake, which writes the config repo's version over the copies |
| `outgoing` | A local edit or deletion waits for approval before leaving this machine | `approve` after showing the user the change; approving a deletion deletes the item from the config repo, and `discard` writes the installed copy back. `approve` is refused when the config repo changed the files since the edit was held or an earlier version held it: have the user save the edit somewhere else, then `discard`, sync, and make the edit again |
| `incoming` | A change from the config repo waits for approval | `apply` for a change the user recognizes; `decline` otherwise, which keeps the earlier version here |
| `incoming` named after a module, with no item | The config repo changed the module's `apps` or `requires`, so it would install or remove things on this machine; the whole module stays as installed, and its other changes wait too | `apply` when the user wants the module where the summary says; `decline` keeps it where it was installed while its other changes resume, and `agent-kit-sync override MODULE remove` asks again |
| `new-item` | A new item from the config repo waits for approval | `apply` after showing what it is; `decline` disables it here |
| `removal` | An item was removed from the config repo; a removal of code waits when `code_changes` or `other_changes` is `ask`, and a removal of text when `other_changes` is `ask` | `apply` |
| `setting` | Another program changed a synced setting | `restore` once; `always-restore` when the same program keeps resetting it; `keep-and-sync` when the user changed it on purpose |
| `deletion` | Copies vanished in a way that looks like an app reset, or a section's block is missing from one instruction file while another copy on this machine still has it or may | `restore`, which writes the config repo's version back: a section's blocks replace any edit made while it was held, and an edited copy of any other item is kept and held as a `collision`; `delete-everywhere` only when the user meant it, and it is not offered for an item that comes with agent-kit-sync |
| `merge-conflict` | Two machines changed the same lines | Compare the saved version with the config repo's file; `discard` leaves that file as it is, which is the other machine's version unless someone finished the merge by hand, and `use-this` writes this machine's saved version |
| `edit-conflict` | Two apps' copies on this machine were edited differently, or one was deleted and another edited | `discard`, which keeps the carried edit, unless the saved edit has something it lacks; `use-this` replaces the carried edit with the saved one. A deletion offers only `discard` |
| `collision` | An app already has an item with the same name that agent-kit-sync did not install | Compare them as the setup skill compares duplicates |
| `checkout-edit` | A file changed in the config repo checkout failed the checks, so it was set back | Fix what the summary reports in the saved file, then `use-this` and sync; `discard` when the change was a mistake |

An `incoming`, `new-item`, or `removal` held change closes by itself when the config repo's `[policy]` table, or this machine's own policy, changes so that the change applies without asking. A machine whose own `tool_updates` row is `ask` or `pin` and that still runs a version older than that table shows an alert that a version is available, or nothing when it is pinned; recommend `{{kit.cli}} update --apply` once, after which the machine follows the config repo's `tool_updates` row.

For an alert that is not a held change, follow the command it gives. For the alert that the config repo checkout has an unfinished merge, cherry-pick, revert, rebase, or `git am`, has conflicted files, or has a detached HEAD, first ask the user with your app's question tool whether they started it and whether to finish or cancel it, and run the finishing or canceling commands the alert gives only after they answer: canceling discards conflict resolutions and can remove commits. For a detached HEAD, which the same alert reports, ask before leaving it, then run the commands the alert gives in the order given: when the commit checked out is on no branch, the first one keeps it. Conflicted files with no operation in progress, as after a `git stash pop`, have no command that cancels them; `git reset --merge` discards them and every staged change, so propose it only when the user says nobody needs those changes or they are saved elsewhere. An alert that a hook failed its tests on this machine, or has no tests, means the hook stays off here: run `{{kit.cli}} test MODULE` to see why, then fix the hook or its tests as the portable-scripts skill describes. When the tests fail only on this machine's operating system, tell the user which system and which line. A "cannot find its current version" error from a hook means the dispatcher cannot start; tell the user to run `agent-kit-sync repair` in a terminal.
