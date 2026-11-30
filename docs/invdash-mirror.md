# Investor-dashboard lake mirror

`make invdash-mirror` copies a fixed set of investor-dashboard S3 lake objects onto the Mac mini. PelFi's IRA routine reads that tree locally. The sync is read-only: it lists and downloads objects, and it does not start a server. Host port **8080** stays reserved for Tilt.

The bucket name is not in this repo. Set it with `INVDASH_BUCKET` on the machine that runs the sync. Do not commit the bucket name, an account id, an ARN, or a key.

Issue [#94](https://github.com/ram290476/hybrid-cloud-dashboard/issues/94).

## What is copied

Objects are stored byte for byte under the same key they have in S3. Parquet and JSON are not decoded or rewritten.

| Prefix | Kind |
| --- | --- |
| `curated/macro_daily/` | every object under the prefix |
| `curated/release_calendar/` | every object under the prefix |
| `curated/releases/` | every object under the prefix |
| `serving/trend_metrics/` | every object under the prefix |
| `serving/dashboard.json` | that object only |

Keys that end in `/`, keys outside those prefixes, and keys that contain `..` are not written.

## Where it lands

Default directory: `/Users/ram/invdash-mirror`. Override with `INVDASH_MIRROR_DIR`.

```text
/Users/ram/invdash-mirror/
  latest.json
  current -> versions/20261130T182500Z
  versions/20261130T182500Z/
    curated/macro_daily/...
    curated/release_calendar/...
    curated/releases/...
    serving/trend_metrics/...
    serving/dashboard.json
    .mirror-index.json
```

Read data through `current/`. `latest.json` sits next to `current` so a failed run can update the status without touching the tree readers have open.

Each run syncs into `.staging`. When every object is in place it renames that directory under `versions/` and replaces the `current` symlink. Replacing a symlink is atomic on macOS, so readers never see a half-written tree. On failure `.staging` is removed, `current` still points at the previous good tree, `latest.json` gets `status` `error`, and the process exits non-zero.

A later successful run deletes version directories other than the one `current` points at. Unchanged objects are not downloaded again. An object is unchanged when its size matches the last good copy and its ETag matches. When the listing has no ETag, the size and LastModified have to match instead. A different ETag is downloaded again even if the size and timestamp are unchanged. The ETag and LastModified are kept in `.mirror-index.json` inside the version directory.

## Environment

| Variable | Default | Purpose |
| --- | --- | --- |
| `INVDASH_BUCKET` | required | Lake bucket. The script exits if this is unset. |
| `AWS_PROFILE` | `invdash-mirror-ro` | Profile used for S3 and STS. `default` and `root` are refused. `AWS_DEFAULT_PROFILE` is ignored. |
| `AWS_REGION` | `us-west-1` | Region passed to the S3 and STS clients. |
| `INVDASH_MIRROR_DIR` | `/Users/ram/invdash-mirror` | Local mirror root. |

The process drops `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_SESSION_TOKEN`, and any `AWS_ENDPOINT_URL*` variables before it builds the session, so a local emulator key or a leftover endpoint cannot override the profile.

Before the first download it calls `sts get-caller-identity`. If the ARN is the account root (`arn:…:iam::…:root`), or the call returns no ARN, the sync does not list the bucket.

## latest.json

Written on every run, including failures. `source_bucket_env` is the variable name `INVDASH_BUCKET`, not the bucket name.

```json
{
  "error": null,
  "prefixes": {
    "curated/macro_daily/": {
      "file_count": 1,
      "files": [
        {
          "key": "curated/macro_daily/2026-11-30.parquet",
          "last_modified": "2026-11-30T17:00:00Z",
          "size": 128
        }
      ],
      "newest_last_modified": "2026-11-30T17:00:00Z"
    }
  },
  "region": "us-west-1",
  "source_bucket_env": "INVDASH_BUCKET",
  "status": "ok",
  "synced_at": {
    "America/Los_Angeles": "2026-11-30T10:25:00-08:00",
    "utc": "2026-11-30T18:25:00Z"
  }
}
```

`status` is `ok` or `error`. `error` is `null` after a good run and a short message after a bad one. That message does not include the bucket name or the caller ARN. When `status` is `error`, `prefixes` describes the listing if the list call finished, and is empty otherwise. `current` is still the last good tree, so do not treat an error manifest as a description of `current`.

## IAM policy

Create a dedicated IAM user (not the account root) and attach a policy like the one below. Replace every placeholder. `s3:ListBucket` is on the bucket ARN and limited to these prefixes. `s3:GetObject` is on the object ARNs. `kms:Decrypt` is on the bucket's CMK. Do not commit the filled policy.

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "ListLakePrefixes",
      "Effect": "Allow",
      "Action": "s3:ListBucket",
      "Resource": "arn:aws:s3:::<INVDASH_BUCKET>",
      "Condition": {
        "StringLike": {
          "s3:prefix": [
            "curated/macro_daily/",
            "curated/macro_daily/*",
            "curated/release_calendar/",
            "curated/release_calendar/*",
            "curated/releases/",
            "curated/releases/*",
            "serving/trend_metrics/",
            "serving/trend_metrics/*",
            "serving/dashboard.json"
          ]
        }
      }
    },
    {
      "Sid": "GetLakeObjects",
      "Effect": "Allow",
      "Action": "s3:GetObject",
      "Resource": [
        "arn:aws:s3:::<INVDASH_BUCKET>/curated/macro_daily/*",
        "arn:aws:s3:::<INVDASH_BUCKET>/curated/release_calendar/*",
        "arn:aws:s3:::<INVDASH_BUCKET>/curated/releases/*",
        "arn:aws:s3:::<INVDASH_BUCKET>/serving/trend_metrics/*",
        "arn:aws:s3:::<INVDASH_BUCKET>/serving/dashboard.json"
      ]
    },
    {
      "Sid": "DecryptLakeKey",
      "Effect": "Allow",
      "Action": "kms:Decrypt",
      "Resource": "arn:aws:kms:<AWS_REGION>:<ACCOUNT_ID>:key/<KEY_ID>"
    }
  ]
}
```

`<AWS_REGION>` is `us-west-1` unless the bucket is somewhere else. `<ACCOUNT_ID>` and `<KEY_ID>` come from that account. They stay on the machine that owns the policy.

## Keychain and ~/.aws/config

Do this on the Mac mini before the first sync, and before loading the launchd job. The keychain items are the access key id and the secret for the IAM user above. The profile name is `invdash-mirror-ro`.

```bash
security add-generic-password -a invdash-mirror-ro -s invdash-mirror-access-key-id -w '<ACCESS_KEY_ID>' -U
security add-generic-password -a invdash-mirror-ro -s invdash-mirror-secret-access-key -w '<SECRET_ACCESS_KEY>' -U
security set-generic-password-partition-list -S apple-tool:,apple:,security: -a invdash-mirror-ro -s invdash-mirror-access-key-id
security set-generic-password-partition-list -S apple-tool:,apple:,security: -a invdash-mirror-ro -s invdash-mirror-secret-access-key
```

`set-generic-password-partition-list` lets `security` read the items from launchd without a GUI prompt. It asks for the login keychain password in the terminal. The `-w` values are the IAM keys. Do not put them in the repo, in the plist, or in the shell history file if you can avoid it (`security` can also prompt with `-w` omitted, but this form is the one to re-run when rotating a key).

`scripts/invdash-mirror-credential-process` reads those two items with `security find-generic-password` and prints the JSON document `credential_process` expects. It writes nothing else to stdout.

```bash
security find-generic-password -a invdash-mirror-ro -s invdash-mirror-access-key-id -w
security find-generic-password -a invdash-mirror-ro -s invdash-mirror-secret-access-key -w
```

Those two commands are what the credential process runs. Do not paste their output into the repo, a shell log, or chat.

Add this profile to `~/.aws/config`. The `credential_process` path has to be absolute. Change it if the clone is not at `~/src/hybrid-cloud-dashboard`.

```ini
[profile invdash-mirror-ro]
region = us-west-1
output = json
credential_process = /Users/ram/src/hybrid-cloud-dashboard/scripts/invdash-mirror-credential-process
```

Put the bucket name in a file mode `600` that is not part of the clone:

```bash
mkdir -p ~/.config
chmod 700 ~/.config
umask 077
cat > ~/.config/invdash-mirror.env <<'EOF'
INVDASH_BUCKET=<INVDASH_BUCKET>
EOF
chmod 600 ~/.config/invdash-mirror.env
```

Check the identity before trusting the job. The ARN must be the IAM user, not the account root:

```bash
aws sts get-caller-identity --profile invdash-mirror-ro
```

## Run one sync

From the clone, with the project virtualenv on `PATH` (the README's `uv` setup). `make invdash-mirror` runs `python3 scripts/invdash-mirror.py`.

```bash
set -a
. "$HOME/.config/invdash-mirror.env"
set +a
export AWS_PROFILE=invdash-mirror-ro
export AWS_REGION=us-west-1
cd "$HOME/src/hybrid-cloud-dashboard"
make invdash-mirror
```

A good run prints `invdash-mirror status=ok files=N` and writes `/Users/ram/invdash-mirror/latest.json`. Confirm the tree:

```bash
python3 -c 'import json; print(json.load(open("/Users/ram/invdash-mirror/latest.json"))["status"])'
ls /Users/ram/invdash-mirror/current/serving/dashboard.json
```

If `python3` has no boto3, run `./.venv/bin/python scripts/invdash-mirror.py` from the clone instead of `make invdash-mirror`.

## launchd

Load the job only after the Keychain items exist and a one-shot sync has exited 0. The template is `ops/launchd/com.vellamsetti.invdash-mirror.plist`. It does not contain the bucket name. The command sources `~/.config/invdash-mirror.env`, then runs the sync every 1800 seconds. Logs go to `/Users/ram/Library/Logs/invdash-mirror.log` (`~/Library/Logs/invdash-mirror.log`). The clone path inside the plist is `$HOME/src/hybrid-cloud-dashboard`, the same path `com.ram.hcd-sync` uses. It prefers `.venv/bin/python` and falls back to `python3`.

`RunAtLoad` is false, so bootstrap does not sync until the first 30 minute interval. Run `make invdash-mirror` once by hand before enabling the job.

```bash
mkdir -p "$HOME/Library/Logs" "$HOME/Library/LaunchAgents"
cp "$HOME/src/hybrid-cloud-dashboard/ops/launchd/com.vellamsetti.invdash-mirror.plist" \
  "$HOME/Library/LaunchAgents/com.vellamsetti.invdash-mirror.plist"
launchctl bootstrap gui/$(id -u) "$HOME/Library/LaunchAgents/com.vellamsetti.invdash-mirror.plist"
launchctl print gui/$(id -u)/com.vellamsetti.invdash-mirror
```

If bootstrap reports that the service is disabled:

```bash
launchctl enable gui/$(id -u)/com.vellamsetti.invdash-mirror
launchctl bootstrap gui/$(id -u) "$HOME/Library/LaunchAgents/com.vellamsetti.invdash-mirror.plist"
```

Unload:

```bash
launchctl bootout gui/$(id -u)/com.vellamsetti.invdash-mirror
```

After a plist edit, bootout and bootstrap again. `launchctl bootstrap` fails if the label is already loaded.

## Failure

A failed run leaves the last good `current` tree, sets `status` to `error` in `latest.json`, and exits non-zero. The log file gets the same `invdash-mirror status=error` line. Fix the cause (missing `INVDASH_BUCKET`, expired or root credentials, denied prefix) and run `make invdash-mirror` again. The next success replaces `current`.
