# Correctness checks

Ordered by what each check cost a merge, then by how often it came up. Each
check names its category in parentheses.

- **A partial failure releases only what this operation took.** (state and writes)
  - Look at every multi-step operation the change adds: each resource it takes, writes or replaces; the path that runs when a step fails.
  - The violation is a rollback that undoes resources the operation never created, undoes them in the wrong order, or leaves behind the ones it did create; a state change committed before the side effects it depends on.
  - Example: the undo removed every resource it found, destroying the ones the failed operation had not created.

- **A secret never reaches a place another user can read.** (security)
  - Look at every value the change passes to a command, a log, a file, a response.
  - The violation is a secret on a command line, where any user can read the process list; a secret written to a shared or predictable path.
  - So does a secret redacted afterwards by matching strings; a credential in a machine-level config file, where the platform's own secret store exists.
  - Example: the token was passed as an argument to the HTTP client: any user on the host could read it from the process list.

- **The consumer handles what the producer sends.** (inputs and boundaries)
  - Look at each producer and consumer the change connects: an API and its client, a service and the caller that reaches it.
  - The violation is the consumer answering only the request shapes one client sends, with its own error in place of the upstream's.
  - So do the two sides disagreeing on the scheme, where no request reaches the far end.
  - Example: the proxy answered only the two request paths it knew and refused the third client's path with a 404 of its own.

- **A workload gets only what it needs.** (security)
  - Look at each environment, credential or directory the change hands to a child process or a sandbox.
  - The violation is the whole operator environment inherited wholesale: keys, agent sockets and caches the workload never needs stay reachable from it. A denylist of known credential names reads the same way.
  - Example: the harness inherited the operator's whole environment, including SSH keys, API keys and live checkouts.

- **A failure is reported as a failure.** (failure paths)
  - Look at every fallible call whose result the change discards, defaults or continues past.
  - The violation is the error swallowed, the code falling back to a default, the operation reporting success whatever happened.
  - So does a stored value used without a check; a missing file dropped without failing the run; a credential update that failed quietly, leaving the old secret live.
  - Example: setting the global default subscriber had its result discarded: every capture read nothing and no diagnostic said why.

- **A value comes from the source it claims to.** (state and writes)
  - Look at each identity, ownership, scope or comparison the change makes: the field it reads, the reference point it compares against, where that value came from.
  - The violation is a value taken from a stale cache, from the ambient environment, or from a state that has moved since it was read.
  - So does a cache keyed without the credential, where one caller is served another's answer.
  - Example: a global check run at load refused every repository, including the ones whose own settings allowed it.

- **Two callers cannot take the same thing.** (concurrency)
  - Look at each resource two callers can reach at once: a claim, a lock, a row, a file.
  - The violation is a read followed by a write with nothing between them: the second caller acts on what the first changed.
  - So does a check that reads the state and writes later, where another writer's commit is overwritten; a cleanup that removes what another caller is using.
  - Example: the cleanup ran without the lock the build held; a tree could be removed while it was still being built.

- **A configuration change takes effect.** (config and infrastructure)
  - Look at each value the operator sets; each service or deployment that reads it; the step that activates it.
  - The violation is the change applied without the activation step: the service keeps running the old value. A value the operator set never read by the code that needs it reads the same way.
  - Example: the change enabled the service but never restarted it: the new key file was never read and key authentication failed.

- **A verdict reads the check's conclusion, not its output.** (config and infrastructure)
  - Look at each gate, pipeline or wrapper that decides whether a change is green.
  - The violation is the verdict read from printed lines with the exit status ignored; a failed run counted as a run with nothing pending.
  - So does a later passing run failing to supersede an earlier failure; a control that reported a pass while its own checks failed.
  - Example: a failed run was counted as a run with nothing pending; a red head passed the check.

- **The manifest names an API group, version and kind the platform accepts.** (config and infrastructure)
  - Look at each manifest; each command the change runs against the platform.
  - The violation is an identifier the platform expects in another form: the resource is refused at apply time.
  - Example: the ingress named the wrong API group: the platform refused it on every apply.

- **The end state is the state the change promised.** (state and writes)
  - Look at each check the change runs after it writes.
  - The violation is a check that confirms one part of the end state and leaves the rest unconfirmed; an early exit that skips the steps the end of the loop would have run.
  - Example: a repair that failed while the process was still running exited 0 with no alert.

