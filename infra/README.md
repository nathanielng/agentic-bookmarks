# Deploying the cloud version

Reads and triage from any browser, behind a Cognito sign-in. Design: [planning/PLAN06_CLOUD.md](../planning/PLAN06_CLOUD.md).
The Mac stays the master; the cloud holds a copy of the library.

First deployed on 12 Dec 2026; the first build passed.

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
Cognito emails you a temporary password. Sending it again is in the main README.

## 3. Sign in and connect the Mac

Follow [Using the cloud version](../README.md#using-the-cloud-version) in the main README. Then check: a private
window shows only the sign-in page, and a change made on your phone appears on the Mac after `bmk sync`.

## Later

- **Updates:** push to `main`, wait for the pipeline, then update the Mac's copy. Changes to `pipeline.yaml`
  need step 2 again.
- **Lost authenticator:** reset the user in the Cognito console.
- **Removing it:** delete the `bmk` stack, then `bmk-pipeline` (empty its artifact bucket first). The data bucket
  is kept on purpose; delete it by hand.
