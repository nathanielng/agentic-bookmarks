# Cloud access — serverless, Mac stays the master

*12 Dec 2026 · Phases 1–4 built, nothing deployed; phase 5 not yet. Extends PLAN05 §9 (storage, backup and sync).*

## 1. Goal

Read and triage the library from any browser, behind a Cognito login, deployed by CodePipeline, for under about
US$1 a month.

**Non-goals (first version):** multiple users; running without the Mac; imports, duplicate merges, AI review and
category management from the cloud.

## 2. Decisions

| Topic | Decision | Why |
|---|---|---|
| Master copy | The Mac's SQLite database | Tab scans, page fetching, CLI and MCP keep working unchanged |
| Compute | One Lambda (Python 3.13 zip package, arm64) behind an API Gateway HTTP API | No idle cost; HTTPS address without a domain; no image to build or store |
| Login | Cognito managed login, checked in the app | No ALB |
| Categories | Not part of the proof of concept: existing categories are synced and can be changed by hand | Keeps the first version small. `BMK_SYNC_CATEGORIZE=true` turns on categorising in `bmk sync` |
| Sync | Snapshots go up, operations come down, through S3 | Each S3 prefix has one writer, so no file is ever overwritten by both sides |

Rejected: ALB + EC2 (about US$45–50 a month); copying the database file both ways (the later copy silently
discards the other side's changes).

## 3. Architecture

```
Mac (master)                        S3 (private, versioned)             AWS
  scan, fetch, dedupe
  publish  ───────────────────────> snapshots/library.db.gz ──────────> Lambda (copy in /tmp) <── API Gateway <── browser
  apply    <─────────────────────── ops/        <────────────────────── Lambda                                (Cognito login)

GitHub push ─> CodePipeline ─> CodeBuild (test, package, deploy CloudFormation)
```

## 4. Sync protocol

### 4.1 Mac: `bmk sync`

Replaces `bmk ingest cloudtabs` in the launchd agent. In this order:

1. Download operations not yet applied, and apply them through `Library`, oldest first.
2. Scan iCloud Tabs, fetch pages, look for duplicates (as now). Operations go first so that a Keep or Star made in
   the cloud protects a bookmark from closed-tab auto-trash.
3. Categorise new bookmarks only if `BMK_SYNC_CATEGORIZE=true` (off for the proof of concept).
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
- A failed operation is recorded with its error and shown in the cloud's Health panel; it does not block the rest.
- Bookmarks added in the cloud are numbered from 1,000,000,000, so a temporary ID never names a different bookmark
  once the Mac's snapshot arrives.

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

### Phase 2 — cloud mode of the web app (built 12 Dec 2026)
- `BMK_MODE=cloud` (`bmk/cloud.py`): a copy of the snapshot in a temporary folder; changes are sent as operations.
- Only the routes listed in `api.CLOUD_ROUTES` answer. No full backup: it can exceed Lambda's 6 MB response limit.
- `BMK_TOKEN` (one write token for every instance) and `BMK_ALLOWED_HOSTS`.
- No background worker, page fetching, launchd log, server clipboard, imports, merges or AI. Health shows the
  snapshot's age, changes waiting for the Mac and failed changes.
- `tldextract` already uses its bundled list, so a read-only filesystem is fine.
- Tried on the Mac with a folder store; with 765 bookmarks the snapshot is 5.4 MB and the first request takes 0.1 s
  (plus the S3 download on Lambda).

### Phase 3 — login (built 12 Dec 2026; not yet tried against a real user pool)
- `bmk/auth.py`: authorization code flow with PKCE (public app client, so no client secret).
- The session is the ID token in a `__Host-` cookie (`HttpOnly`, `Secure`, `SameSite=Lax`), checked on every
  request: signature, issuer, audience, expiry, and the one permitted user (`BMK_AUTH_USER`). No server-side
  session or signing secret. Signing out removes the cookie; a copied token would work until it expires.
- Deny by default for every path, static files included; `/auth/*` is the only exception.
- On an expired session, the UI reloads to sign in again.
- `BMK_AUTH=off` is for trying cloud mode on the Mac, and then only localhost is accepted.

### Phase 4 — infrastructure and pipeline (written 12 Dec 2026; not deployed)
Deploy steps are in `infra/README.md`.
- `infra/pipeline.yaml`, deployed by hand: data bucket (public access blocked, encrypted, versioned), HTTP API with
  throttling, user pool (no self sign-up, authenticator app required, one user), pipeline, and the policy for the
  Mac's credentials. A push cannot change any of these.
- `infra/app.yaml`, deployed by each push: the Lambda, its role and log group, and the API route. The pipeline may
  only give that role permissions inside a fixed boundary (read snapshots, read and write operations).
- `infra/package.sh` and `requirements.lock` (pinned, with hashes); `infra/smoke.py` starts the package and checks
  that signed-out requests are refused. CodeBuild runs the cloud tests and this before deploying.
- The write token is made by the first build and kept in Parameter Store.
- Anyone who can push to `main` can still read the library (they control the Lambda's code): keep two-factor
  authentication on the GitHub account.
- The Mac needs a long-lived key for an IAM user; IAM Roles Anywhere would avoid that at the cost of more setup.

### Phase 5 — check (about 0.5 day)
- Signed out, every path returns a redirect or 401 and no data.
- Change on the phone, sync, confirm on the Mac; change on the Mac, confirm in the cloud.
- Sleep the Mac, triage in the cloud, wake it: nothing is lost.
- Restore the database from a snapshot version.

## 6. Cost (one user, estimates)

| Item | US$ per month |
|---|---|
| Cognito, Lambda | 0 (free tiers) |
| S3 | 0.05–0.30 |
| API Gateway | under 0.05 |
| Pipeline, build, logs | under 0.50 |
| **Total** | **under 1** |

Prices were not checked against the AWS price list for a Region; confirm with the AWS Pricing Calculator.

## 7. Limits to accept

- New tabs and page previews appear only after the Mac has synced (every 30 minutes when awake).
- A URL added in the cloud has no preview until then. New bookmarks have no category.
- The first request after a quiet period is slower while the Lambda downloads the snapshot.

## 8. Later

- Approve or reject AI proposals from the cloud (another operation type).
- A "sync now" wake-up so cloud changes reach the Mac sooner.
