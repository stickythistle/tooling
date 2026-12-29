#!/usr/bin/env node
// Runs harness/policy.ts's tool_call hook on tool calls a lane could make.
// Node strips the policy's types itself; one that cannot has no answer (3).
import process from "node:process";

if (!process.features.typescript) {
  console.log(`UNPROVABLE: node ${process.version} cannot load TypeScript`);
  process.exit(3);
}

const { default: policy } = await import("../harness/policy.ts");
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

await bash("git push", "git push origin lane/1", null);
await bash("remote-run", "remote-run --host builder -- cargo test", null);
await bash("remote-task", "remote-task builder just test", null);


if (failures.length) {
  console.log("FAIL:");
  for (const f of failures) console.log(" -", f);
  process.exit(1);
}
console.log("PASS pi policy");
