# Lessons learned

## 2027-01-01: Auto-retry refused mirror pushes on primary advance and scope in-session alerts

1. **What happened:** A refused mirror push stayed blocked even after fixes merged to the primary branch until someone ran `agent-kit-sync repair`, and the open mirror alert appeared inside unrelated repositories and delegated review subagents.
2. **Root cause:** `mirrors._one()` returned early whenever the watched-folder fingerprint matched, without checking whether `origin/<primary>` had moved past the commit where the push failed. `dispatch._run()` delivered every unseen non-waiting alert on every alert-delivering event and session without checking whether the session was a subagent, a delegated child thread, or an unrelated repository.
3. **Prevention:** Record `blocked_base` and `refusal_retry` on refused mirror pushes so a branch advance retries automatically with bounded exponential backoff (immediate on the first advance, then `FIRST_DELAY` up to `MAX_DELAY` on repeated refusals for the same watched folders), keep zero retries while the branch has not moved (except one automatic retry after upgrade for legacy push refusals that lack `blocked_base`), and leave `unhooked` local hook mapping refusals without `blocked_base`. Filter in-session alerts in `agent_kit_sync/alert_scope.py` using file-only Git identification and read-only T3 Code database lookup parity for Codex, Cursor, and cross-machine `mcp:launch:` threads: suppress all in-session alerts for delegated child threads and native subagent calls that Claude Code or Codex marks as subagents (Cursor documents subagent fields only on its subagent start and stop events, so a Cursor subagent's tool calls can still receive them, and suppression is not verified for Antigravity or Kiro native subagents), scope repository-specific alerts to matching repositories plus `agent-kit-sync` itself and non-repository main sessions, leave suppressed alerts out of `seen`, and keep desktop notifications and `agent-kit-sync status` global.
4. **How to verify:** Run `python -m agent_kit_sync.selftest` and `python -m unittest discover -s tests` from the repository root, checking `RefusalAutoRetryTests` in `tests/test_mirror_hardening.py`, `test_a_refusing_pre_push_hook_is_obeyed_until_repair` in `tests/test_project_mirrors.py`, and `AlertScopeDispatchTests` in `tests/test_hooks.py`.

## Find and run Bash the same way

1. **What happened:** A Windows sync skipped modules requiring Bash when Git Bash was installed outside PATH, potentially removing their installed skills.
2. **Root cause:** Registration detected Git Bash independently while planning and execution looked only on PATH.
3. **Prevention:** Use one Bash resolver for runtime requirements, hook execution, and shell tests, preserving Windows Git Bash selection and PATH fallback.
4. **How to verify:** Run `test_bash_runtime` and `LifecycleTests.test_git_bash_off_path_keeps_skill_installed_across_syncs` from the tests folder.

## Unrelated writes started background sync

1. **What happened:** Ordinary project edits started a background sync and could request another run while a worker was already busy.
2. **Root cause:** The post-write dispatcher treated every recognized write as relevant before the worker recorded pending work.
3. **Prevention:** Classify every reported destination against managed paths before starting a worker. Include Codex patch text in `tool_input.command`, both sides of moves, new files under installed global skill roots, and ambiguous writes whose destinations cannot be established.
4. **How to verify:** Run `RelevantWriteDispatchTests` in `tests/test_hooks.py` and check both idle and busy worker cases.

## 2027-01-01: Emit only non-colliding native Antigravity tool names in project mirrors

1. **What happened:** Antigravity failed to construct executors for project-mirrored subagents with `tool name conflict: multiple tools resolved with name "read_file"`.
2. **Root cause:** `mirrors.ANTIGRAVITY_TOOLS` emitted older IDE tool names alongside or instead of Antigravity's native tool names, including both `view_file` and `read_file` for `Read` (which caused Antigravity to report `multiple tools resolved with name "read_file"`) as well as older IDE tool names for `Edit`, `Write`, `Grep`, `Glob`, and `WebFetch`.
3. **Prevention:** Map each Claude Code tool in `mirrors.ANTIGRAVITY_TOOLS` to a single non-colliding native Antigravity tool name (`read_file`, `run_command`, `edit_file`, `write_file`, or `search_web`), raise `mirrors.VERSION` whenever rendered mirror output changes, and exclude every native tool name mapped from any disallowed tool so shared mappings cannot leak through `disallowedTools`. Keep older IDE tool names in `antigravity.TOOL_NAMES` and `dispatch.APP_TOOLS` for inbound hook translation and parsing older agent definitions.
4. **How to verify:** Run `python -m unittest test_mirror_hardening test_project_mirrors` from the `tests` folder, confirming zero legacy aliases or duplicate tool names are emitted, every emitted tool exists in `dispatch.APP_TOOLS["antigravity"]`, every emitted agent round-trips through `mirrors.parse_agent`, disallowed tools remove shared native names, and `version: 1` manifests upgrade cleanly to `version: 2`.

## 2026-12-25: Set a time limit to catch only a stalled run, and say what timed out

1. **What happened:** On a busy computer, local Git calls ran past 30 seconds and fetches past 60 many times. A project skill alert then said to fix a destination that had nothing wrong with it, and a timeout in the `core.sshCommand` lookup stopped a sync with a raw Python error.
2. **Root cause:** Limits were set near how long a call takes on an idle computer. A Git call that did not answer was reported the same way as an answer against the file, and one launch sat outside the error handling.
3. **Prevention:** Set a limit several times the longest plausible duration on a busy computer: a synced hook that declares none gets 300 seconds, each app entry allows its hooks' limits plus 60 seconds and at least 120, and a typed command waits an hour for another run. Run Git through `gitops.run`, so a timeout is a `GitError` that names the seconds and the folder. When Git cannot answer, say that and that the next sync tries again, never to repair something.
4. **How to verify:** From the `tests` folder, run `python -m unittest test_time_limits test_project_skill_sync`.

## 2026-12-16: Verify the installed bytes and the visible startup instructions

1. A Windows test expected LF after sync restored a file that originally used CRLF. A long hook response could also hide the project's list of instruction files.
2. The test assumed the original line endings. The dispatcher appended the list even when earlier output filled the app's context limit.
3. Switch the fixture to the opposite line ending and compare the restored file with its original bytes. Put the list first when it would otherwise be cut off.
4. From the tests directory, run `python -m unittest test_project_startup.ChangedCopyTests test_startup_context`.

## 2026-12-07: Give every item of a module its own name

1. **What happened:** On one machine, `agent-kit-sync held resolve ID apply` printed "Approved" for the incoming hook `model-tiers/orchestrator-mode`, and the next sync held it again under a new identifier, at every sync. Its tests passed, and 12 other hooks approved the same way installed. The module also had a section named `orchestrator-mode`.
2. **Root cause:** The key `module/name` identifies an item in the installed-version record, the approval record, held changes, and alerts, and nothing made it unique across kinds. Only two items of one kind could not share a name. `held resolve apply` took the first item with that key, the section, and approved the section's fingerprint, so the hook never matched an approval. The section and the hook also overwrote each other's installed fingerprint at every sync, so each read the other's record as a change. In the live state, `approvals["model-tiers/orchestrator-mode"]` held the section's fingerprint and the installed record held neither item's current one.
3. **Prevention:** Reject a module in which two items of any kind have the same name, case ignored, and say which kinds collide; the sync stops with a `config` alert until one is renamed. Keep a record of an item under a key that one item owns. A check that two things match must compare the same two things: an approval is useful only if the item it was recorded for is the item that is later checked.
4. **How to verify:** Run `python -m unittest -v test_item_names` from `tests`. It loads a module with a section and a hook of one name and expects an error, syncs a machine that asks before installing and expects an error with no held change in three syncs in a row, and loads the same module with the hook renamed. To see the old behavior, remove the check in `model.load_module`: a machine that approves every held change gets a new held change at every sync.

## 2026-12-07: Keep a change that waits for the user quiet

1. **What happened:** Every change held for approval raised an alert that became a desktop notification, a line in every open session, and an agent instruction to ask the user about it. Every running agent on every machine stopped its work to ask, for changes the user had not asked about and could decide later.
2. **Root cause:** One alert path served two different things: something broken, which the user must hear about at once, and something waiting for a decision, which can wait. The path had no way to tell them apart, and a delay for held changes only postponed the interruption.
3. **Prevention:** The code that raises an alert says whether it only waits for the user (`waiting=True`), and delivery checks that one flag in one place (`dispatch.waits_for_user`). A new kind of held change raises its alert with the flag. Such an alert still shows in `status` and `held`.
4. **How to verify:** Run `python -m unittest -v test_quiet_held_alerts test_hooks.DispatchUnitTests` from `tests`. They hold a change of each kind and check the flag, check that the dispatcher delivers none of them while delivering a failure, and check that a sync notifies for a failed hook registration and not for a held change or an available update.

## 2026-12-06: Key a record by the file it describes

1. **What happened:** A machine that saw two folders for one app, such as a second `CODEX_HOME`, committed "Sync edits from <machine>" more than 300 times, alternating between two contents of one section. No change was held and no error was raised, and old text could overwrite newer text in the config repo.
2. **Root cause:** The record of what the tool wrote into a section block was keyed by app and section, not by file. A run that saw the other folder compared that file's block with the record of the first folder's file, read the difference as a hand edit, carried the older text back, and recorded it. The next run in the first folder did the same in reverse.
3. **Prevention:** Key every record of text the tool wrote by the file it was written into, and compare a file only with its own record. A record that names no file, such as one an earlier version wrote, proves nothing about a file whose text differs from it: adopt it only for a file that holds exactly its text, write the current text over (or remove) any other, and keep text that could be an edit in a held change instead of committing it or losing it. Keep the old record as a marker after the first file uses it, so the result does not depend on which folder a run sees first, and save text before writing over it. Remember on the marker the text a person discarded, because a flag on the item is cleared by the first run in any folder.
4. **How to verify:** Run `python -m unittest -v test_block_records` from `tests`. It syncs one machine in two folders for one app, alternately, and checks that nothing is committed, that both files end with the current text, that an edit in either folder is carried back, and that an index with one record per app is migrated without carrying old text back.

## 2026-12-05: Match the host app's hook timeout limits

1. **What happened:** Codex showed a hook warning in user settings and in each project that loaded the same user hook.
2. **Root cause:** The shared registration code gave the Codex `SessionEnd` dispatcher at least 60 seconds. Codex reduced it to three seconds and reported the mismatch.
3. **Prevention:** Apply the host app's event-specific limit when generating its registration. Use the same generated definition to verify hook trust.
4. **How to verify:** Run `python -m unittest -v test_hooks.DispatcherTimeoutTests` from `tests`. After syncing, list hooks for user settings and projects through the Codex app server. Check for a three-second user `SessionEnd` entry, preserved trust, and no timeout warning.

## Preserve existing project directories

Sync installs managed configuration. Existing project directory names are user choices. Sync must preserve their paths and data, including when an older config requests a directory migration. Keep path references as written in the source templates. A change to naming guidance never authorizes moving existing data.

## 2026-11-08: Test hooks with the files the machine installs

1. **What happened:** A config commit changed a synced hook to import a new support file and added that file as a new item. On a machine whose policy asks before new items, the support file was held for approval while the changed hook installed. Every hook call in Claude Code, Codex, and Cursor then failed with `ModuleNotFoundError` until the support file was approved.
2. **Root cause:** Hook tests ran in the whole config checkout, where every file of the module existed, so they could not see that this machine would install the hook without one of its files. The check decided each item on its own and never compared a hook with the rest of its module as installed.
3. **Prevention:** Test every hook in a folder built from the planner's copies for its module, after every item of the sync is decided, in the incoming install, in `agent-kit-sync test`, and before a local edit is pushed. Retest every hook that will run in a module whose installed files change. When a new version of a module breaks a hook that works with the installed files, keep the whole module as installed and raise an alert.
4. **How to verify:** Run `tests/test_sync.py` class `HookStagingTests`. Each case reproduces one way a hook could install without a file it needs: a held, disabled, undeclared, removed, or changed support file, a templated file, a hook set back to its earlier version, and a push of an edit that needs a file held on the pushing machine.

## 2026-11-08: Hide native child launches and reserve workers before spawning

1. **What happened:** During Windows setup and verification, the owner reported extensive terminal-window creation and exhausted memory. The windows were closed before a complete process-parent record could be preserved, so every window's origin was not established.
2. **Root cause evidence:** Automated child launch sites lacked consistent Windows hiding flags. The detached launcher combined flags for which Windows ignores `CREATE_NO_WINDOW`. Sync triggers started workers before acquiring the sync lock, and workers could wait for quiet edits before that lock. Test isolation also removed inherited background suppression.
3. **Prevention:** Route automated library and test launches through the hidden-process helper. Reject incompatible console flags, reserve an inherited operating-system worker lease before spawning, run hooks sequentially, and explicitly disable automatic sync in tests. Preserve pending work for the bounded worker loop or next trigger. Apply the same hidden-launch contract to hook grandchildren. Use mocked checks and the smallest bounded native check; avoid visible reproductions and process stress loops.
4. **How to verify:** Check launch options without starting a process. Run a small native child and verify it has no console. Start one leased child, confirm a duplicate request starts no second child, and verify ownership releases after exit. Check source launch sites, nested hooks, test isolation, and serial execution. Record evidence and platform limits without claiming an unlimited guarantee over arbitrary programs an agent might execute.

## 2026-11-08: Apply local disable decisions before incoming approval policy

1. **What happened:** Declining a new item disabled installation, but the next sync raised the same incoming approval request again.
2. **Root cause:** Incoming policy evaluated every manifest item before the planner applied machine-local disable overrides.
3. **Prevention:** Check both module and item disable overrides before creating incoming requests, running incoming tests, or recording a source version as installed. Close only the obsolete incoming request and preserve saved local edits. Keep hook names available for rendering other enabled items, and clear disabled incoming requests even when their sources have left the inventory.
4. **How to verify:** Decline an item, sync repeatedly, and check that it stays absent without another incoming alert. Disable a whole module with existing requests and confirm its incoming requests close while an outgoing saved edit survives. Enable a previously declined item under review-all policy and confirm first installation still needs approval. Disable a referenced hook and confirm other items still render while that hook is removed; disable an item with an old request after its manifest entry disappears and confirm the request closes.

## 2026-11-08: Explain setup decisions and create required subdirectories

1. **What happened:** Setup asked for approval using skill names and linked comparisons without enough explanation in the questions. It also treated missing module directories as a reason to disable the module.
2. **Root cause:** The setup instructions did not require a self-contained explanation of each proposed change or distinguish a missing directory from missing user data.
3. **Prevention:** Explain each item's purpose, affected apps, current behavior, proposed differences, and merge strategy in the approval question. Join child directory names to the approved parent, reuse existing directories, and create required missing subdirectories. Preserve existing contents and distinguish directory creation from restoring data.
4. **How to verify:** Review a setup question without opening its links and confirm that the reader can understand the decision. Walk through setup with an existing worktrees folder and an absent `_status/state` directory: reuse the former, create the latter under the approved projects folder, and preserve any existing files. A missing data file must receive its own functional assessment.

## 2026-11-08: Keep hosted tests optional and available on demand

1. **What happened:** Hosted tests were configured to run automatically for pushes to main and pull requests, and repository documentation treated their results as a merge requirement. The owner requested on-demand checks without that forced requirement.
2. **Root cause:** The workflow triggers and documented merge policy tied routine repository changes to hosted test execution.
3. **Prevention:** Keep the test jobs available through `workflow_dispatch` only and run them only when explicitly requested. Default to relevant local checks and independent review with fresh context, recording results, platform limits, and any deliberate exception. Preserve the pull request process and other branch protections.
4. **How to verify:** Compare the full workflow `jobs` block with the prior version to confirm the nine-job matrix, permissions, commands, and timeouts are preserved. Confirm `workflow_dispatch` is the only trigger, required hosted status checks are removed from branch protection, other protection settings are preserved, and the contribution and security documentation agree. Do not dispatch hosted tests to verify this policy change.

## 2026-12-04: Never read a failed Git command as a missing file or commit

1. **What happened:** A read of a file, folder listing, or commit name from the config repo's history that failed was treated the same as one that found nothing. A failure could then count as a deletion, a text-only change, a repo with no commit yet, or this machine's own work, so the tool could remove installed content, install code without asking, or commit a partly resolved merge.
2. **Root cause:** The Git helpers returned the empty answer for every nonzero exit, and conflict resolution used the output of a failed command as file content. They also read stderr together with stdout, so a warning or a `GIT_TRACE` line could become part of a commit name, a listing, or a file's contents. Exit codes differ by command: `git rev-parse --verify -q` exits 1 for a revision the repository lacks, including `HEAD` before the first commit, and 128 for a folder or config file it cannot use. `git show COMMIT:PATH` exits 128 both for a path the commit lacks and for a failure. `git ls-tree` with the exact path exits 0 and prints nothing for a path the commit lacks. `git rev-parse --verify -q HEAD` also exits 1 for a branch file left empty or garbled. `git rev-parse @{upstream}` exits 128 both without an upstream and for a failure.
3. **Prevention:** Return the empty answer only when Git says there is nothing, and raise `gitops.GitReadError` for everything else, including Git that cannot start or times out. Never use `check=False` output without testing the exit code. On a failed read approve nothing, leave undone what depends on it, read what a step needs before it writes, and abort a merge the run started and cannot finish. Leave a merge found at the start of a run to whoever is resolving it. Keep Git's messages on stderr out of every answer that is parsed or written to a file, and keep them in error messages. A run can stop after any write, so the next run must either carry on or tell the person what to do: treat an edit its source already holds as carried, forget a deleted item as soon as its source is deleted, and record this machine's side of a conflicted file before writing over that file.
4. **How to verify:** Run `tests/test_git_read_failures.py`. It replaces the Git process with one that fails, once or every time, in cases that cover committing, merging, judging incoming changes, staging hook tests, carrying edits back, pushing, resolving held changes, and installing the tool. It also covers a damaged branch, an unfinished merge, changes staged by hand, runs stopped after a write, and Git writing trace lines to stderr. For a new Git call that reads, add a case that fails it once and one successful sync after.

## 2026-12-05: Commit nothing from a checkout Git is in the middle of

1. **What happened:** A `git cherry-pick` in the config repo checkout that stopped on a conflict was committed by the next sync, conflict markers included, and pushed to every machine.
2. **Root cause:** The only check for work in progress was for a merge, through `MERGE_HEAD`. A cherry-pick, revert, rebase, or `git am` leaves other markers, some of them with no conflicted file, and `git stash pop`, `git cherry-pick --no-commit`, and `git merge --squash` leave conflicted files with no marker at all.
3. **Prevention:** Ask `gitops.unfinished` before anything writes, commits, installs, or pushes from the checkout. It looks for each operation's marker, then for unmerged files, and raises when it cannot look. Check the rebase folders before `MERGE_HEAD` and `CHERRY_PICK_HEAD`, which a rebase stopped on a merge or on an empty commit also has. A series of picks or reverts committed by hand part way leaves only `.git/sequencer`. Run every command an alert tells a person to run against the state it is given for.
4. **How to verify:** Run `tests/test_unfinished_git.py`. Each case runs the real Git operation, checks that two syncs change nothing in the checkout, installed copies, or the remote, and then runs the command the alert gives. For a new kind of state, add a case that way.

## 2026-12-05: Save every edit before offering a choice that writes over it

1. **What happened:** Two apps' copies of one file edited differently before a sync produced a held `edit` change that saved neither version, and `discard` wrote over both. A deletion in one app against an edit in another produced an `edit-conflict` change whose saved file was empty. The `use-this` choice told the person to copy a saved file that resolving the change then deleted.
2. **Root cause:** The carried-back source was checked against every edited copy, so the copy that lost always failed the check before the code that saved it ran, and no test reached that code.
3. **Prevention:** Check only the winning change against the source it gives. Save each change that source does not reproduce, local text and replacement files included, before anything writes over its copy. A held edit saves every edited copy, a choice that writes over copies first saves any edit made since the hold, and what a resolved change saved stays on disk. A choice's message states only what the choice does.
4. **How to verify:** Run `tests/test_edit_conflicts.py`. For a new kind of held change or choice, assert what is saved before the choice, what each copy holds after the next sync, and that the other text is still on disk.

## 2026-12-05: Remove nothing until the last sync has delivered the edits

1. **What happened:** `uninstall --yes` ignored whether its last sync worked, so it could report success while an edit had never reached the config repo.
2. **Root cause:** The caller discarded the sync's exit code, and the sync reports some failures only as alerts: a refused or failed push, and another run holding the lock, both ended in success.
3. **Prevention:** A step that deletes after another step must check the result it depends on, not only the exit code: here that the sync ran, succeeded, left nothing held, and the commits are on the remote. Give a person who cannot satisfy that a separate, named option, and have its output say what was not carried.
4. **How to verify:** Run `tests/test_uninstall.py`, which fails the sync by taking the remote away, by failing the push, by crashing, and by holding the lock.

## 2026-12-05: Record what stays true however a person finishes the sync's merge

1. **What happened:** A sync killed while it resolved conflicts leaves a merge a person can finish by hand. A file kept over another machine's deletion could then lack its `module.toml` entry, although the alert said the item stayed, and the held change for the file being resolved said which version was kept before either was. Separately, a failed read of the tool's origin during setup counted as having none.
2. **Root cause:** Entries were restored in a second pass after every conflict was resolved. Records written ahead of a file stated the outcome as done. The origin read ran with `check=False` after the clone.
3. **Prevention:** Stage each file together with everything that belongs to its resolution, resolving manifests before anything adds entries to them. A record written before an action states what is saved and what a finished run will do. A file the run writes into a merge and cannot stage is given its earlier content back and the index is refreshed, because `git merge --abort` refuses a changed file, and also an unchanged one with a new timestamp. A test of such a write-back has to let a second pass first, or it passes by timing. Read what a step needs before creating anything that depends on it, and let a failed read raise.
4. **How to verify:** Run `ResolvedAsItGoesTests` and `ToolOriginReadTests` in `tests/test_git_read_failures.py`. For a new write during conflict resolution, kill the run on each side of it and finish the merge by hand.

## 2026-12-05: Note an operation before starting it when a person may have to finish it

1. **What happened:** A sync killed during its merge, before it reached a file it keeps over a deletion, left a merge a person could finish by keeping that file. The committed manifest lacked its entry, and the next sync removed the installed copies without a held change.
2. **Root cause:** Entries were added back only while the run resolved conflicts, and nothing told a later run that the merge had been the sync's own.
3. **Prevention:** Note what is needed to finish the work (here the two commits) before starting the operation, clear the note only when the run commits or cancels it, and check the note before anything loads or installs. Writing the repair earlier in the run only narrows the window.
4. **How to verify:** Run `HandFinishedMergeTests` in `tests/test_git_read_failures.py`, which kills the run at different points, finishes or cancels the merge by hand, and syncs.

## 2026-12-05: Push only from a checked-out branch

1. **What happened:** With a detached HEAD in the config repo checkout, a sync committed onto no branch and pushed HEAD to the remote's `main`, with no alert.
2. **Root cause:** The branch name fell back to `main` when HEAD was detached, and the state check looked only for unfinished operations and conflicts.
3. **Prevention:** Treat a detached HEAD as a state a sync changes nothing in, and ask Git for it, because the HEAD file of a repository that keeps references in tables does not say. Check it after the operations that detach HEAD themselves. Advice that leaves a detached HEAD keeps a commit that is on no branch before it switches. Push the branch by name, never HEAD, so a HEAD that moved after the check cannot be pushed.
4. **How to verify:** Run `DetachedHeadTests` and `ReftableTests` in `tests/test_unfinished_git.py`, which run the advised commands against the real states.

## 2026-12-21: Leave a checkout file alone while it is still being written, and close holds that no longer apply

1. **What happened:** A sync ran while an agent session was still writing a hook file in the config repo checkout. The partial file failed the checks, so the sync held it and set it back, which reverted the work in progress. Later syncs committed the finished file, but its held change and alert stayed open.
2. **Root cause:** Any changed checkout file was checked at once, with no sign that its writer had finished. Only a person's choice removed a `checkout-edit` hold, so a later commit of the same path, or another machine's commit replacing it, left the hold behind.
3. **Prevention:** A changed checkout file written within `CHECKOUT_SETTLE_SECONDS` is neither checked, committed, set back, nor set aside before a merge, and both sides of a rename wait together. The merge and push wait with it, so nothing reverts the file. A commit removes the hold and alert of each path it commits, and after the merge a hold made in an earlier run is removed only when its file is clean and holds exactly the version the hold saved, so a person's saved edit is never discarded.
4. **How to verify:** Run `HookTestRequirementTests` in `tests/test_sync.py`: `test_recently_written_failing_file_waits_for_the_next_sync`, `test_future_modification_time_counts_as_settled_beyond_clock_skew`, `test_a_file_waiting_longer_than_the_limit_is_checked`, `test_a_file_that_was_not_checked_is_not_installed`, `test_merge_goes_ahead_when_the_waiting_file_is_not_one_it_changes`, `test_merge_and_push_wait_when_the_waiting_file_is_one_it_changes`, `test_staged_recent_file_makes_every_changed_file_wait`, `test_hold_closes_once_the_finished_file_is_committed`, `test_hold_closes_when_another_machine_commits_exactly_the_saved_edit`, `test_hold_stays_when_another_machine_commits_a_different_version`, `test_hold_stays_when_its_file_is_dirty`, `test_hold_stays_when_git_cannot_be_read`, and `test_deleting_a_held_file_keeps_its_hold`. The settle window is 0 in the shared test setup in `tests/support.py`; a test of the window sets it back.
