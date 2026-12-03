# Review without changing the commit policy

Use the original model-invoked code-review skill unchanged when the task has authorized commits and the intended fixed-point-to-HEAD diff is nonempty. Its parallel Standards/Spec discipline and upstream commit semantics remain intact.

For a no-commit task, review actual working-tree changes using this internal procedure:

1. Preserve the task-start base commit (if any), initial status/diff, and owned paths. Obtain `git diff BASE --` for tracked staged/unstaged changes and list untracked files with `git ls-files --others --exclude-standard`. Read task-owned new files explicitly; an empty HEAD diff is not a substitute. If no base commit exists, inventory the intended changed/new files and their bytes directly.
2. Freeze the intended diff/file list with hashes. Keep pre-existing user changes identifiable; do not attribute them to this task or require unrelated cleanup. If files change during review, rerun the affected review against the new snapshot.
3. Give one fresh reviewer the exact changed-file/working-diff pointers and the originating spec/ACs to judge Spec compliance. Give a separate fresh reviewer the same change pointers plus applicable project standards to judge Standards. Do not share either conclusion before both finish. Model/tool constraints that prevent independent contexts are a capability limitation, not a passing review.
   If the host offers conversation inheritance, disable it for these reviewers (for example, `fork_turns: "none"`) and pass only the required task pointers. A new agent inheriting the first review's conclusion is not an independent second context.
4. Preserve both reports independently. Route actionable findings by owner slice, retain missing-tool/external conditions honestly, and rerun changed verification/review after repair. Do not create commits to make a review tool work when the policy forbids commits.
5. Attach the terminal machine system-verification check plus a standards-review check backed by the real reports and reviewedAreas to QualityGate. Schema validation alone does not prove that the review happened.