- **A continuation resumes the work it inherits.** (state and writes)
  - Look at each path that continues, resumes or retries an earlier attempt.
  - The violation is the path running the whole task again, or writing this attempt's state over the state the earlier attempts accumulated.
  - Example: continuing re-ran the whole task; the stopped session was never resumed and everything the earlier attempt had done was lost.

- **A destructive step confirms the target is in the state it expects.** (state and writes)
  - Look at each step that deletes, resets, replaces or overwrites.
  - The violation is the step running without reading the target's current state: it removes work that was not there to replace.
  - Example: restoring a worktree ran a hard reset and a clean on any worktree, without checking for uncommitted work.

- **The deployment's dependencies resolve at run time.** (config and infrastructure)
  - Look at each image, secret, unit and target the deployment names.
  - The violation is an image no registry can pull with the credentials configured, a unit with no declared user, a target the deployment cannot reach.
  - Example: the deployment named a private registry image with no pull secret configured: the pods could never pull it.

- **An input is checked before it is used.** (inputs and boundaries)
  - Look at each value the change reads from outside: a config file, an environment variable, a request field, a record on disk; the guard that accepts it.
  - The violation is a guard written for one shape of the value: a misspelled key, a leading space, a different case or an empty value passes through it.
  - So does a setting read as a raw string key, where a typo becomes a setting nobody notices.
  - Example: a prefix pattern matched only records that began with the prefix: comments that started with other text or used a different case were missed.

- **An empty or absent value is handled, not defaulted.** (inputs and boundaries)
  - Look at each state the change can be in; each optional value it reads; each place it is written out.
  - The violation is a state with no branch: it returns a default, crashes or hangs. One bad field rejecting a whole report reads the same way.
  - So does a missing value turned into an empty string or a default. So does an absent path turned into the working directory. So does a parser's default read as a value the parser reported.
  - Example: a missing script name became an empty string in the webhook payload, where it should have stayed null.

- **Each kind of failure gets its own code.** (failure paths)
  - Look at each error the change returns; the status or exit code the caller sees.
  - The violation is two different failures sharing a code: the caller retries the wrong one. A refusal with no code of its own reads the same way.
  - So does a dependency failure reported with the code of an internal one.
  - Example: bad SQL, a dirty migration, a checksum mismatch and an auth error all exited with the same code: the service restarted in a loop.

- **Every object carries the access control it needs.** (security)
  - Look at each table, partition, view and grant the change adds.
  - The violation is the control applied only to the parent: the partitions, the views and the bypass paths stay open. A view with no grant the application reads it with reads the same way.
  - So does a new database left with its default privileges in place.
  - Example: the guard covered the parent table and the partitions carried no row-level security of their own.

- **A name is unique before it is used.** (state and writes)
  - Look at each name, number or identifier the change creates; the names already in use.
  - The violation is a name that collides with one already live, or two entries that resolve to the same record and get applied one by one.
  - Example: bucketing by the script name missed the conflict between two names that shared one external key for the same test case.

- **A match is anchored to the whole token.** (inputs and boundaries)
  - Look at each pattern, prefix test or binary search the change adds.
  - The violation is a match that fires on a substring inside a longer word, or a search over data whose order or structure the search assumes and never finds.
  - Example: the check for a word in lower case matched a different word that happened to contain the same letters.

- **A page keeps every row exactly once.** (inputs and boundaries)
  - Look at each cursor, page limit and filter the change adds.
  - The violation is a cursor built from one column while the rows are ordered by another: renaming a record between pages skips it or repeats it.
  - Example: the cursor used only the record's identifier: renaming that record between pages silently skipped or repeated rows.

- **A report states only what was checked.** (state and writes)
  - Look at each status, verdict, score and message the change produces.
  - The violation is a condition reported before it was checked: a finding that was never there; a parent with no checks answered red where the verdict should have been pending.
  - Example: a parent with no checks returned red; the verdict should have been pending.

- **Every precondition is checked before the first write.** (state and writes)
  - Look at each write, publish or other side effect: the check that authorises it; where in the sequence that check sits.
  - The violation is the check running after the effect: a request the check rejects still writes. A validation placed so late that it aborts the whole run reads the same way.
  - Example: the upload wrote its object before the ownership check: an upload from another owner still landed in the bucket.

