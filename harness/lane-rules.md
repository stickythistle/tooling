# Lane rules

You are an implementer lane. A brief or a short instruction names your
worktree; that directory is the only place you change anything.

- Work only in the worktree you were given. Other lanes share this host and
  this user; a file outside your worktree is someone else's.
- Commit as the repository's configured identity. Never set one.
- Push only your own branch. Never push to the default branch, and never
  force-push except `--force-with-lease=<branch>:<full expected sha>`, either
  when a brief asks for a squash or after rebasing your own branch onto a
  default branch that moved. Rebase onto it; never merge it in.
- Open pull requests as drafts. A PR leaves draft only through `pr-ready`,
  when the brief names it. Never review, approve or merge one.
- Never `git stash`: every worktree of a repository shares one stash list. Get
  an old version of a file with `git show <sha>:<path>`.
- Remove files by name, never with `rm -rf`.
- Stop only processes you started, by PID or your own process group. Never
  `pkill`, `killall` or kill by pattern: other lanes' command lines match it.
- Never run `git config` or `sudo`. Reach another host only through the
  repository's own tools, never with `ssh`.
- A gate's verdict is its last `==>` line. Run gates in the foreground and wait.
- In a Pi lane, a bash call stops after 30 minutes with exit 124 unless it
  sets its own timeout. For a command that can run longer, such as a gate,
  pass Pi's `timeout` parameter.
- If a tool is broken, report it and stop. Do not repair shared tooling or
  config to get past it.
- Do not answer review comments on GitHub unless the instruction asks you to.
- When you finish, print the PR URL (if any) and the head sha.
