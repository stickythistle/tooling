# Structure checks

The check that cost a merge comes first. The rest are ordered by how often each came up.

The distributed-architecture section carries the architecture rules, and it names the changes it applies to: a broker, a saga, event sourcing, CQRS, a table with an invariant, a cross-module query, a third-party call after a commit, or a replacement.

## Checks that blocked a merge

- **A piece of work is done in one place.** (duplication)
  - Look at each helper, task, path and rule the change adds: the tree that already does that work, plus the open pull requests that already do it.
  - The violation is a second implementation of what the tree has, or of what an open pull request already has.
  - The forms it takes: a new packaging task beside the existing one, a helper that repeats another helper's block, a mechanism that resolves a rule the framework already resolves.
  - Example: two open pull requests implemented the same attribution with different rules; only one could merge.
  - Example: a new packaging task and a release workflow duplicated the task the repository already had; the version pin could drift between them.
  - Example: a reporter reimplemented the client's send; the client offered only the retrying variant.
  - Example (stickythistle/praxis#225): `crates/praxis-db/src/treatment_plans.rs:1378–1412` adds a fifth copy of the `seal`/`open` column-encryption wrappers, after `teeth.rs:771` and `visits.rs:639`.

## Distributed architecture

These checks apply when a change draws a process, service or module boundary: a broker, a saga, event sourcing, CQRS, a table with an invariant, a cross-module query, a third-party call after a commit, or a replacement.

- **A distributed pattern names its symptom.** (distributed architecture)
  - Look at each change that adds a service or process boundary, a message broker, a saga, event sourcing or CQRS: the problem it solves.
  - The violation is a pattern with no symptom named, or one whose complexity the team suffers from more than the problem it solves.
  - The change answers the pattern's drawbacks section as well: the team suffers more from that problem today than from the complexity the pattern adds. Without that answer, it is a finding.
  - Example: a change that adds a broker so two modules can talk, with no symptom named and the broker's own drawbacks unanswered.
  - Source: https://microservices.io/patterns/data/saga.html and https://microservices.io/patterns/data/cqrs.html: the Resulting context of each pattern lists its drawbacks.
  - The saga's names the lack of automatic rollback and the lack of isolation; CQRS's names added complexity, code duplication and replication lag.

- **A split needs one of three triggers.** (distributed architecture)
  - Look at each change that gives a capability its own service or process: the trigger behind it.
  - The violation is a split with none of the three triggers: organizational friction (teams blocking each other, merge conflicts, deploy trains); asymmetric scaling or hardware (GPU, high memory, another scaling curve); fault or security isolation (crashes, leaks, compliance boundaries).
  - Example: a change that gives a capability its own service, with none of the three triggers behind it.
  - Source: https://microservices.io/patterns/microservices.html: the five dark energy forces, team autonomy among them, plus segregation by characteristics; https://microservices.io/articles/dark-energy-dark-matter/dark-energy/segregate-by-characteristics.html: resource requirements, security, business criticality.

- **Modules follow business capabilities, not technical tiers.** (distributed architecture)
  - Look at each module the change adds: what it is named for, how many capabilities it spans.
  - The violation is a module named for a layer (handlers, services, repositories) that spans several capabilities.
  - Example: a change that adds a top-level module named for a layer, spanning several capabilities.
  - Source: https://microservices.io/patterns/decomposition/decompose-by-business-capability.html: the Resulting context names a stable architecture, business capabilities being relatively stable, plus teams organised around delivering business value; https://microservices.io/articles/dark-energy-dark-matter/dark-energy/team-autonomy.html: a modular monolith organised around the subdomains, in place of technically oriented layers.

- **A table with an invariant has one writer.** (distributed architecture)
  - Look at each table whose correctness depends on a rule its owning module enforces: every write to it.
  - The violation is a write from another module. Where a table's correctness depends on rules its owner enforces (a balance that must equal the sum of its movements), a write from outside the owner is a finding.
  - It is also a finding on a rule only the owner's code keeps, with no schema enforcement, when the change or its risk note names a bypass.
  - Example: a module that writes the balance table another module owns, where the rule that keeps the balance equal to its movements lives in the owner.
  - Example (stickythistle/praxis#225): `total_fee` (`crates/praxis-db/migrations/0017_treatment_plans.sql:22`) must equal the sum of its plan's items; the repository code (`rewrite_total`) alone keeps it; the schema carries no trigger; the PR's risk note names a row written outside the repository.
  - Source: https://microservices.io/patterns/data/database-per-service.html: the Forces section, some business transactions must enforce invariants that span multiple services; https://microservices.io/patterns/data/shared-database.html: the drawbacks it names, development-time coupling over shared schema changes and runtime coupling between the services.

- **A rule moved from its owner to its callers is a finding.** (distributed architecture)
  - Look at each rule the change moves out of the function or module that produces the outcome: where it now lives.
  - The violation is a rule moved from its owner to its callers: every caller must now remember it; one that forgets drops it silently.
  - Example (stickythistle/hypatia-dev#709): the `placeholder.created` notice moved from `ensure_test_cases` into five callers (`crates/db/src/repo/ingest.rs:502`, `intent.rs:154`, `test_result.rs:355`, `trigger.rs:572`, `catalog.rs:77`); the next caller of `ensure_test_cases` that forgets it drops the event silently.
  - Source: https://microservices.io/patterns/data/transactional-outbox.html: the Solution section, the service stores the message in the database as part of the transaction that updates the business entities.

- **A cross-module read join is a finding only on a named symptom.** (distributed architecture)
  - Look at each query that joins another module's tables: the symptom it causes.
  - Read joins across modules are fine: reports legitimately span capabilities. A cross-module read becomes a finding only on one of the symptoms below; the finding names it.
  - The violation is a cross-module read with one of the symptoms: a migration to one capability's tables forces query edits in another, one capability's tests seed another capability's tables, or parallel work keeps conflicting in the same query files.
  - Example: a report that joins two modules' tables, where the finding names the symptom: a migration to one capability's tables forcing query edits in another.
  - Source: https://microservices.io/patterns/data/database-per-service.html: the Resulting context sends a join across services to API Composition or CQRS, the join then happening outside one database.

- **In-process events come first.** (distributed architecture)
  - Look at each event one module sends another: how it travels.
  - The violation is an external broker introduced ahead of an in-process bus. Domain events between modules go through an in-process bus first; an external broker comes after the symptom needs it.
  - Example: a change that sends a domain event through a broker, where an in-process bus would carry it between the modules.
  - Source: https://microservices.io/patterns/monolithic.html: the dark matter forces, simple interactions, prefer ACID over BASE, minimise runtime coupling.

- **Writes to outside systems go through an outbox.** (distributed architecture)
  - Look at each transaction the change commits: the calls it makes after the commit.
  - The violation is the external call in the same code path as the commit: a dual write. The external call is a job committed with the change.
  - Example: a transaction that commits and then calls the payment gateway in the same path, with no job committed for the call.
  - Source: https://microservices.io/patterns/data/transactional-outbox.html: the Forces section, if the database transaction commits then the messages must be sent; if the database rolls back the messages must not be sent.
  - The Result context names the drawback: the developer may forget to publish after the update.

- **Replacements are strangled, not rewritten.** (distributed architecture)
  - Look at each component the change replaces: how traffic reaches the new one.
  - The violation is a big-bang swap. A replacement routes traffic to the new path incrementally and keeps the old path live until it is empty.
  - Example: a change that drops the old component in one step, with nothing routing traffic to the new path first.
  - Source: https://microservices.io/patterns/refactoring/strangler-application.html: the Solution section, modernise an application by incrementally developing a new application around the legacy one.

## Checks that recur

- **A shared value or rule is defined once.** (duplication)
  - Look at each default, cap, prefix, path or classification rule in the code the change touches: the constant that holds it.
  - The violation is a value restated where the shared constant would do; a rule the code carries written down in two places, with wording that already disagrees.
  - Example: a new list endpoint carried its own limit default and cap, where every other endpoint shared them.
  - Example: an attribution rule was stated in two places with conflicting semantics for the same command.

- **Nothing is added or left behind that nothing uses.** (scope)
  - Look at each function, type, option, credential and tool the change adds, plus each entry it leaves behind: who calls it.
  - The violation is a public function with no caller, an argument kept but ignored, a credential and a role nothing calls for, a tool nothing in the pipeline runs, an entry left behind for code that is gone.
  - Example: a method was added as public API with no callers and no test exercising it.

- **The diff is one change.** (scope)
  - Look at each hunk in the diff against the goal the pull request states: the work it does beside the work it claims.
  - The violation is unrelated work in the same diff: a second gate, a reformat, a comment rewording.
  - Example: a new packaging gate was bundled in with a password-removal fix.

- **One round trip where one will do.** (architecture)
  - Look at each sequence of reads or writes the change makes against a store.
  - The violation is three queries where the join already answers it in one; a process per file where the command's own output answers it.
  - Example: a lookup, an identity check and a touch ran as three round trips where one query with the existing join sufficed.

- **The change does what the issue asked for.** (scope)
  - Look at each rule, constraint, parameter and branch the change adds: the issue that asked for it.
  - The violation is a rule the issue never asked for, plumbing that only a rejected clause needed, or a rejected alternative still carried in the pull request body.
  - Example: a rule that a recorded fix is never assigned again was added; the issue never asked for it.

- **A name says what the thing is.** (naming)
  - Look at each name the change gives a variable, parameter, field or constant: the value it holds.
  - The violation is a name for a derived value, for a role the value never had, or an alias for a constant the standard library already names.
  - Example: a parameter named for one pool's config actually held the base config both pools shared.

- **One check per constraint.** (duplication)
  - Look at each check, validation or query the change adds: where the path already enforces the constraint it adds.
  - The violation is a second length check after the validator that already enforces it, a guard for a case the schema guarantees, a lookup before a filter that already drops the rows.
  - Example: a second explicit length check was added after the validator that already enforces the limit.

- **A new value names something the code already has.** (architecture)
  - Look at each field, enum value or status the change adds: the thing it names.
  - The violation is a value for a type the code never defines, or a state the workflow never reports.
  - Example: fields for a photo and an account id were proposed while the encryption design and the account type were missing.

- **A structured value is carried in structured fields.** (architecture)
  - Look at each value the change produces or returns: the parts it carries.
  - The violation is two values packed into one string a reader has to parse, a status read back out of a message, a primary output carrying a label with the value in it.
  - Example: an entry packed its status and outcome into one string like "satisfied (Pass)", where separate fields carried them.

- **A rule lives where the outcome is decided.** (architecture)
  - Look at each rule the change enforces: the place the outcome it decides is produced.
  - The violation is the rule enforced in one caller; another caller that reaches the same outcome skips it.
  - Example: incrementing the counter in the caller of the function that decides would miss the direct calls in tests.

- **A rule the compiler checks is left to the compiler.** (architecture)
  - Look at each list, table, index or query the change writes by hand: the code it mirrors.
  - The violation is a dispatch table or setter index that has to be edited beside the code it mirrors, a raw query string where the typed macro reads the schema.
  - Example: a hand-made setter index and match dispatch table required editing two lists that must line up.

- **A production API carries no test-only parameter.** (architecture)
  - Look at each parameter, option or field the change adds to a public API: who passes it.
  - The violation is a parameter only a test passes; the production signature carries the test's shape.
  - Example: the settings loader and the defaults constructor accepted a test root path that only tests pass.

- **A logical change stays whole.** (scope)
  - Look at each change the diff makes that has to land with another: the files it is spread across.
  - The violation is one logical change spread across two files that belong in one.
  - Example: one schema change was split across two migration files, where it had to land in one.

- **A thing is named by the one that creates it.** (naming)
  - Look at each identifier the change reads back from a tool's output or from generated data.
  - The violation is an id scraped from the output, where a name passed at creation would answer it.
  - Example: a session id was scraped from the tool's stderr; a name passed at creation would have answered it.

- **A file lives in the module that owns it.** (architecture)
  - Look at each module the change adds: the files it holds.
  - The violation is a file pulled into another module by path, or its functions made public in place; the tree and the code disagree.
  - Example: the fix a reviewer warned against, a file included in another module with a path attribute and its functions made public in place.

- **The raw payload is kept beside what is derived from it.** (architecture)
  - Look at each value the change derives from a provider's payload: the payload itself.
  - The violation is the payload dropped once parsed; the derived number cannot be checked against it.
  - Example: a provider's usage block was parsed and dropped; the reviewer asked for the raw block kept beside it.

- **One path where one will do.** (duplication)
  - Look at each path the change adds that answers the same question as another: a fallback, a second parser, a second way to read a value.
  - The violation is a second implementation kept beside the first, a fallback that has to be held equivalent to it by hand.
  - Example: a version reader kept a jq path and a python3 fallback that had to stay equivalent; the rest of the tooling relied on python3 alone.
