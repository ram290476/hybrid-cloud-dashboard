"""invdash-mirror manifest, atomic swap, failure path, and root refusal.

Account ids in this file are the all-zero placeholder, not a real account.
"""

import importlib.util
import json
import os
import plistlib
import re
from datetime import datetime, timezone
from pathlib import Path

import pytest

ROOT_ARN = "arn:aws:iam::000000000000:root"
USER_ARN = "arn:aws:iam::000000000000:user/invdash-mirror-ro"
ROLE_ARN = "arn:aws:iam::000000000000:role/invdash-mirror-ro"
T0 = datetime(2026, 11, 30, 18, 25, tzinfo=timezone.utc)
EARLY = datetime(2026, 11, 30, 17, 0, tzinfo=timezone.utc)
LATER = datetime(2026, 11, 30, 17, 30, tzinfo=timezone.utc)


def _load():
    path = Path(__file__).with_name("invdash-mirror.py")
    spec = importlib.util.spec_from_file_location("invdash_mirror", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


mirror = _load()


class FakeSTS:
    def __init__(self, arn):
        self.arn = arn
        self.calls = 0

    def get_caller_identity(self):
        self.calls += 1
        return {"Arn": self.arn, "Account": "000000000000", "UserId": "AIDAEXAMPLE"}


class FakeS3:
    def __init__(self, objects):
        self.objects = objects
        self.downloads = []
        self.lists = 0
        self.fail_keys = set()

    def get_paginator(self, name):
        assert name == "list_objects_v2"
        return self

    def paginate(self, Bucket, Prefix, **kwargs):
        self.lists += 1
        matched = []
        for key in sorted(self.objects):
            if key.startswith(Prefix):
                meta = self.objects[key]
                matched.append({
                    "Key": key,
                    "Size": meta["size"],
                    "ETag": meta["etag"],
                    "LastModified": meta["last_modified"],
                })
        mid = max(1, len(matched) // 2) if matched else 0
        if len(matched) > 1:
            yield {"Contents": matched[:mid], "IsTruncated": True}
            yield {"Contents": matched[mid:], "IsTruncated": False}
        else:
            yield {"Contents": matched, "IsTruncated": False}

    def download_file(self, bucket, key, filename, **kwargs):
        self.downloads.append(key)
        path = Path(filename)
        if key in self.fail_keys:
            path.write_bytes(b"partial")
            raise RuntimeError("download failed")
        path.write_bytes(self.objects[key]["body"])

    def put_object(self, **kwargs):
        raise AssertionError("put_object on the source")


def _obj(body, etag, when, quoted=True):
    token = f'"{etag}"' if quoted else etag
    return {"body": body, "size": len(body), "etag": token, "last_modified": when}


def _sample():
    return {
        "curated/macro_daily/2026-11-30.parquet": _obj(b"PAR1macro", "etag-macro", EARLY),
        "curated/release_calendar/2026.json": _obj(b'{"cal":1}', "etag-cal", EARLY),
        "curated/releases/2026-11-30.json": _obj(b'{"rel":1}', "etag-rel", LATER),
        "serving/trend_metrics/a.json": _obj(b'{"trend":1}', "etag-trend", EARLY),
        "serving/dashboard.json": _obj(b'{"dashboard":1}', "etag-dash", LATER),
        "serving/dashboard.json.bak": _obj(b"nope", "etag-bak", LATER),
        "curated/other/skip.parquet": _obj(b"PAR1skip", "etag-skip", LATER),
        "raw/secret.parquet": _obj(b"PAR1raw", "etag-raw", LATER),
    }


def _cfg(tmp_path, bucket="example-lake"):
    return mirror.Settings(
        bucket=bucket,
        region="us-west-1",
        profile="invdash-mirror-ro",
        mirror_dir=tmp_path,
    )


def _latest(tmp_path):
    return json.loads((tmp_path / "latest.json").read_text())


def test_manifest_lists_every_prefix_and_skips_other_keys(tmp_path):
    s3 = FakeS3(_sample())
    manifest = mirror.run_sync(_cfg(tmp_path), s3, FakeSTS(USER_ARN), now=T0)
    written = _latest(tmp_path)
    assert manifest == written
    assert written["status"] == "ok"
    assert written["error"] is None
    assert written["region"] == "us-west-1"
    assert written["source_bucket_env"] == "INVDASH_BUCKET"
    assert written["synced_at"]["utc"] == "2026-11-30T18:25:00Z"
    assert written["synced_at"]["America/Los_Angeles"] == "2026-11-30T10:25:00-08:00"
    assert set(written["prefixes"]) == set(mirror.PREFIXES)

    macro = written["prefixes"]["curated/macro_daily/"]
    assert macro["file_count"] == 1
    assert macro["newest_last_modified"] == "2026-11-30T17:00:00Z"
    assert macro["files"] == [{
        "key": "curated/macro_daily/2026-11-30.parquet",
        "size": len(b"PAR1macro"),
        "last_modified": "2026-11-30T17:00:00Z",
    }]
    releases = written["prefixes"]["curated/releases/"]
    assert releases["file_count"] == 1
    assert releases["newest_last_modified"] == "2026-11-30T17:30:00Z"
    assert written["prefixes"]["serving/dashboard.json"]["files"] == [{
        "key": "serving/dashboard.json",
        "size": len(b'{"dashboard":1}'),
        "last_modified": "2026-11-30T17:30:00Z",
    }]
    for prefix in mirror.PREFIXES:
        for item in written["prefixes"][prefix]["files"]:
            assert set(item) == {"key", "size", "last_modified"}

    current = tmp_path / "current"
    assert current.is_symlink()
    assert os.readlink(current).startswith("versions/")
    assert (current / "curated/macro_daily/2026-11-30.parquet").read_bytes() == b"PAR1macro"
    assert (current / "serving/dashboard.json").read_bytes() == b'{"dashboard":1}'
    assert (current / "curated/releases/2026-11-30.json").read_bytes() == b'{"rel":1}'
    assert not (current / "serving/dashboard.json.bak").exists()
    assert not (current / "curated/other/skip.parquet").exists()
    assert not (current / "raw/secret.parquet").exists()
    assert not (tmp_path / ".staging").exists()
    assert "example-lake" not in (tmp_path / "latest.json").read_text()
    assert "000000000000" not in (tmp_path / "latest.json").read_text()


def test_atomic_swap_points_current_at_the_finished_tree(tmp_path):
    objects = _sample()
    s3 = FakeS3(objects)
    mirror.run_sync(_cfg(tmp_path), s3, FakeSTS(USER_ARN), now=T0)
    first = (tmp_path / "current").resolve()
    assert (first / "serving/dashboard.json").read_bytes() == b'{"dashboard":1}'

    objects["serving/trend_metrics/b.json"] = _obj(b'{"trend":2}', "etag-trend-b", LATER)
    objects["serving/dashboard.json"] = _obj(b'{"dashboard":2}', "etag-dash-2", LATER)
    second_now = datetime(2026, 11, 30, 19, 0, tzinfo=timezone.utc)
    mirror.run_sync(_cfg(tmp_path), s3, FakeSTS(USER_ARN), now=second_now)
    current = tmp_path / "current"
    second = current.resolve()
    assert second != first
    assert not first.exists()
    assert (current / "serving/dashboard.json").read_bytes() == b'{"dashboard":2}'
    assert (current / "serving/trend_metrics/a.json").read_bytes() == b'{"trend":1}'
    assert (current / "serving/trend_metrics/b.json").read_bytes() == b'{"trend":2}'
    assert (current / "curated/macro_daily/2026-11-30.parquet").read_bytes() == b"PAR1macro"
    assert not any(path.name.endswith(".partial") for path in current.rglob("*"))
    versions = [path for path in (tmp_path / "versions").iterdir() if path.is_dir()]
    assert versions == [second]
    latest = _latest(tmp_path)
    assert latest["status"] == "ok"
    assert latest["prefixes"]["serving/trend_metrics/"]["file_count"] == 2
    assert latest["synced_at"]["utc"] == "2026-11-30T19:00:00Z"
    assert latest["synced_at"]["America/Los_Angeles"] == "2026-11-30T11:00:00-08:00"


def test_skips_unchanged_by_size_and_etag_or_last_modified(tmp_path):
    objects = {
        "serving/dashboard.json": _obj(b'{"dashboard":1}', "etag-dash", LATER),
        "curated/macro_daily/2026-11-30.parquet": _obj(b"PAR1macro", "etag-macro", EARLY),
    }
    s3 = FakeS3(objects)
    mirror.run_sync(_cfg(tmp_path), s3, FakeSTS(USER_ARN), now=T0)
    assert sorted(s3.downloads) == [
        "curated/macro_daily/2026-11-30.parquet",
        "serving/dashboard.json",
    ]
    s3.downloads.clear()

    objects["serving/dashboard.json"]["last_modified"] = EARLY
    mirror.run_sync(_cfg(tmp_path), s3, FakeSTS(USER_ARN), now=T0)
    assert s3.downloads == []

    objects["curated/macro_daily/2026-11-30.parquet"]["etag"] = '"etag-macro-new"'
    mirror.run_sync(_cfg(tmp_path), s3, FakeSTS(USER_ARN), now=T0)
    assert s3.downloads == ["curated/macro_daily/2026-11-30.parquet"]
    s3.downloads.clear()

    objects["curated/releases/no-etag.json"] = {
        "body": b'{"rel":2}',
        "size": len(b'{"rel":2}'),
        "etag": "",
        "last_modified": LATER,
    }
    mirror.run_sync(_cfg(tmp_path), s3, FakeSTS(USER_ARN), now=T0)
    assert s3.downloads == ["curated/releases/no-etag.json"]
    s3.downloads.clear()
    objects["curated/releases/no-etag.json"]["etag"] = ""
    mirror.run_sync(_cfg(tmp_path), s3, FakeSTS(USER_ARN), now=T0)
    assert s3.downloads == []

    objects["serving/dashboard.json"] = _obj(b'{"dashboard":3}', "etag-dash-3", LATER)
    mirror.run_sync(_cfg(tmp_path), s3, FakeSTS(USER_ARN), now=T0)
    assert s3.downloads == ["serving/dashboard.json"]
    assert (tmp_path / "current/serving/dashboard.json").read_bytes() == b'{"dashboard":3}'
    assert (tmp_path / "current/curated/macro_daily/2026-11-30.parquet").read_bytes() == b"PAR1macro"


def test_failure_keeps_the_last_good_tree_and_records_error(tmp_path):
    objects = _sample()
    s3 = FakeS3(objects)
    mirror.run_sync(_cfg(tmp_path), s3, FakeSTS(USER_ARN), now=T0)
    good = (tmp_path / "current").resolve()
    body = (tmp_path / "current/serving/dashboard.json").read_bytes()

    objects["serving/dashboard.json"] = _obj(b'{"dashboard":9}', "etag-dash-9", LATER)
    s3.fail_keys.add("serving/dashboard.json")
    with pytest.raises(mirror.MirrorError, match="download failed"):
        mirror.run_sync(_cfg(tmp_path), s3, FakeSTS(USER_ARN), now=T0)

    assert (tmp_path / "current").resolve() == good
    assert (tmp_path / "current/serving/dashboard.json").read_bytes() == body
    assert not (tmp_path / ".staging").exists()
    assert not any(path.name.endswith(".partial") for path in tmp_path.rglob("*"))
    latest = _latest(tmp_path)
    assert latest["status"] == "error"
    assert latest["error"] == "download failed"
    assert latest["region"] == "us-west-1"
    assert latest["synced_at"]["utc"] == "2026-11-30T18:25:00Z"
    assert latest["synced_at"]["America/Los_Angeles"] == "2026-11-30T10:25:00-08:00"
    assert latest["prefixes"]["serving/dashboard.json"]["files"][0]["key"] == "serving/dashboard.json"
    assert "example-lake" not in latest["error"]


def test_first_failure_does_not_create_current(tmp_path):
    s3 = FakeS3(_sample())
    s3.fail_keys.add("serving/dashboard.json")
    with pytest.raises(mirror.MirrorError):
        mirror.run_sync(_cfg(tmp_path), s3, FakeSTS(USER_ARN), now=T0)
    assert not (tmp_path / "current").exists()
    assert not (tmp_path / "current").is_symlink()
    assert _latest(tmp_path)["status"] == "error"


def test_root_identity_refuses_before_any_list(tmp_path):
    s3 = FakeS3(_sample())
    sts = FakeSTS(ROOT_ARN)
    with pytest.raises(mirror.MirrorError, match="root ARN"):
        mirror.run_sync(_cfg(tmp_path), s3, sts, now=T0)
    assert sts.calls == 1
    assert s3.lists == 0
    assert s3.downloads == []
    assert not (tmp_path / "current").exists()
    latest = _latest(tmp_path)
    assert latest["status"] == "error"
    assert "root ARN" in latest["error"]
    assert "000000000000" not in latest["error"]
    for prefix in mirror.PREFIXES:
        assert latest["prefixes"][prefix]["file_count"] == 0
        assert latest["prefixes"][prefix]["files"] == []


@pytest.mark.parametrize("arn", [
    "arn:aws:iam::000000000000:root",
    "arn:aws-us-gov:iam::000000000000:root",
    "arn:aws-cn:iam::000000000000:root",
])
def test_root_arn_detected(arn):
    assert mirror.is_root_arn(arn)


@pytest.mark.parametrize("arn", [
    USER_ARN,
    ROLE_ARN,
    "arn:aws:sts::000000000000:assumed-role/invdash-mirror-ro/session",
    "arn:aws:iam::000000000000:user/root",
])
def test_non_root_arn_allowed(arn):
    assert not mirror.is_root_arn(arn)


def test_missing_arn_is_refused(tmp_path):
    class NoArn:
        def get_caller_identity(self):
            return {"Account": "000000000000"}

    s3 = FakeS3(_sample())
    with pytest.raises(mirror.MirrorError, match="no ARN"):
        mirror.run_sync(_cfg(tmp_path), s3, NoArn(), now=T0)
    assert s3.lists == 0
    assert _latest(tmp_path)["status"] == "error"


def test_refuses_default_and_root_profiles(monkeypatch, tmp_path):
    monkeypatch.setenv("INVDASH_BUCKET", "example-lake")
    monkeypatch.setenv("INVDASH_MIRROR_DIR", str(tmp_path))
    for profile in ("default", "root"):
        monkeypatch.setenv("AWS_PROFILE", profile)
        with pytest.raises(mirror.MirrorError, match="refusing AWS profile"):
            mirror.settings_from_env()


def test_profile_and_region_defaults(monkeypatch):
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    monkeypatch.delenv("AWS_REGION", raising=False)
    monkeypatch.delenv("INVDASH_MIRROR_DIR", raising=False)
    monkeypatch.setenv("INVDASH_BUCKET", "example-lake")
    cfg = mirror.settings_from_env()
    assert cfg.profile == "invdash-mirror-ro"
    assert cfg.region == "us-west-1"
    assert cfg.mirror_dir == Path("/Users/ram/invdash-mirror")
    assert cfg.bucket == "example-lake"


def test_main_root_returns_nonzero_without_listing(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("INVDASH_BUCKET", "example-lake")
    monkeypatch.setenv("INVDASH_MIRROR_DIR", str(tmp_path))
    monkeypatch.setenv("AWS_PROFILE", "invdash-mirror-ro")
    monkeypatch.setenv("AWS_REGION", "us-west-1")
    s3 = FakeS3(_sample())

    def factory(profile, region):
        assert profile == "invdash-mirror-ro"
        assert region == "us-west-1"
        return s3, FakeSTS(ROOT_ARN)

    monkeypatch.setattr(mirror, "open_clients", factory)
    assert mirror.main() == 1
    assert s3.lists == 0
    assert _latest(tmp_path)["status"] == "error"
    captured = capsys.readouterr()
    assert "status=error" in captured.err
    assert "example-lake" not in captured.err


def test_main_missing_bucket(monkeypatch, tmp_path, capsys):
    monkeypatch.delenv("INVDASH_BUCKET", raising=False)
    monkeypatch.setenv("INVDASH_MIRROR_DIR", str(tmp_path))
    monkeypatch.setattr(mirror, "open_clients", lambda profile, region: (_ for _ in ()).throw(AssertionError("aws")))
    assert mirror.main() == 1
    latest = _latest(tmp_path)
    assert latest["status"] == "error"
    assert "INVDASH_BUCKET" in latest["error"]
    assert "example-lake" not in capsys.readouterr().err


def test_main_success(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("INVDASH_BUCKET", "example-lake")
    monkeypatch.setenv("INVDASH_MIRROR_DIR", str(tmp_path))
    monkeypatch.setenv("AWS_PROFILE", "invdash-mirror-ro")
    s3 = FakeS3(_sample())
    monkeypatch.setattr(mirror, "open_clients", lambda profile, region: (s3, FakeSTS(USER_ARN)))
    monkeypatch.setattr(mirror, "datetime", datetime)
    assert mirror.main() == 0
    assert _latest(tmp_path)["status"] == "ok"
    assert "status=ok" in capsys.readouterr().out


def test_readonly_client_blocks_writes():
    class Raw:
        def __init__(self):
            self.calls = []

        def list_objects_v2(self, **kwargs):
            self.calls.append("list")
            return {}

        def put_object(self, **kwargs):
            self.calls.append("put")

        def delete_object(self, **kwargs):
            self.calls.append("delete")

    raw = Raw()
    client = mirror.ReadOnlyS3(raw)
    client.list_objects_v2(Bucket="example-lake", Prefix="serving/")
    with pytest.raises(PermissionError):
        client.put_object(Bucket="example-lake", Key="serving/dashboard.json", Body=b"{}")
    with pytest.raises(PermissionError):
        client.delete_object(Bucket="example-lake", Key="serving/dashboard.json")
    assert raw.calls == ["list"]


def test_open_clients_drops_env_credentials(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "minioadmin")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "minioadmin")
    monkeypatch.setenv("AWS_ENDPOINT_URL_S3", "http://127.0.0.1:9000")
    created = {}

    class FakeSession:
        def __init__(self, profile_name, region_name):
            created["profile"] = profile_name
            created["region"] = region_name
            created["access_key"] = os.environ.get("AWS_ACCESS_KEY_ID")
            created["endpoint"] = os.environ.get("AWS_ENDPOINT_URL_S3")

        def client(self, name, config=None):
            created.setdefault("clients", []).append(name)
            return {"service": name}

    import boto3

    monkeypatch.setattr(boto3, "Session", FakeSession)
    s3, sts = mirror.open_clients("invdash-mirror-ro", "us-west-1")
    assert isinstance(s3, mirror.ReadOnlyS3)
    assert created["profile"] == "invdash-mirror-ro"
    assert created["region"] == "us-west-1"
    assert created["access_key"] is None
    assert created["endpoint"] is None
    assert created["clients"] == ["s3", "sts"]
    assert os.environ["AWS_ACCESS_KEY_ID"] == "minioadmin"
    assert os.environ["AWS_ENDPOINT_URL_S3"] == "http://127.0.0.1:9000"
    with pytest.raises(mirror.MirrorError, match="refusing AWS profile"):
        mirror.open_clients("default", "us-west-1")


def test_unsafe_key_does_not_escape_the_mirror(tmp_path):
    objects = {
        "curated/macro_daily/../../outside.parquet": _obj(b"PAR1bad", "etag-bad", EARLY),
    }
    s3 = FakeS3(objects)
    with pytest.raises(mirror.MirrorError, match="unsafe"):
        mirror.run_sync(_cfg(tmp_path), s3, FakeSTS(USER_ARN), now=T0)
    assert not (tmp_path / "outside.parquet").exists()
    assert not (tmp_path.parent / "outside.parquet").exists()
    assert not (tmp_path / "current").exists()
    assert _latest(tmp_path)["status"] == "error"


def test_aws_error_omits_bucket_name():
    exc = mirror.ClientError(
        {"Error": {"Code": "AccessDenied", "Message": "s3://example-lake/serving/dashboard.json"}},
        "ListObjectsV2",
    )
    assert mirror.public_error(exc) == "aws error AccessDenied"


def test_plist_and_docs_have_no_secrets():
    repo = Path(__file__).resolve().parents[1]
    plist_path = repo / "ops/launchd/com.vellamsetti.invdash-mirror.plist"
    plist = plistlib.loads(plist_path.read_bytes())
    assert plist["Label"] == "com.vellamsetti.invdash-mirror"
    assert plist["StartInterval"] == 1800
    assert plist["StandardOutPath"] == "/Users/ram/Library/Logs/invdash-mirror.log"
    assert plist["StandardErrorPath"] == "/Users/ram/Library/Logs/invdash-mirror.log"
    command = " ".join(plist["ProgramArguments"])
    assert "scripts/invdash-mirror.py" in command
    assert "invdash-mirror.env" in command
    assert plist["EnvironmentVariables"]["AWS_PROFILE"] == "invdash-mirror-ro"
    assert plist["EnvironmentVariables"]["AWS_REGION"] == "us-west-1"
    assert not re.search(r"\d{12}", plist_path.read_text())
    assert "AKIA" not in plist_path.read_text()

    doc = (repo / "docs/invdash-mirror.md").read_text()
    assert "s3:ListBucket" in doc
    assert "s3:GetObject" in doc
    assert "kms:Decrypt" in doc
    assert "<INVDASH_BUCKET>" in doc
    assert "<ACCOUNT_ID>" in doc
    assert "<KEY_ID>" in doc
    assert "security find-generic-password" in doc
    assert "credential_process" in doc
    assert "launchctl bootstrap" in doc
    assert "launchctl bootout" in doc
    assert "AKIA" not in doc
    assert not re.search(r"(?<![0-9])\d{12}(?![0-9])", doc)

    creds = (repo / "scripts/invdash-mirror-credential-process").read_text()
    assert "security find-generic-password" in creds
    assert "AKIA" not in creds
    assert not re.search(r"\d{12}", creds)
    assert os.access(repo / "scripts/invdash-mirror-credential-process", os.X_OK)
