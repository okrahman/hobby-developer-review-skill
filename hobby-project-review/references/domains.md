# Who can observe the change?

Choose by what each path produces. A single change can affect several consumers.

| Domain | Trace to | Useful evidence |
|---|---|---|
| Deployed service | Handler, job, queue consumer, CLI, or startup hook that reaches a write or user-visible decision | Entry point, guard sites, retry tests |
| Published library | Exported API and compatibility promise, including defaults, exceptions, and serialized output | Public types, examples, supported versions |
| Data pipeline | Readers of an artifact and their expected units, schema, and timing | Fixture, reader contract, backfill behavior |
| Frontend or client | Reachable screen and action, including important displayed values and repeated submission | Interaction tests, server contract |
| Infrastructure | Resources and workloads changed by a plan | Existing plan, environment scope, durable resource changes |

External consumers of a library are expected. Judge observable compatibility without requiring a list of all users. A missing plan matters if replacement of existing resources could change the decision. For local tools, trace effects on the user's files and environment. Avoid imposing a deployed-service checklist on disposable local output.
