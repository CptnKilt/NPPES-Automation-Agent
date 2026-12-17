# Git workflow

- Codex may push to `origin/development` only with David's explicit approval for that specific push.
- Codex must never push to `main` or merge a pull request targeting `main`.
- David alone publishes changes to `main`.

# Reasoning-level guidance

- Advise David when a meaningful change in task complexity warrants changing the Codex reasoning level. Give a brief recommendation and reason before that work; avoid repeating it for every small step.
- Recommend **Medium** for straightforward README edits, status checks, and routine Git comparisons.
- Recommend **High** for normal project implementation, changes across multiple files, and testing.
- Recommend **Extra High** for complex recovery design, ambiguous failures, and safety reviews of database transactions, rollback, automatic deletion, or other destructive changes. Return to High when that review is complete and work is routine again.
- David controls the model/reasoning selector. Do not claim to know or change the active setting unless it has actually been observed or changed through a supported tool.
- Higher reasoning does not speed up running Python scripts, SQL queries, exports, file transfers, or waits. Do not recommend a higher level solely because those operations run for a long time.
- These recommendations do not replace validation, tests, explicit authorization for destructive work, or the Git restrictions above.
