# Cloud access — serverless, Mac stays the master

*12 Dec 2026 · Phase 1 built; phases 2–5 not yet. Extends PLAN05 §9 (storage, backup and sync).*

## 1. Goal

Read and triage the library from any browser, behind a Cognito login, deployed by CodePipeline, for under about
US$1 a month.

**Non-goals (first version):** multiple users; running without the Mac; imports, duplicate merges, AI review and
category management from the cloud.

## 2. Decisions

| Topic | Decision | Why |
|---|---|---|
| Master copy | The Mac's SQLite database | Tab scans, page fetching, CLI and MCP keep working unchanged |
| Compute | One Lambda (container image, arm64) behind an API Gateway HTTP API | No idle cost; HTTPS address without a domain |
| Login | Cognito managed login, checked in the app | No ALB |
| Categories | Qwen3 32B on Bedrock, called from the Mac (`BMK_CATEGORIZER=bedrock`); the local model stays the default | Sold by AWS rather than through Marketplace, so credits should apply. Confidence is uncalibrated, so auto-approve starts off; bookmark text is sent to Bedrock |
| Sync | Snapshots go up, operations come down, through S3 | Each S3 prefix has one writer, so no file is ever overwritten by both sides |

Rejected: ALB + EC2 (about US$45–50 a month); copying the database file both ways (the later copy silently
discards the other side's changes).

## 3. Architecture

```
Mac (master)                        S3 (private, versioned)             AWS
  scan, fetch, dedupe, categorise
  publish  ───────────────────────> snapshots/library.db.gz ──────────> Lambda (copy in /tmp) <── API Gateway <── browser
  apply    <─────────────────────── ops/        <────────────────────── Lambda                                (Cognito login)

GitHub push ─> CodePipeline ─> CodeBuild (test, build image, push to ECR, deploy CloudFormation)
```

## 4. Sync protocol

### 4.1 Mac: `bmk sync`

Replaces `bmk ingest cloudtabs` in the launchd agent. In this order:

1. Download operations not yet applied, and apply them through `Library`, oldest first.
2. Scan iCloud Tabs, fetch pages, look for duplicates (as now). Operations go first so that a Keep or Star made in
   the cloud protects a bookmark from closed-tab auto-trash.
3. Categorise new bookmarks, only if there are any, so the model is not loaded for nothing.
4. Publish a snapshot if anything changed, or a day has passed: take a consistent copy with SQLite's backup API,
   strip the copy (§4.3), compress, and upload it as `snapshots/library.db.gz`. Bucket versioning keeps earlier ones.

The snapshot carries its own schema version and the `applied_ops` table, so no separate manifest is needed.

### 4.2 Cloud: operations

The Lambda never uploads the database. For each change it writes one object,
`ops/<UTC time>-<uuid>.json`, then applies it to its own copy. On each request it checks the snapshot's ETag and the
`ops/` list, loads a newer snapshot if there is one, and replays operations not in its `applied_ops` table.

| Operation | Carries |
|---|---|
| edit (title, remarks, category, status, starred) | bookmark ID, canonical URL, new values |
| trash, restore | bookmark ID, canonical URL |
| add | URL, title, remarks, time of the click |

Replay rules (shared code, used by both sides):

- Find the bookmark by ID and check the canonical URL; if they differ, look it up by URL and follow merges.
- Applying an operation twice must do nothing the second time. Record applied IDs in a new `applied_ops` table.
- If `bookmark_events` shows a later edit of the same field on the Mac, skip the operation.
- Keep or Star also restores a bookmark that closed-tab auto-trash removed in the meantime.
- Edits lock fields, as user edits do now (`actor="cloud"`).
- An added URL has a temporary ID in the cloud until the Mac publishes. Later operations find it by URL.
- A bulk action is one operation per bookmark.
- A failed operation is recorded with its error and shown in the Health panel; it does not block the rest.

### 4.3 What the published copy leaves out

The scan log (`import_items`) is about 53 of the database's 72 MB and grows with every scan. In the **copy only**,
keep the rows of the last 20 runs and every `suppressed_resaved` row (the "Deleted but saved again" list needs
them), then `VACUUM`. The Mac's library keeps everything.

### 4.4 Versions

The Lambda migrates an older snapshot in `/tmp`. If a snapshot is newer than the code, it shows "cloud needs
deploying" and accepts no changes. So push and let the pipeline finish before updating the Mac's installed copy.

## 5. Work

Effort is a rough estimate for agent-assisted work.

### Phase 0 — prerequisite
- Commit the current uncommitted work (includes migration 010). The pipeline deploys only what is on GitHub.

### Phase 1 — sync on the Mac (built 12 Dec 2026; not yet tried against real S3 or Bedrock)
- Migration 011: `applied_ops`; a record of when each bookmark was last classified.
- **Fix repeat classification:** `ai/categorize.candidates` excludes only proposals still open, so bookmarks that
  fit no category, or whose proposal was rejected, would be classified again on every sync.
- New `bmk/sync/`: operations, replay, snapshot, S3 client (boto3 in a `[sync]` extra).
- `bmk sync`; update `launchd.py`, `bmk doctor`, and the settings `BMK_SYNC_BUCKET`, `BMK_SYNC_PROFILE` and `BMK_SYNC_REGION`
  (the launchd agent passes through `BMK_*` only).
- **Also fixed:** a run that proposed nothing was marked failed when auto-approve was on.
- Tests with a folder store: replay twice, out-of-date IDs, merge, auto-trash against Keep, edits on both sides.

### Phase 2 — cloud mode of the web app (about 1 day)
- `BMK_MODE=cloud`: writes go through operations; routes outside §4.2 are refused, not just hidden in the UI.
- Allowed hosts from configuration (`api.py` allows only localhost now).
- One write token shared by all Lambda instances; `load_token` now creates one per machine.
- Turn off the background worker, doctor, launchd log, server clipboard, imports and AI jobs.
- Leave full export off: the JSON backup can exceed Lambda's 6 MB response limit.
- Check that `tldextract` works with a read-only filesystem (cache in `/tmp` or use its bundled list).
- UI: show when the snapshot was published, and how many changes wait for the Mac.

### Phase 3 — login (about 1 day)
- User pool: **self-sign-up off**, TOTP MFA required, one user.
- Authorization code flow with PKCE; session cookie `HttpOnly`, `Secure`, `SameSite=Lax`.
- Deny by default for every path, static files included. Verify token signature, issuer, audience and expiry,
  and accept only the configured user.
- On an expired session, the UI reloads to sign in again.
- Tests for each way in: no cookie, expired, wrong issuer, wrong user.

### Phase 4 — infrastructure and pipeline (about 1 day)
- `infra/app.yaml`: bucket (public access blocked, encrypted, versioned, old versions expire), Lambda, HTTP API
  with throttling, Cognito, log retention.
- `infra/pipeline.yaml`: adapted from the sg-transport pipeline (GitHub connection, scoped CloudFormation role),
  adding tests, an image build and ECR. Anyone who can push to `main` can then read the library: keep two-factor
  authentication on the GitHub account.
- Lambda role: read `snapshots/`; read and write `ops/`.
- Mac credentials: an IAM user limited to write `snapshots/` and read `ops/`, and to call the one Bedrock model. An unattended job
  needs a long-lived key; IAM Roles Anywhere avoids that at the cost of more setup.

### Phase 5 — check (about 0.5 day)
- Signed out, every path returns a redirect or 401 and no data.
- Change on the phone, sync, confirm on the Mac; change on the Mac, confirm in the cloud.
- Sleep the Mac, triage in the cloud, wake it: nothing is lost.
- Restore the database from a snapshot version.

## 6. Cost (one user, estimates)

| Item | US$ per month |
|---|---|
| Cognito, Lambda | 0 (free tiers) |
| Bedrock (categories) | under 0.10 |
| S3 | 0.05–0.30 |
| API Gateway | under 0.05 |
| Pipeline, build, image storage, logs | under 0.50 |
| **Total** | **under 1** |

Prices were not checked against the AWS price list for a Region; confirm with the AWS Pricing Calculator.

## 7. Limits to accept

- New tabs, page previews and categories appear only after the Mac has synced (every 30 minutes when awake).
- A URL added in the cloud has no preview or category until then.
- The first request after a quiet period is slower while the Lambda downloads the snapshot.

## 8. Later

- Approve or reject AI proposals from the cloud (another operation type).
- A "sync now" wake-up so cloud changes reach the Mac sooner.
