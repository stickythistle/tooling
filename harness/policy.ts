// Pi's tool_call hook is the only place a lane's tool call can be refused.

import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";

// A program where a command starts: at the line's start or after a separator
// or a wrapper such as timeout, so a mention in a string or path passes.
const runs = (programs: string) => new RegExp(String.raw`(^|[\n;&|(\x60{]|\$\()\s*`
  + String.raw`((\w+=\S*|sudo|env|exec|command|nohup|time|xargs|then|do|else|timeout\s+\S+)\s+)*`
  + String.raw`(\S*/)?(${programs})(?=$|[\s;&|)])`);

// remote-task and remote-run run ssh in their own process, which this hook never sees.
const RUNS_SSH = runs("ssh|scp|sftp");

const KILLS_BY_PATTERN = (command: string) => runs("pkill|killall").test(command)
  || /\bkill\b[^;&|\n]*(\$\(|\x60)\s*pgrep\b/.test(command)
  || /\bpgrep\b[^;&\n]*\|\s*xargs\b[^;&|\n]*\bkill\b/.test(command);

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
  {
    refuses: KILLS_BY_PATTERN,
    reason: "Blocked: signalling processes by name or pattern. Every lane's command lines look alike, "
      + "so a pattern also matches a neighbour's. Stop the PID you started, or your own process group (kill -- -<pgid>).",
  },
];

// Pi gives a bash call no timeout of its own, so a command that blocks (an
// unread FIFO, a prompt) holds the lane until someone aborts it.
export const BASH_CEILING_SECONDS = 1800;

const TIMEOUT_OPTION = /^(-v|--verbose|--preserve-status|-[ks]\S+|--(kill-after|signal)=\S+)$/;
const DURATION = /^(\d+\.?\d*|\.\d+)[smhd]?$/;

// Own timeout: Pi's timeout parameter, or a single `timeout DURATION cmd`.
// Outside '...', any separator, pipe, redirect, subshell, substitution or
// $'...' could run past it: a redirect opens a FIFO before timeout starts.
function hasOwnTimeout(input: { command: string; timeout?: unknown }): boolean {
  if (typeof input.timeout === "number" && input.timeout > 0) return true;
  const command = input.command;
  let quote = "";
  for (let i = 0; i < command.length; i++) {
    const c = command[i];
    if (quote === "'") {
      if (c === "'") quote = "";
    } else if (c === "\\") {
      i++;
    } else if (c === "`" || (c === "$" && "('".includes(command[i + 1]))) {
      return false;
    } else if (quote === '"') {
      if (c === '"') quote = "";
    } else if (c === "'" || c === '"') {
      quote = c;
    } else if (";&|<>()\n".includes(c)) {
      return false;
    }
  }
  const words = command.trim().split(/\s+/);
  if (!/^(\S*\/)?timeout$/.test(words[0])) return false;
  let i = 1;
  while (i < words.length) {
    if (TIMEOUT_OPTION.test(words[i])) i++;
    else if (/^(-[ks]|--(kill-after|signal))$/.test(words[i])) i += 2;
    else break;
  }
  return DURATION.test(words[i] ?? "") && Number.parseFloat(words[i]) > 0 && i + 1 < words.length;
}

export default function (pi: ExtensionAPI) {
  pi.on("tool_call", async (event, _ctx) => {
    if (event.toolName === "bash") {
      const command = String(event.input.command ?? "");
      for (const { refuses, reason } of BASH_REFUSALS) {
        if (typeof refuses === "function" ? refuses(command) : refuses.test(command)) {
          return { block: true, reason };
        }
      }
      // Pi executes event.input as this hook leaves it (docs/extensions.md, tool_call).
      if (!hasOwnTimeout(event.input)) {
        event.input.command = `timeout --kill-after=30 ${BASH_CEILING_SECONDS} bash -c '`
          + command.replaceAll("'", "'\\''") + "'";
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
