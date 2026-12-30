# The telemetry flush: design

2026-12-29. Item 5 of the correctness round, third of four. Grill issue 18.
Written before the code.

## The problem

`telemetry/writer.py:271` drops a batch when a write fails. One failed
upload to GCS loses up to five seconds of events, text and gaps, and the
only trace is a log line. The gap backlog is the second thing Understory
sells and it rides on that write.

The comment gives the reason: a broken sink must not grow the buffer
without bound. That is a real constraint and the fix keeps it.

## The change

**Keep a failed batch and try it again.** A batch that fails to write goes
on a retry list with the object name it was given. The next flush tries the
retry list first, oldest first, then writes new rows. After a failure for a
family the rest of that family's batches wait for the next flush, so a sink
that is down gets one attempt per interval.

**Bound what is kept.** Each family keeps at most `max_retained` rows
awaiting retry (default 20 batches' worth, 10,000 rows). Past that the
oldest batch is dropped, counted in `writer.dropped`, and logged with the
count. Memory stays bounded and the loss is the oldest data, after minutes
of failure and not after one.

**A retry cannot write a batch twice.** The retry uses the same object
name. Locally the rename replaces the file. On GCS the upload carries
`if_generation_match=0`, and a precondition failure means the first attempt
landed after all, which counts as written. The log identity still needs
`objectCreator` and nothing else.

**One flush at a time.** `flush()` on a caller's thread and the background
thread could both take the retry list. A flush lock makes them take turns.

`close()` makes one last attempt at everything and logs what it could not
write.

## What it does not do

- **It does not survive the process.** Rows in memory are lost if the
  process is killed without a clean shutdown. Spooling to disk does not help
  on Cloud Run, where the disk is memory. The fix for that is a deployment
  setting (CPU always allocated, a minimum of one instance, and the default
  SIGTERM grace period so `close()` runs). That belongs in the hosting notes
  and is listed there.
- **It does not move the flush off the daemon thread.** With CPU throttled
  between requests the thread stalls and rows wait for the next request.
  They are not lost by that alone.
- **No change to the Parquet schema or file layout.**

## Tests

A sink that fails twice then recovers writes every row once, under the
first attempt's name. A sink that stays down keeps at most `max_retained`
rows and counts the rest as dropped. New rows are still written to a
healthy family while another family's sink is down. A GCS precondition
failure on retry counts as written. `close()` with a dead sink returns,
logs, and does not raise. Two threads flushing at once do not write a
retried batch twice.

## As built

`src/understory/telemetry/writer.py`: `_Batch`, the retry list, `_bounded`,
`retained` and `dropped`. The GCS upload is create-only. Tests in
`tests/test_telemetry.py` under "A write that fails is kept and tried again".

| case | before | after |
|---|---|---|
| sink fails twice, then recovers | 2 batches lost | every row written once, oldest first, under the first names |
| sink down for four flushes, `max_retained=5` | every batch lost | 4 newest rows kept, 4 counted in `dropped` |
| events sink down, gaps sink healthy | events lost, gaps written | events kept, gaps written |
| write lands and then raises | (not retried) | retry replaces the same file, one copy |

Tests 364 to 370, 1 skipped. Deterministic evals unchanged on all nine sets.

Not tested against real GCS. The create-only upload is checked with a fake
client that raises a 412; the real precondition behaviour is documented by
Google and worth one manual check on the first deploy.

The hosting sentence is in section 7 of the design doc.
