# Conversations with independent query threads

Implemented 24 November 2026. Conversations organize saved questions and answers. Each submitted question remains an independent query job with its own native LangGraph thread, table review, SQL approval, budget, cancellation and restart-recovery state.

## Use the interface

1. Submit a complete English question. The server creates a conversation on its first accepted query; clicking **New conversation** alone creates no empty database record.
2. Submit another complete question to add a separate query thread to the selected conversation. **New question** clears the draft while retaining that conversation.
3. Open a saved conversation in the sidebar. On smaller screens, use **Open conversation** above the workspace. **More conversations** and **Load more questions** retrieve additional bounded pages.
4. Use **New conversation** (or **Start fresh** on smaller screens) to start a separate group or change the data source. A conversation is bound to one source; questions may choose different permitted business domains within it.
5. **Delete conversation** removes that group and its queries, feedback, review envelopes and native checkpoints. It also requests cancellation of outstanding work. **Delete saved history** removes all your conversations and queries. Backups require operator-managed retention.

The selected conversation ID is cached per account in the browser. Questions, answers and checkpoints remain server-side; a reload/restart retrieves eligible saved records from the records database. Existing browser query-ID history remains compatible, and existing live owned server queries are adopted into individual conversations on startup. Anonymous/quarantined legacy records are not exposed by this migration.

## Grouping is not conversational memory

This release does not pass earlier conversation messages, SQL or result rows to the model. Ask **“Show monthly sales for 2025 by region”**, rather than **“Break that down by region.”** Context resolution, bounded conversation summaries and permission-aware follow-ups are future work. There is no vector database, automatic learning, or reuse of old SQL execution authority.

Answers, SQL, tables and feedback are read from existing query snapshots, rather than duplicated in a separate message archive. Native checkpoint scope remains planning/review metadata; executed result rows never enter LangGraph checkpoints. By default, persisted history does not retain result rows. A reopened answer can therefore retain its explanation and SQL without its original tabular rows or chart; rerun with fresh approvals to obtain results again.

## Data model

```mermaid
flowchart TD
    U[Account] --> C[Conversation: server-owned conversation_id]
    C --> Q1[Question 1: query job]
    C --> Q2[Question 2: query job]
    Q1 --> T1[LangGraph thread_id = query job 1 ID]
    Q2 --> T2[LangGraph thread_id = query job 2 ID]
    T1 --> R1[Independent review and SQL approval]
    T2 --> R2[Independent review and SQL approval]
```

The existing SQLite records database gains two additive tables:

- `conversations`: server-generated ID, owner, source, creation and expiry timestamps. No question-derived titles, raw message copies, credentials or results are stored here.
- `conversation_queries`: a unique query ID mapped to its parent conversation. A query belongs to one conversation.

Question/answer payloads retain the existing configured record encryption. Conversation IDs, owner/source IDs, membership and timestamps are database metadata. No new package or service is required.

## Ownership, retention and cancellation

Conversation list/detail/join/delete operations require the owning account, including for administrators. Query history within a conversation is additionally filtered by the current access stamp; existing source/table checks still apply. Knowing a conversation ID grants no access. A conversation never changes database, domain, row or PII permissions. Source-access changes may hide earlier records; the owner may still delete a known conversation after losing source access.

The conversation expires at its first query's history-retention deadline. Later queries cannot extend that deadline: their expiry is capped at the conversation's expiry. Existing migrated queries keep their original deadlines. Reads and new submissions reject expired conversations immediately; the bounded maintenance worker physically removes expired records. Deletion tombstones and submission idempotency prevent late saves and retries from resurrecting deleted work.

Joining/creating a conversation and registering its query snapshot/membership happen in one SQLite transaction. Cross-owner/source membership is rejected again inside that transaction, covering deletion/submission races. Deleting the group atomically removes persisted query artifacts before requesting warehouse/model cancellation. Actual warehouse cancellation remains subject to driver support; deleted jobs cannot publish or persist late results through the normal job lifecycle.

The UI retains its existing limit on simultaneous submissions while a visible query awaits completion/review; independent jobs and cancellation remain supported by the API. This is still a single API-process deployment, not a distributed queue.

## API

| Endpoint | Behavior |
| --- | --- |
| `POST /api/queries` | Optional `conversation_id`; omit it to create a new conversation. Returned job includes the parent ID. |
| `GET /api/conversations?offset=0&limit=30` | Owner/current-access list, newest creation first, with query counts and `next_offset`. |
| `GET /api/conversations/{id}?offset=0&limit=30` | Conversation metadata and accessible query jobs, oldest first, with `next_offset`. |
| `POST /api/conversations/{id}/delete` | Owner-only deletion/cancellation of all member jobs. |

Page size is 1–100; offset is bounded. Mutation endpoints use existing authentication and CSRF protection. Idempotency hashes include `conversation_id`; reuse of a submission key for a different conversation is a conflict. Do not add a returned parent ID to a retry of an original request that omitted it: retry the exact original request body/key.

Restart the backend and rebuild/restart the UI to activate. No private `.env` modification is needed. See [native persistence](LANGGRAPH_PERSISTENCE.md), [restart recovery](RESTART_RECOVERY.md) and [history/security](SECURITY.md).