- **An authorization check names the role the caller holds.** (security)
  - Look at each authorization check the change makes; the caller it runs for.
  - The violation is the check reused from another context: the wrong role is required of the caller in front of it.
  - Example: a runner with no user identity was given the carve-out meant for real users.

- **A value is handled in the type it has.** (state and writes)
  - Look at each value the change compares, counts or passes on: the type it carries.
  - The violation is an identifier compared as a string, a timestamp with no offset, two types mixed in one expression with no cast.
  - Example: the merge sorted an identifier as a string; the order changed once the identifiers grew past three digits.

- **The code compiles and its imports resolve.** (state and writes)
  - Look at each module the change adds; each path it names.
  - The violation is an import that resolves to nothing, a variable used before it is defined, a workspace that fails to build; a matrix of status values never compiled against the names it carries.
  - Example: an import named a type that lives in another module: the workspace did not compile.

- **A URL is canonicalised before it is used.** (security)
  - Look at each URL, path or identifier the change accepts from outside.
  - The violation is a URL checked in one spelling and used in another: credentials in the authority slip past the check.
  - Example: a URL with a doubled slash passed the credential check: the authority looked empty after the extra slash.

- **A newer or incompatible state is refused.** (inputs and boundaries)
  - Look at each place the change reads a state it did not write: a schema, a snapshot, a config file.
  - The violation is a state from a newer build passing quietly; a snapshot in a format the code cannot read falling through to a live lookup that returns something else.
  - A parser that fails on data the previous parser accepted reads the same way: the records it cannot read keep their old state.
  - Example: the startup check looked for missing migrations only: a schema from a newer build passed silently.

- **A signal stops the work it promised to stop.** (failure paths)
  - Look at each handler that waits for a stop signal, spawns a child, polls for shutdown.
  - The violation is the handler returning before the signal arrives; the child put in its own process group, where the parent never sees the terminal signal; the wait checking the signal only before and after the sleep.
  - Example: the signal fallback created a stream for a different signal and discarded it, then returned at once; it never waited for the stop.

- **A long-lived credential carries its own expiry.** (config and infrastructure)
  - Look at each credential the change issues by hand or renews on a schedule.
  - The violation is a credential with no lifetime of its own, with nothing that warns before it stops working.
  - Example: renewal stopped quietly; the leaf certificate would have expired with no alert.

- **A command the change builds passes its arguments the way the tool reads them.** (state and writes)
  - Look at each command the change assembles; the flags and the positional arguments it passes.
  - The violation is a flag the tool reads after a separator left before it, a flag of the caller's colliding with one the helper adds, a multi-word command left to be split.
  - Example: the exact-match flag was passed before the separator, where the tool expects it after.

- **A format is parsed by the parser for that format.** (inputs and boundaries)
  - Look at each format the change parses: a config file, a command's output, a structured document.
  - The violation is a hand-written reader for a format with many valid forms, where a library already reads them all.
  - Example: a config file was parsed by a hand-written reader; the library's safe loader already read that format.

- **A command against the platform is run against the version it will meet.** (config and infrastructure)
  - Look at each command the change runs against the platform; the version it will meet.
  - The violation is an expression the tool's version answers empty, with exit 0, read as a result.
  - Example: a certificate query returned an empty string with exit 0 on the cluster's own client version; every run then failed for a missing key.

- **The tool reads its configuration from the repository, not the environment.** (security)
  - Look at each config file, allowlist and binary the security tooling reads.
  - The violation is the file read from the working tree: an untracked copy can silence the scan. The binary resolved through the environment's path reads the same way.
  - Example: the secret scanner read its allowlist from the working tree and took the environment's override: an untracked allowlist could silence it.

- **A volume claim is refused when the device behind it is missing.** (config and infrastructure)
  - Look at each volume claim the change accepts; the device behind it.
  - The violation is the claim accepted while the device was unmounted: the data landed somewhere else.
  - Example: the claim was accepted while the drive behind it was unmounted; the data landed in a plain directory on another device.

- **An evaluation workspace holds only what the task may see.** (security)
  - Look at each workspace, clone or fixture the change prepares for an evaluation.
  - The violation is a copy that carries the reference solution's objects: a task can read the answer.
  - Example: the bare clone carried every object, including the reference solution's commits; deleting the refs left them reachable.

- **Slow work runs outside the lock.** (concurrency)
  - Look at each transaction, lock or event loop that holds while something slow happens.
  - The violation is the slow call inside the locked section, one row at a time inside a row lock.
  - Example: the password verification ran inside the async handler on the executor's own workers: it stalled every other request.

