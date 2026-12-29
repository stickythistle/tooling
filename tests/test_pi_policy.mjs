#!/usr/bin/env node
// Runs harness/policy.ts's tool_call hook on tool calls a lane could make.
// Node strips the policy's types itself; one that cannot has no answer (3).
import { spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import process from "node:process";

if (!process.features.typescript) {
  console.log(`UNPROVABLE: node ${process.version} cannot load TypeScript`);
  process.exit(3);
}

const { default: policy, BASH_CEILING_SECONDS } = await import("../harness/policy.ts");
let hook;
policy({ on: (name, handler) => { if (name === "tool_call") hook = handler; } });

const failures = [];

async function expect(label, toolName, input, said) {
  const result = await hook({ toolName, input }, {});
  if (said === null) {
    if (result?.block) failures.push(`${label}: refused: ${result.reason}`);
  } else if (!result?.block) {
    failures.push(`${label}: not refused`);
  } else if (!said.every((s) => result.reason.includes(s))) {
    failures.push(`${label}: the reason does not say ${JSON.stringify(said)}: ${result.reason}`);
  }
}

const bash = (label, command, said) => expect(label, "bash", { command }, said);

await bash("git config", "cd x && git config user.name y", ["git config"]);
await bash("git config --get", "git config --get user.name", null);
await bash("rm -rf", "rm -rf build", ["recursive delete"]);
await bash("force push", "git push -f origin x", ["force push"]);
await bash("lease push", "git push --force-with-lease=x:abc origin x", null);
await bash("stash", "git stash", ["stash list"]);
await bash("gh pr merge", "gh pr merge 5", ["reviewer's"]);
await expect("credential read", "read", { path: "/home/u/.netrc" }, ["credential"]);
await expect("plain read", "read", { path: "src/main.rs" }, null);

const HOST = ["remote-task", "remote-run", "report it and stop"];
await bash("ssh", "ssh builder true", HOST);
await bash("ssh by path", "/usr/bin/ssh -p 22 builder true", HOST);
await bash("scp", "scp out.log builder:/tmp/", HOST);
await bash("sftp", "sftp builder", HOST);
await bash("ssh after &&", "cd x && ssh builder 'docker restart pg'", HOST);
await bash("ssh in a pipeline", "echo true | ssh builder sh", HOST);
await bash("ssh after ;", "date; ssh builder true", HOST);
await bash("ssh in a substitution", "echo $(ssh builder hostname)", HOST);
await bash("ssh under timeout", "timeout 10 ssh builder true", HOST);
await bash("ssh after an assignment", "TERM=xterm ssh builder", HOST);

await bash("ssh in a string", 'echo "connect with ssh builder"', null);
await bash("ssh in a path", "cat ~/.ssh/config", null);
await bash("ssh as an argument", "grep -rn ssh lib/", null);
await bash("ssh-keygen", "ssh-keygen -lf key.pub", null);
await bash("git push", "git push origin lane/1", null);
await bash("remote-run", "remote-run --host builder -- cargo test", null);
await bash("remote-task", "remote-task builder just test", null);

const PATTERN = ["pattern", "neighbour", "PID you started", "process group"];
await bash("pkill -f", 'pkill -TERM -f "gate-verify \\."', PATTERN);
await bash("killall", "killall cargo", PATTERN);
await bash("pkill by path", "/usr/bin/pkill node", PATTERN);
await bash("pkill after &&", "cd x && pkill -f gate", PATTERN);
await bash("pkill after ;", "date; pkill -f gate", PATTERN);
await bash("pkill in a pipeline", "echo y | pkill -f gate", PATTERN);
await bash("killall after &&", "true && killall -TERM node", PATTERN);
await bash("kill $(pgrep)", "kill $(pgrep -f gate-verify)", PATTERN);
await bash("kill `pgrep`", "kill -TERM `pgrep -f gate-verify`", PATTERN);
await bash("pgrep | xargs kill", "pgrep -f gate | xargs kill", PATTERN);
await bash("pgrep | xargs -r kill -9", "pgrep -f gate | xargs -r kill -9", PATTERN);
await bash("kill $(pgrep) after &&", "cd x && kill $(pgrep -f gate)", PATTERN);
await bash("kill $(pgrep) after ;", "date; kill -9 $(pgrep node)", PATTERN);
await bash("pgrep | xargs kill after ;", "date; pgrep node | xargs kill", PATTERN);

await bash("kill a pid", "kill 4242", null);
await bash("kill $pid", "kill -TERM $pid", null);
await bash("kill a job", "kill %1", null);
await bash("kill own group", "kill -- -4242", null);
await bash("kill the pid started", "sleep 9 & pid=$!; kill $pid", null);
await bash("pgrep alone", "pgrep -f gate-verify", null);
await bash("pkill in a string", 'echo "never use pkill -f"', null);
await bash("pkill in a path", "cat docs/pkill.md", null);
await bash("pkill as an argument", "grep -rn pkill harness/", null);

// The ceiling: the hook's command as Pi runs it, under a 1 s ceiling in
// place of the policy's.
async function hooked(command, timeout) {
  const input = timeout === undefined ? { command } : { command, timeout };
  await hook({ toolName: "bash", input }, {});
  return input.command;
}

function run(command, limitMs = 20000) {
  const started = Date.now();
  const r = spawnSync("bash", ["-c", command], { encoding: "utf8", timeout: limitMs, stdin: "ignore" });
  return { status: r.status, out: r.stdout + r.stderr, seconds: (Date.now() - started) / 1000 };
}

const scratch = fs.mkdtempSync(path.join(os.tmpdir(), "pi-policy-"));
fs.mkdirSync(path.join(scratch, "sub"));
const at = (command) => `cd '${scratch}' && ${command}`;

async function ceiled(label, command) {
  const wrapped = await hooked(command);
  const marker = ` ${BASH_CEILING_SECONDS} bash -c '`;
  if (wrapped.split(marker).length !== 2) {
    failures.push(`${label}: not wrapped in the ceiling: ${wrapped}`);
    return;
  }
  const r = run(wrapped.replace(marker, " 1 bash -c '"));
  if (r.status !== 124 || r.seconds > 5) {
    failures.push(`${label}: exit ${r.status} after ${r.seconds}s, not 124 within the ceiling`);
  }
}

await ceiled("blocks forever", "sleep infinity");
await ceiled("opens a FIFO nobody reads", at("mkfifo f1 && exec 9>f1 && echo never"));
await ceiled("timeout, then a separator", "timeout 10 true; sleep infinity");
await ceiled("timeout, then &&", "timeout 10 true && sleep infinity");
await ceiled("timeout, then a newline", "timeout 10 true\nsleep infinity");
await ceiled("timeout with a redirect", at("mkfifo f2 && timeout 10 cat >f2"));
await ceiled("timeout with a substitution", 'timeout 10 echo "$(sleep infinity)"');
await ceiled("timeout with $'...'", "timeout 10 echo $'\\''; sleep infinity");

async function untouched(label, command, timeout) {
  const after = await hooked(command, timeout);
  if (after !== command) failures.push(`${label}: rewritten to ${after}`);
}

// Not run: a CI runner's nested timeout outlived the ceiling's TERM.
if (!(await hooked("timeout 0 sleep infinity")).includes(` ${BASH_CEILING_SECONDS} bash -c '`)) {
  failures.push("timeout 0: not wrapped in the ceiling");
}

await untouched("own timeout", "timeout 3600 gate-verify .");
await untouched("own timeout with options", "timeout -k 30 --signal=KILL 2h cargo test --workspace");
await untouched("own timeout, separators quoted", "timeout 3600 bash -c 'cd x && just test; echo done'");
await untouched("Pi's timeout parameter", "sleep 5; make", 60);

// The wrap runs a command exactly as bash -c runs it unwrapped.
const SCRIPTS = {
  quoting: `printf '%s|' 'it'"'"'s' "two  spaces" \\$HOME '$(not run)' "a\\"b"`,
  heredoc: "cat <<'EOF'\n$HOME 'single' \"double\"\nEOF\ncat <<EOF\nexpanded $((1 + 2))\nEOF",
  "multi-line script": at("cd sub\nexport LANE=x\nf() { echo \"$1 in $(basename \"$PWD\") $LANE\"; }\n"
    + "f one\nbash -c 'echo child sees $LANE'\nfalse || echo recovered\nexit 3"),
};
for (const [label, command] of Object.entries(SCRIPTS)) {
  const plain = run(command);
  const wrapped = run(await hooked(command));
  if (plain.status !== wrapped.status || plain.out !== wrapped.out) {
    failures.push(`${label}: wrapped gives ${JSON.stringify(wrapped)}, unwrapped ${JSON.stringify(plain)}`);
  }
}
fs.rmSync(scratch, { recursive: true });

if (failures.length) {
  console.log("FAIL:");
  for (const f of failures) console.log(" -", f);
  process.exit(1);
}
console.log("PASS pi policy");
