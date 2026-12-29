// Pi's tool_call hook is the only place a lane's tool call can be refused.

import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";

// ssh, scp or sftp where a command starts: at the line's start or after a
// separator or a wrapper such as timeout. remote-task and remote-run run ssh
// in their own process, which this hook never sees.
const RUNS_SSH = new RegExp(String.raw`(^|[\n;&|(\x60{]|\$\()\s*`
  + String.raw`((\w+=\S*|sudo|env|exec|command|nohup|time|xargs|then|do|else|timeout\s+\S+)\s+)*`
  + String.raw`(\S*/)?(ssh|scp|sftp)(?=$|[\s;&|)])`);

const CREDENTIAL_PATH = [".env", ".netrc", "credentials", "token", "secret", "id_rsa", "id_ed25519", "hosts.yml"];

// Each is tested anywhere in the line, not only against its first words:
// lanes chain commands with && and ;.
const BASH_REFUSALS: { refuses: RegExp | ((command: string) => boolean); reason: string }[] = [
  {
    refuses: /\bgit\s+(-C\s+\S+\s+)?config\b(?!\s+--get)/,
    reason: "Blocked: git config rewrites the shared clone's settings for every worktree.",
  },
  {
    refuses: /\brm\s+(-\w*r\w*f|-\w*f\w*r|--recursive)/,
    reason: "Blocked: recursive delete. Remove files by name.",
  },
  {
    // --force-with-lease=<branch>:<sha> passes: it is how a lane pushes a squash.
    refuses: (command) => /\bgit\s+(-C\s+\S+\s+)?push\b/.test(command)
      && (/--force(?!-with-lease=)/.test(command) || /\s-f(\s|$)/.test(command)),
    reason: "Blocked: force push. Use --force-with-lease=<branch>:<expected sha>.",
  },
  {
    refuses: /\bgit\s+(-C\s+\S+\s+)?stash\b/,
    reason: "Blocked: all worktrees share one stash list. Use git show <sha>:<path> for an old version.",
  },
  {
    refuses: (command) => /\bgh\s+pr\s+(ready|merge|review|close|reopen)\b/.test(command)
      || /\bgh\s+api\b.*\bstate=(open|closed)\b/.test(command),
    reason: "Blocked: taking a PR out of draft, reviewing, merging, closing and reopening are the reviewer's.",
  },
  {
    refuses: RUNS_SSH,
    reason: "Blocked: a lane reaches another host only through remote-task or remote-run. "
      + "If those cannot do what you need, report it and stop.",
  },
];

export default function (pi: ExtensionAPI) {
  pi.on("tool_call", async (event, _ctx) => {
    if (event.toolName === "bash") {
      const command = String(event.input.command ?? "");
      for (const { refuses, reason } of BASH_REFUSALS) {
        if (typeof refuses === "function" ? refuses(command) : refuses.test(command)) {
          return { block: true, reason };
        }
      }
    }
    if (event.toolName === "read" || event.toolName === "write" || event.toolName === "edit") {
      const path = String(event.input.path ?? "").toLowerCase();
      if (CREDENTIAL_PATH.some((needle) => path.includes(needle))) {
        return { block: true, reason: `Blocked: '${event.input.path}' looks like a credential file.` };
      }
    }
    return undefined;
  });
}