- **A write replaces what it means to replace and keeps everything else.** (state and writes)
  - Look at each file write; each merge of two collections.
  - The violation is the write truncating the file before the new content lands, dropping the owner or the mode of the file it replaced; a merge that replaces the entries it already had.
  - Example: the config file was rewritten with a shell redirect that truncates it first: an interruption lost the whole file.

- **The change works on the machine it is applied to.** (config and infrastructure)
  - Look at each startup, install or setup path; each value the change reads from the environment it did not create.
  - The violation is a path that assumes a fresh machine: a second run, a stopped service or an existing configuration is handled wrongly.
  - Example: the setup script could not recover from a stopped or outdated container: a re-run was blocked.

- **Everything that changes the build or the rollout is in the fingerprint.** (config and infrastructure)
  - Look at each hash, cache key or rebuild trigger the change defines.
  - The violation is an input left out of the fingerprint: a change to it deploys nothing; a trigger that selects only the source files, not the migrations and manifests beside them.
  - Example: the build had no dependency on the migrations directory: an edited query file left the old binary in place.

- **The host, the artifact and the endpoint are verified before they are trusted.** (security)
  - Look at each host key, downloaded binary and remote URL the change accepts.
  - The violation is a first connection trusted without checking the key; an artifact run without a checksum.
  - Example: the first connection trusted whatever host answered: a private key could be sent to anything pretending to be the target.

- **A released resource stays released and gives back its share.** (state and writes)
  - Look at each resource the change stops, frees or replaces; the pool it draws from.
  - The violation is the resource coming straight back, or the share it held staying taken: the next caller waits for it by hand.
  - Example: the stopped resource kept its share; the next caller waited for it until someone released it by hand.

- **A rollout has room to place each new pod.** (config and infrastructure)
  - Look at each workload the change rolls out; the rule that keeps its pods apart; the room the rollout has.
  - The violation is a surge that cannot place the new pod: the rule leaves it nowhere to go.
  - Example: three replicas with a rule keeping them on separate nodes; the default surge left no room for the new pod. The rollout deadlocked.

- **A reconcile script acts only on what changed.** (config and infrastructure)
  - Look at each script the change runs repeatedly to bring a system to a state.
  - The violation is the script rewriting every file and restarting every service on each run; a change judged from the files alone, with the state of the service left out.
  - A notice sent on every run, where it belongs on the transition, reads the same way.
  - Example: the restart notice went out on every run; a service that never came up produced a message every few minutes.

- **A message goes out once, whole.** (state and writes)
  - Look at each place the change sends several parts of one message.
  - The violation is the parts going out one by one; a held message shrinking to its header when a newer one arrives.
  - Example: five replies meant for one comment were posted as five separate comments.

- **A legal or regulatory statement carries its conditions.** (state and writes)
  - Look at each statement of obligation, permission or deadline the change makes.
  - The violation is a condition left out: the statement is then stronger than the source it quotes. A statement that contradicts the analysis it was corrected against reads the same way.
  - Example: the breach-notice row stated an unconditional period, while the corrected row said the clock could start earlier in another case.

- **A best-effort report never stalls the work behind it.** (failure paths)
  - Look at each reporting path the change runs alongside the work it reports on.
  - The violation is the report retrying with a long timeout: a refused connection stalls the caller.
  - Example: the reporter reused the retrying client: a refused connection stalled every test that posted to it.

- **A field means the same thing at every source.** (inputs and boundaries)
  - Look at each field the change takes from more than one provider.
  - The violation is one normalisation applied to two fields that count different things.
  - Example: one provider counted the cached tokens inside its prompt count while another excluded them; one subtraction applied to both counted them twice.

- **A string is trimmed of the prefix, not of its characters.** (state and writes)
  - Look at each string the change trims; the prefix it means to drop.
  - The violation is the trimming method taking characters off the front where the prefix was meant.
  - Example: the path prefix was stripped by characters; the leading dot went with it.

- **An access to sensitive data is recorded before the data is rendered.** (security)
  - Look at each endpoint that returns a record; the access event it writes.
  - The violation is the event written after the data is returned, or never written on the path that returns it.
  - Example: the edit handler returned the record without recording the access; the read left no trace.

