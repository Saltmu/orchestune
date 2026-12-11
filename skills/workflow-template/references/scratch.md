# Session Scratch Directory

Create one repository-local, Git-ignored session directory before writing any plan or CLI body file:

```bash
orchestune agent scratch create <artifact> <issue-or-task>
```

This creates `.orchestune/tmp/<artifact>-<issue-or-task>-<UTC timestamp>-<random>/` without inline Python. Reuse it for `implementation-plan.md`, `pr-body.md`, `review-reply.md`, and other scratch artifacts (never repo root or `/tmp`). Ensure `.gitignore` contains `.orchestune/tmp/`.
