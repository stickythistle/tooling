# Test checks

- **The test drives the production path.**
  - Look at the API, the query or the command the test drives; compare it with the one the code under test uses.
  - The violation is a test that seeds through another API, or calls the function the defect sits above.
  - Example: a test seeded its rows with a plain INSERT while the code claims them with a locking UPDATE.

- **The fake behaves like the real tool.**
  - Look at each stub, fixture and hand-built request body the test drives.
  - The violation is a stub that accepts any argument, returns the shape the buggy code expects, or prints what the real tool never prints.
  - A hand-built body carrying a field the real client never sends is a violation; so is a stub that applies the filter the code under test is meant to apply.
  - Example: a stub looked for the literal query string and filtered the rows itself; the broken filter never ran.

- **A changed contract updates every suite that asserts it.**
  - Look at each status code, exit code and configuration entry the change replaces.
  - The violation is a sibling suite that still asserts the old value.
  - Example: a sibling suite still asserted the old exit code after the status contract changed.

- **The test fails when the code it covers is broken.**
  - Revert, invert or delete the production line the test guards; the test must go red.
  - The violation is an assertion that compares a value with itself, names another property than the test claims, or is so broad that a correct change fails it.
  - A probe that never runs, or a guard the toolchain already rules out, is a violation too.
  - Example: a test named for a bounded grace period compared a constant with itself.

- **Every branch the change adds has a test.**
  - Look at each new guard, refusal, error path and early exit in the production code.
  - The violation is an untested path, a test that stops before the line it was written for, or two rows that run the same input.
  - Example: two rows of a case table posting the identical batch test the same input twice.

- **Boundary values have their own cases.**
  - Look at each limit, length, cap, page size and rounding rule the change adds.
  - The violation is a test that uses one value far from the limit, or a volume below the default page size.
  - Example: a page-size test with three rows, where the page size never applies.

- **Delivery happens exactly once.**
  - Look at each retry, re-submission and notification path.
  - The violation is a second run that delivers again, an update turned into a remove and an add, or a message the first run could not send and dropped.
  - Example: a notifier that refused the message lost the alert; later runs stayed silent.

- **A configuration change is checked by the suite, not by hand.**
  - Look at each configuration or infrastructure change; check the gate or reload it should select.
  - The violation is a fix verified by hand on one machine, or a configuration change that no test shows selecting the block it should.
  - Example: a registry pull-secret setting was missing; nothing checked for it.

- **Every failure mode has a test.**
  - Look at each new call's failure modes: transport failure, timeout, permission denied, malformed data, wrong type, non-zero exit, death by signal, a shutdown mid-wait, two failures at once.
  - The violation is a failure mode with no case; a timeout path that asserts the return value without an upper bound on the elapsed time is one too.
  - Example: a test asserted that an unreachable service returned, without asserting how long it took.

- **What the change makes visible is asserted.**
  - Look at each message variant, counter, log line and recorded side effect the change produces.
  - The violation is a counter asserted only on the success path, or an action whose own side effect is checked by another action's test.
  - Example: a delivery counter that incremented nothing on transport failure or expiry.

- **The test is independent of the machine it runs on.**
  - Look at every environment variable, credential, config file, clock and shared directory the test reads.
  - The violation is a test that inherits them from the parent, skips when a file happens to exist, or passes only when it runs alone.
  - Example: a test skipped when a config file happened to exist in the CI image.

- **A matcher is tested with the near misses it must reject.**
  - Look at each matcher the change adds.
  - The violation is a test that covers only the exact form the matcher was written for, with the pattern inside legitimate content untested.
  - Example: a pane whose only match was the marker inside a code string was reported as the fault it looks for; no test covered it.

- **Wait on a condition, not a sleep.**
  - Look at each wait in the test.
  - The violation is a fixed sleep that orders two events, or a timeout set near the work it measures.
  - Example: a test slept 50 ms to order a lock acquisition against a probe; it fails on a loaded runner.

- **Change the state between the two operations.**
  - Look at two related operations where the first changes what the second sees.
  - The violation is a test that runs them with the state unchanged.
  - Example: renaming the last row of a page before following the page link was never tested.

- **A created resource is used again by the step that reads it.**
  - Look at the identifier one step creates and the step that reads it back.
  - The violation is a test that uses a plain identifier; a normalisation bug passes.
  - Example: a padded name created by one step was never matched by the step that reads it.

- **Concurrent callers are tested together.**
  - Look at each lock, claim or shared resource the change touches.
  - The violation is a test that exercises one caller at a time.
  - Example: two concurrent claim calls were never tested against each other; both could take the same row.

- **A rejected request leaves nothing behind.**
  - Look at each refusal, denial and dry-run path.
  - The violation is a case that asserts the error message only, with nothing checked about what was written.
  - Example: a dry run deleted the directories it named; no test asserted they survived.

- **Shared helpers get their own tests.**
  - Look at each assertion helper, diagnostic query and test utility the change adds.
  - The violation is a helper whose own boundary cases are left to the tests that use it.
  - Example: an assertion helper had no test of its own; its empty-collection case was broken.

- **Each error variant has a test.**
  - Look at each error the change raises.
  - The violation is a case that checks only that an error came back, without the location or the value it names, or that never runs the recovery steps it prints.
  - Example: a test asserted that a bad setting was rejected, but never checked the line and column the error names.

- **A secret is searched for in every form it can take.**
  - Look at every value the change passes to a command, a log or a telemetry record.
  - The violation is a search for the literal only; the encoded form goes unchecked.
  - Example: a secret passed in a command argument was never asserted absent from the activity log.

- **Two names that resolve to one record.**
  - Look at each place two inputs can resolve to one record.
  - The violation is a test that uses one name; the conflicting case never runs.
  - Example: two names sharing an external key with different categories had no case.

- **A setup script is safe to run twice.**
  - Look at each setup script and each step it leaves half done.
  - The violation is a script that assumes the first run finished cleanly.
  - Example: a setup script re-run after a partial failure reused the state the failed run left behind.

- **A doc comment that promises a test is a test requirement.**
  - Look at each comment on the changed code.
  - The violation is a promise of a bounding test or a procedure that no test file contains.
  - Example: a helper's doc comment promised a bounding test that no test file contained; nothing called the helper.

- **An invariant no test can catch is stated in a comment.**
  - Look at each correctness rule the change relies on.
  - The violation is an invariant that no deterministic test can catch and no comment states.
  - Example: an outcome read that has to stay inside the transaction, stated in a comment because a racing test would be needed.

- **A record written by the previous version still loads.**
  - Look at each persisted record and schema the change extends.
  - The violation is a read that covers only the records the new version wrote.
  - Example: a record from an earlier version, missing the field the new code reads, was never planted in a test.
