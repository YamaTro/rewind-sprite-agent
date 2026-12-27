# Rewind

Rewind is a small coding agent for a Fly.io Sprite. It checkpoints its workspace, tries a patch, runs tests, and writes a failure journal to a GitHub issue before restoring. On wake it reads that journal and uses the lesson to choose a different patch.

The demo converts contest deadlines to UTC. The seeded function replaces the timezone label and loses the offset. Adding nine hours fixes the example at −09:00, but moves a deadline already in UTC and mishandles +05:30. The retry uses `datetime.astimezone(timezone.utc)`.

## Run locally

Use Python 3.9 or newer on Linux or macOS. The app uses only the Python standard library.

```sh
python3 -B -m unittest discover -s app/tests -v
python3 -B app/rewind.py
```

Open http://localhost:8080 and select **Run the demo**. The server listens on all interfaces. Set `PORT` to change the port. The default labels are **MOCK** and **LOCAL-SIM**.

```sh
curl -fsS http://localhost:8080/healthz
curl -fsS -X POST http://localhost:8080/run
curl -fsS http://localhost:8080/status
```

The empty POST starts the run asynchronously and returns 202. A concurrent request returns 409. A request during cooldown or after the daily limit returns 429. Read `/status` again for the final replay. `/healthz` reports the service mode and phase.

The bundled tests intentionally fail against the seed. The passing suite in `app/tests` runs those tests on temporary copies of each patch and checks the expected results. After a successful demo you can rerun the four tests on the repaired copy.

```sh
cd app/.rewind/workspace/repo
python3 -B -m unittest -v test_deadline
```

## How the rewind works

```text
IDLE → PLANNED → CHECKPOINTED → APPLIED → TESTED → DONE
                                            ↓ failure
                                      JOURNALED → RESTORING
                                                       ↓
                                      PLANNED on restored disk
                                                       ↓
                                      Read journal → RETRY → PLANNED
```

- `app/rewind.py` runs one worker behind a process lock and a filesystem lock. The run ID, cooldown, plan, checkpoint marker and call count go to disk before each checkpoint. The agent writes state through an atomic replacement.
- `app/demo_repo` holds the seed. Each new run copies it into a private working directory. Only the working copy of `deadline.py` receives a patch.
- The local adapter copies the workspace into a snapshot directory. If a crash leaves `workspace/` missing, startup renames `restored/` back into place or falls back to `failed/`. The fake GitHub gateway keeps its issue comments outside the snapshot.
- In live mode the service uses `sprite-env checkpoints create`, `list` and `restore` when available. The checkpoint captures the `PLANNED` state before the patch. Restore rewinds the disk to that plan. On restart the worker reads the matching GitHub comment, checks the recovered source against the seed and retries.
- `app/index.html` polls the agent and draws the timeline. The replay includes checkpoint IDs, patch diffs, test output, the failure lesson and the restored state. It persists across reloads and restarts.

The default data directory is `app/.rewind`. Set `REWIND_DATA` to a dedicated writable directory for each deployment. Keep the entire directory outside any published source archive.

For Sprite restore, **`REWIND_DATA` must be on the checkpointed disk and the service must restart after restore**. Verify both on the live Sprite. Check that the restarted worker resumes the same run from `PLANNED`, recovers the failed test output from GitHub and finishes the second attempt. The local suite simulates this sequence with a fake `sprite-env` and an external issue store.

## Connectors and configuration

Set `REWIND_MODE=live` and `REWIND_ISSUE=owner/repo/7` for a dedicated public demo issue. Configure GitHub OAuth through the Fly dashboard. Before posting a failure, the agent checks the issue comments for the same run and attempt. It validates and reuses a matching journal after an interrupted write. Each failure record includes the checkpoint, marker, diff, test output and lesson.

The gateway uses the first reachable list endpoint, starting with `http://sprite.internal/v1/gateway/list` for Sprites 2 and then `https://api.sprites.dev/v1/gateway/list` for Sprites 1. Set `REWIND_GATEWAY_BASE` to override the base. Use `REWIND_GITHUB_CONN` and `REWIND_OPENROUTER_CONN` to select connection IDs when multiple connections exist. A single matching connection can be discovered automatically. The client uses the listed gateway URL when available. With an explicit base and both IDs it uses `base/connection-id` directly.

The demo uses built-in strategies with zero model calls by default, including in LIVE mode. Only `REWIND_PUBLIC_MODEL=1` enables public model calls when an OpenRouter connector is available. Set `REWIND_MODEL` to select a model. The default is `openai/gpt-4o-mini`.

The connector receives a bounded strategy prompt and the recovered lesson. Set `REWIND_OPENROUTER_PATH` to the POST path under the connector URL. It defaults to `/v1/chat/completions`. Verify the path against the live connector contract before enabling model calls. The demo accepts only strategy choices consistent with the seeded experiment. The first plan tries a fixed shift. The recovered lesson selects offset-aware conversion, with explicit offset subtraction available for a third attempt.

## Security

Use a disposable Sprite dedicated to Rewind. A real checkpoint restore rewinds the entire writable filesystem and restarts services. The agent checks the recorded checkpoint and its marker under the run lock before restoring. It requires confirmation of the external journal write first.

Grant only this Sprite access to the demo connectors. Restrict GitHub to the demo issue and its comments and OpenRouter to chat completions. The gateway supplies credentials. The app sends no Authorization header. Its environment scan counts key-like variable names and shows only the count. This is a limited check of names.

The public routes accept a single fixed task. The issue contents and model responses cannot supply code, filenames, commands or arbitrary URLs. The UI renders journal details as text. The server limits runs to three attempts, one model call per attempt, three calls per run and 64 output tokens per call. Live connector errors stop the run with an error indicator.

- `REWIND_RUNS_PER_DAY` sets the shared public run limit per data directory. It defaults to 12 admissions per UTC day. The agent saves the count in `workspace/state.json` before checkpointing. Failed runs count once. Retries and resumes reuse the admission. Restoring an older disk image can roll the count back to the value in that image.
- `REWIND_COOLDOWN` sets the minimum seconds between admissions. MOCK defaults to 120 seconds and allows zero. LIVE enforces at least 900 seconds. When the daily budget runs out, `/status` reports the wait until the later of UTC midnight and the cooldown expiry.

## Deploy on a Sprite

Use a persistent Sprites 2 environment and a supervised HTTP service on port 8080. Configure the dedicated issue and connector grants before startup. See [BUILD_REPORT.md](BUILD_REPORT.md) for the exact commands and private verification sequence.

## One-minute demo

1. Show the issue number, gateway mode, checkpoint adapter and key scan. Start the run.
2. Expand the first patch. The nine-hour shift fixes the western deadline and breaks the UTC and half-hour cases.
3. Show the failed assertions and the journal lesson. In live mode, open the issue comment and point out the matching checkpoint ID.
4. Show the restore and the second patch. Expand the four passing tests.
5. Reload the page to show the persisted replay and the cooldown. In mock mode, point out the zero model calls.

[Fly connector discovery](https://docs.fly.io/sprites/sprites-2/connectors) · [Checkpoint lifecycle](https://docs.fly.io/sprites/concepts/checkpoints) · [HTTP services](https://docs.fly.io/sprites/concepts/services)
