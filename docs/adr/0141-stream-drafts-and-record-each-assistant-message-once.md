# Stream drafts and record each assistant message once

Each chunk used to cost a permanent event and a position in the thread. The same answer could take thousands of rows depending on how the provider streamed it. Rewriting those rows would break existing resume cursors and the history guarantee in [ADR 0116](0116-an-instance-keeps-its-transcript-store-in-sqlite.md).

## Decision

Keep old events and sequence numbers. Readers understand both historical deltas and new messages. For each assistant message with text, including text before a tool call, append one `message.completed` event with the message ID, text and status. Keep `model.completed` for accounting, including model calls that produce no visible message.

The new contract sends unnumbered stream updates keyed by message ID. Only durable events advance `after_sequence`. Capture replay, the current draft and the live subscription together so a reconnect loses or repeats no text. The terminal event replaces the draft. Clients that speak an incompatible contract get an upgrade instruction.

On interruption or provider failure, preserve any text received with status `interrupted` or `failed`. Show it in the transcript and exclude it from future model context and memory extraction. A process crash can lose the unfinished draft. Recovering each word after a crash would require persisting drafts as they arrive.
