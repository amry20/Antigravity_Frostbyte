# Codex Prompt Inspector Strip verification and benchmark

The local MCP fixture advertises `fb_batch_search`, changes its policy, and
calls the remembered name and its FrostByte alias. Both calls return a
tool error. The execution counter stays at zero. The HTTP, WebSocket, and
Codex hook fixtures use synthetic payloads and do not require an account.

## Compare continuity across threads

1. Use the same repository revision, model, tool catalog, workspace rules,
   proxy settings, and continuation prompt for each run. Choose a task with a
   reproducible completion check. Prepare the same initial state independently
   for each run and vary the run order across repetitions.
2. Continue the existing thread in condition A. Start a fresh thread with the
   same checkpoint in condition B and with that checkpoint plus evidence in
   condition C. Prepare the checkpoint and evidence before measurements. Keep
   the checkpoint wording identical in B and C.
3. Use evidence with verified behavior, relevant paths and symbols, completed
   checks, and the open issue. Use repository-relative paths and synthetic
   examples. Exclude credentials, account details, thread IDs, and raw prompts,
   tool output, and logs from shared evidence.
4. Establish the measurement boundary at the continuation prompt. Record each
   included turn through the completion check, plus the completion result.
   Record setup and checkpoint-generation costs separately if they are measured.
5. Collect both the local Codex rollout and its corresponding proxy usage log.
   Run the report below locally. Record the number of selected turns, input
   tokens, cached input tokens, matched request bytes, and matched wire request
   bytes as separate columns. For a rollout that includes setup, sum the
   selected entries in `turns` and use a limit that covers the rollout.

```powershell
python -m frostbyte codex-report --rollout <rollout.jsonl> --mitm-dir <mitm-dir> --limit 1000 --json
```

Share only condition labels, completion results, and numeric measurements.
Record response-match and byte-pair coverage. Count missing byte pairs as
missing data. Use runs with equivalent completion results and comparable
coverage when comparing medians.

| Condition | Repetition | Completion | Turns | Input tokens | Cached input tokens | Request bytes | Wire request bytes | Matched responses / responses | Byte pairs / responses |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| A, existing thread | | | | | | | | | |
| B, checkpoint | | | | | | | | | |
| C, checkpoint and evidence | | | | | | | | | |

Compare each median independently. For the proposed 30% input-token
reduction target, compute `1 - median(C input tokens) / median(A input tokens)`
when the baseline is positive. No live reduction has been measured.
