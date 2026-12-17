## agent-kit-sync

agent-kit-sync syncs skills, subagent definitions, hooks, these instruction sections, and some settings to every agent app on every machine this user has. The command is `{{kit.cli}}`.

- Editing an installed copy changes it in every app and on every machine at the next sync.
- Deleting an installed copy deletes it everywhere. A block missing from one file does not by itself delete a section while another copy on this machine has it, may have it, or was edited in the same sync; a rule file removed on its own is written again. To remove something from this machine only, run `{{kit.cli}} disable MODULE/ITEM`.
- Keep repository-specific skills in the repository so they travel with a clone. Ask about, suggest, or set up personal installation for one of these skills only when the user explicitly requests it.
- Before creating other skills, hooks, or subagent definitions, ask the user whether to sync them. Follow the agent-kit-sync-add skill when the user chooses Agent Kit Sync.
- For a rule that should apply on every project and machine, run `{{kit.cli}} remember "RULE"` instead of saving it in project memory.
- Cross-platform portability is a hard requirement: every synced hook, script, skill, and instruction must work on macOS, Windows, and Linux (nothing that works on Windows may break on macOS, or vice versa) unless its module explicitly limits platforms with `requires.os`. Follow the `portable-scripts` skill and run `{{kit.cli}} test MODULE` before syncing any hook or script.
- When an agent-kit-sync alert appears, or the user asks about held changes, follow the agent-kit-sync-resolve skill. A change that waits for the user's decision raises no alert in a session, so do not look for held changes unless the user asks.