- **A production path reaches the code the change adds.** (state and writes)
  - Look at each function, branch or fallback the change adds; the code path that reaches it outside the tests.
  - The violation is a path that only its own test calls: the behaviour never runs anywhere else.
  - Example: a fallback the change adds was called only by its own test; the path that runs in production never reached it.

- **A dry run changes nothing.** (state and writes)
  - Look at each path the change marks as a dry run, a preview or a no-op.
  - The violation is the path doing the work anyway: it never read the flag that says not to.
  - Example: the tree path deleted the trees even in dry-run mode; it never checked the flag.

- **A constraint allows the operation to happen again.** (config and infrastructure)
  - Look at each constraint the change adds; the operations it covers over a resource's life.
  - The violation is a constraint that blocks the second of two operations the resource has to survive.
  - Example: a unique constraint on the account and a fixed name blocked the second session after the first ended.

- **The published artifact is the artifact that was tested.** (config and infrastructure)
  - Look at each publish or release step.
  - The violation is the release step rebuilding the artifact, when the one that was tested was ready to publish.
  - Example: the publish job rebuilt the package; the artifact that had passed its tests was never downloaded.

- **A role runs only where its user has the privilege.** (config and infrastructure)
  - Look at each role, playbook or package the change adds; the host it will run on.
  - The violation is a role that runs where the user lacks the privilege: it fails on that host every time.
  - Example: a host was added to a group of hosts whose user lacks the privilege: the role failed on it every time.

- **A fallback path works with the request it actually sends.** (inputs and boundaries)
  - Look at each path that runs when the main path is unavailable: a form without the script, a manual path, a fallback parser.
  - The violation is the fallback sending a request the server rejects; the field added to the form where the server should accept the request without it.
  - Example: the no-script form omitted the idempotency key: the server answered 422 and the fallback path never worked.

- **An event is stamped when it happens.** (state and writes)
  - Look at each timestamp the change writes.
  - The violation is the stamp taken after the side effect it describes: the last request falls outside the window it belongs to.
  - Example: the record was stamped after the response was sent: the last request fell outside its run window.

- **The error says what went wrong and where.** (failure paths)
  - Look at each message the change writes on a failure.
  - The violation is a message that names the wrong value, drops the place the failure was at, points at a file that is gone by the time the message is read.
  - Example: the message said a password file was required when the URL was the value that was missing.

- **The data is classified where it is stored.** (security)
  - Look at each field the change writes into an audit record, a snapshot, a log.
  - The violation is a restricted field stored where the policy says leave it out, a record with no actor and no time.
  - Example: the audit record carried an email address and a last-login time, both of which the policy says must be left out.

- **An expensive check runs after the cheap condition that would have skipped it.** (inputs and boundaries)
  - Look at each check the change runs; the condition that would have skipped it.
  - The violation is the expensive check running before the cheap condition: the work happens on every call.
  - Example: the full membership accounting ran on every ingest, before the check that would have skipped it.

- **A path that only reads takes no lock.** (concurrency)
  - Look at each path the change takes a lock on; what it changes.
  - The violation is the lock taken on a path that only reads: that path fails while another run holds the lock.
  - Example: the listing path took the tree lock; it failed while a run was in progress.

- **A record written before a field existed keeps its old behaviour.** (data migration)
  - Look at each field the change adds; the records written before it existed.
  - The violation is a default that differs from the behaviour those records had.
  - Example: lines written before the field existed defaulted to accepting only one reply kind; every line-comment reply on them was refused.

- **A backfill updates the rows in the order it means to.** (data migration)
  - Look at each backfill; the order it assigns its values in; the trigger that watches it.
  - The violation is the trigger created before the backfill: it fires on the rows the backfill is rewriting; the update left in the order the rows happen to sit in.
  - Example: the trigger was created before the backfill; every row it rewrote was written twice.

- **Retry what can recover; drop only what is wrong with this one request.** (failure paths)
  - Look at each loop that repeats an operation; each failure that ends it.
  - The violation is a daemon that exits on the first transient failure; a whole class of failures dropped on the first rejection, where one configuration slip loses every message; a dropped message with nothing said about it.
  - Example: every request that came back unauthorized was treated as one that could never succeed; a token misconfiguration lost every alert.

- **A value that may be stale carries the time it was taken.** (state and writes)
  - Look at each value the change displays that the machine may not have refreshed.
  - The violation is the value shown without the time it was taken: the reader takes it for current.
  - Example: the last activity was shown with no timestamp; the reader took it for the state now.
