# Deploying the cloud version

Reads and triage from any browser, behind a Cognito sign-in. Design: [planning/PLAN06_CLOUD.md](../planning/PLAN06_CLOUD.md).
The Mac stays the master; the cloud holds a copy of the library.

**Not yet deployed anywhere**, so expect to fix an IAM permission or two on the first run.

| File | What | Deployed |
|---|---|---|
| `pipeline.yaml` | data bucket, sign-in, API address, pipeline | by hand |
| `app.yaml` | the Lambda function and its route | by the pipeline on each push |
| `buildspec.yml`, `package.sh`, `smoke.py`, `requirements.*` | what the build runs | |

## 1. Before you start

- The code must be on GitHub: push `main`. The pipeline deploys only what is there.
- A CodeConnections connection to GitHub with status *Available* (Developer Tools → Settings → Connections);
  an existing one that can read this repository will do.
- Pick a Region and use it throughout. The examples use `ap-southeast-1`.

## 2. Create the pipeline stack

```bash
aws cloudformation deploy --region ap-southeast-1 --stack-name bmk-pipeline \
  --template-file infra/pipeline.yaml --capabilities CAPABILITY_IAM \
  --parameter-overrides GitHubConnectionArn=<connection ARN> UserEmail=<your email>

aws cloudformation describe-stacks --region ap-southeast-1 --stack-name bmk-pipeline \
  --query "Stacks[0].Outputs" --output table
```

The pipeline starts by itself and creates the app stack, `bmk`. `AppUrl` answers "Not Found" until it has finished.
Cognito emails you a temporary password.

## 3. Give the Mac access to the bucket

Create an IAM user that can do only what `bmk sync` needs, using the `MacSyncPolicyArn` output:

```bash
aws iam create-user --user-name bmk-mac
aws iam attach-user-policy --user-name bmk-mac --policy-arn <MacSyncPolicyArn>
aws iam create-access-key --user-name bmk-mac      # shown once
aws configure --profile bmk-sync                   # paste it here, with your Region
```

## 4. Point the Mac at it

```bash
export BMK_SYNC_BUCKET=<DataBucketName> BMK_SYNC_PROFILE=bmk-sync BMK_SYNC_REGION=ap-southeast-1
~/.local/share/bmk/venv/bin/bmk export -o ~/bmk-backup.json   # the new version upgrades the database
scripts/install-stable.sh                                     # the background job now runs `bmk sync`
~/.local/share/bmk/venv/bin/bmk sync                          # publish the first snapshot
```

## 5. Sign in and check

Open `AppUrl`, sign in with the temporary password, set a new one and add the code to an authenticator app.
Then: a private window shows only the sign-in page; a change made on your phone appears on the Mac after
`bmk sync`.

## Later

- **Updates:** push to `main`, wait for the pipeline, then update the Mac's copy. Changes to `pipeline.yaml`
  need step 2 again.
- **Lost authenticator:** reset the user in the Cognito console.
- **Removing it:** delete the `bmk` stack, then `bmk-pipeline` (empty its artifact bucket first). The data bucket
  is kept on purpose; delete it by hand.
