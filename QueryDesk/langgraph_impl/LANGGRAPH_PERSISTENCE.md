# Native LangGraph persistence

QueryDesk now compiles its browser-job **planning graphs with a durable LangGraph checkpointer**. The saver implements LangGraph's `BaseCheckpointSaver` interface using the application's existing SQLite records database. No separate database service or additional checkpoint adapter installation is required.

## Reusable state versus execution authority

Checkpoints are reusable workflow state: interpretation, schema selection, business context, generated SQL, validation findings and model-call progress. They are not reusable permission to execute SQL.

The table/SQL review envelope remains the application's user-facing lifecycle record. It now also contains a server-generated native checkpoint reference. On restart, the app loads the native graph state, checks that it matches the envelope, rechecks current ownership/access, validates metadata/limits, and presents a renewed review. Old UI review versions cannot authorize execution.

The graph still uses the existing external review gates; this change does not replace them with dynamic `interrupt()` nodes. Native state is available through LangGraph `get_state` / `get_state_history` for an authorized bound graph. No raw checkpoint browser/API endpoint is exposed, and clients cannot select arbitrary thread IDs or checkpoint IDs.

## What is persisted

| Information | Native checkpoint behavior |
| --- | --- |
| Question, intent, domain routing and permitted metadata | Saved during planning under the query's owner/source/access context and existing history expiry. |
| Column selection, examples, SQL and planning/model-review artifacts | Saved as metadata-only graph state. |
| Per-query stage path and model-call budget | Carried between planning segments; reducer paths are explicitly replaced rather than duplicated. |
| Human table/SQL decisions | Existing review records retain their safe lifecycle artifacts; accepted execution authority is not serialized into the graph. |
| Connections, model clients, API keys, live approval tickets | Not supported by the checkpoint serializer and never intentionally placed in graph state. |
| Warehouse execution and response/result rows | The execution/response segment runs without a graph saver, even if result-row history is enabled. |

The current browser workflow creates checkpoints at planning super-step boundaries and restores **unexpired waiting/queued review checkpoints**. A restart during an in-flight model stage or uncertain warehouse execution does not automatically replay that stage. Resuming partially completed model stages with durable call reservations and reconciling warehouse execution are separate future work. This feature does not add conversational memory, automatic model learning or distributed job ownership.

## Configuration

Both settings have safe defaults if absent from the existing private `.env`:

```dotenv
LANGGRAPH_PERSISTENCE_ENABLED=true
LANGGRAPH_CHECKPOINT_LIMIT=32
```

`LANGGRAPH_CHECKPOINT_LIMIT` is an integer from 4 to 128. Older native checkpoints and their associated pending writes are pruned per query; the latest review state remains available. Each serialized payload is bounded to 2 MB. Payload bounds do not certify a total-process memory budget.

Restart the backend after configuration/code changes. Model settings show a short recovery notice when persistence is enabled. `/api/config` reports a non-sensitive `workflow_persistence` capability summary.

Disabling the feature makes new planning runs use the previous review-envelope behavior. A previously saved review containing a native reference requires persistence to be enabled for restore; it does not silently discard native integrity checks. Legacy review envelopes without a native reference remain supported under the previous validation rules.

CLI `ask()` runs remain ephemeral by default. Persistence is bound by the browser job manager through `bind_checkpointer`; adding the dependency does not persist arbitrary CLI invocations.

## Ownership, encryption and retention

- One server-owned thread ID is bound to each query job. The server-generated query job ID is its `thread_id`; knowing that ID is not authorization. Different questions receive distinct threads, even for the same account. It is not a shared conversation or user-selected identifier.
- Every saver operation checks the job's owner, source, access stamp, live lifecycle and expiry, and invokes the current access/cancellation guard.
- SQLite records use additive `lg_jobs`, `lg_checkpoints` and `lg_writes` tables in the same database as query history. No warehouse schema is changed.
- Configured local record encryption seals checkpoint state, metadata and pending-write payloads. Existing plaintext graph payloads are sealed during initialization when encryption is enabled. Thread/job IDs and lifecycle keys remain database metadata.
- Serialization uses a fixed JSON codec for supported values, exact numeric values and the known LangGraph `Overwrite` wrapper. There is no pickle fallback or arbitrary type/module import during deserialization. Exceptions become generic interrupted-stage markers, without retaining their messages.
- Query deletion, owner history deletion and expiry maintenance delete associated graph records in the same transaction. Lifecycle checks reject late writers after deletion/expiry.
- Completed jobs seal their threads against further writes; their metadata history remains owner-scoped until the existing query-history expiry/deletion. Failed, cancelled or policy-blocked jobs purge their native planning records and seal against late writes.
- Losing permissions or publishing changed knowledge invalidates the access context; a checkpoint does not bypass that revocation.

Backups still require operator-managed protection and retention. SQLite deletion is not a claim of erasure from every backup or storage layer.

## Recovery flow

1. The planning graph saves native checkpoints synchronously and stops at a table or SQL review boundary.
2. The query manager atomically saves its review envelope, deadline and native reference with the user-visible job snapshot.
3. After a restart, the existing UI identifies eligible work as recoverable. Restoring checks the original expiry/deadline, current access and workflow limits.
4. Native checkpoint state must match the persisted envelope. Missing, modified, wrong-owner or incompatible checkpoints fail closed.
5. The app refreshes the table/schema proposal or verifies the current SQL execution manifest, then issues a new UI review version.
6. Only a fresh accepted decision can enter the uncheckpointed execution segment, where normal permission, manifest and deadline checks still apply.

There is no atomic transaction spanning a graph checkpoint and an external model/warehouse operation. Synchronous planning persistence improves durable state visibility; it does not make remote operations exactly once. A crash between native state save and review-envelope save may leave metadata checkpoints that are not user-restorable; they expire with the job rather than becoming execution authority.

## Verification and operational limits

Tests exercise real compiled LangGraph state/history, new store/workflow recovery, immutable thread scope, exact serialization, bounded history, encryption/migration, wrong keys, deletion/expiry, sealed late writers, legacy/disabled behavior, unchanged budgets/paths, and prevention of result/capability persistence. Existing recovery tests continue to verify fresh approvals, durable execution markers and rejection of running/uncertain execution replay.

The supported deployment is still a single API process with its existing bounded workers. A native saver is not a shared queue, worker lease, cancellation router or distributed approval coordinator. Do not enable multiple API instances by pointing them at the same SQLite file.

Main implementation: `graph_persistence.py`, `workflow.py`, `persistence.py` and `api.py`. The direct `langgraph-checkpoint` dependency is pinned to the already tested locked version; its existing lock entry is unchanged.

Official background: [LangGraph persistence](https://docs.langchain.com/oss/python/langgraph/persistence) and [interrupts and external approval patterns](https://docs.langchain.com/oss/python/langgraph/interrupts).

## Parent conversations

[Saved conversations](CONVERSATIONS.md) now group multiple query jobs without sharing their LangGraph thread IDs or approvals. Conversation history is separate from native graph state and is not yet used as model memory.
