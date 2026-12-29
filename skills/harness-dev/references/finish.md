# Phase 4: VERIFY & Safe Worktree Finish

Goal: Enforce fresh verification evidence bound to `head_sha` and working-tree
fingerprint, then cleanly wrap up and remove temporary worktrees.

## Procedure

1. Commit verified changes inside the active worktree (never in main repo).
2. Run full verification inside the worktree:
   `python3 ../../scripts/workflow_cli.py wt-verify --conv-id <id> --artifact-dir <dir> --cmd "<full_verify_cmd>"`
   - Any subsequent file edit or new commit invalidates the fingerprint and
     requires re-running `wt-verify`.
   - If `main_repo_dirty_warning` appears, inspect and resolve unexpected main
     repo edits before finishing.
3. Choose wrap-up mode with the user:
   - `merge`: Run preview first (`wt-finish --mode merge`), show diff stat and
     commands, then run with `--confirm` after approval to merge and clean up.
   - `pr`: Run `wt-finish --mode pr` to draft push and PR commands for user
     approval; never push or open a PR unconfirmed.
   - `keep`: Run `wt-finish --mode keep` to preserve the branch and worktree.
   - `discard`: Run `wt-finish --mode discard --confirm` (auto-saves a recovery
     patch before deleting the worktree and branch).
4. Leak cleanup check when needed:
   `python3 ../../scripts/workflow_cli.py wt-list` and `wt-prune` (safe mode
   only removes dead metadata and expired clean merged worktrees).
