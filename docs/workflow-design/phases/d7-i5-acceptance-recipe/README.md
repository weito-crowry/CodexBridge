# D7-I5 operational acceptance fixture

This seed contains two independent boundary defects and two unchanged
\`unittest\` modules. It is a test fixture, not a CodexBridge product recipe.

- Issue \`D7-I5-A\` may change only \`lower_bound.py\`.
- Issue \`D7-I5-B\` may change only \`upper_bound.py\`.
- Tests live under \`tests/\` and must remain byte-identical.
- Each exact verification command is provided by the I4 input template.
- The baseline commit has one failing assertion in each Issue-specific test.
- The full suite has two passing tests after both repairs.

\`scripts/d7_i5_acceptance.ps1 -Action Initialize\` copies this seed into a
newly named workspace beneath an already configured allowed root. It creates
a separate local bare remote under OS Temp, sets Git identity only inside the
fixture repository, pushes the baseline \`main\` commit to that local remote,
and writes a one-run plan with preallocated mutation/request IDs to Temp.
It never accesses a Bridge API.

The operator helper has separate \`Validate\`, \`Submit\`, and \`Observe\` actions.
Only \`Submit\` performs the three explicit I5-B POSTs (save child, save root,
start once). \`Observe\` uses GET plus a read-only request-ledger lookup when the
start response did not return IDs. A plan journal prevents resubmission;
after an ambiguous POST, use \`Observe\` and do not rerun \`Submit\`.

The two issues use \`gpt-6-luna\` / \`medium\`, 300 seconds per Agent role, and
\`max_attempts: 2\`, matching the accepted I4 input shape and the prior D6
Agent model/effort. They request a single-file boundary correction, forbid
test edits and Git mutation in Agent prompts, and use fixed exact
\`unittest\` and read-only diff commands. Operator verification after the
Workflow is independent of Agent reports.

The I5-A-created fixture path, baseline SHA, remote path, test hashes, IDs and
logs are recorded in the separate Temp run plan/evidence. No fixture state or
Agent output is committed here.

Before its single saved-run POST, Submit reads both exact saved revision
resources and checks the root task graph's pinned child call node. The graph
endpoint is a task projection, not the D6 pinned revision graph. The saved-run
body contains only the API-supported request ID, revision, workspace root and
input fields. `Observe` consumes the direct business result, bounded workflow
list and root-projected Agent invocation list; after an ambiguous start, it is
read-only and `Submit` must not be repeated.
