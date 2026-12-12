"""Where snapshots and operations live: an S3 bucket, or a folder (file://…) for trying sync without AWS."""

import os
from datetime import UTC, datetime
from pathlib import Path

from ..config import Config


class StoreError(RuntimeError):
    """The store could not be reached or refused the request."""


class DirStore:
    def __init__(self, root: Path):
        self.root = Path(root)

    def put(self, key: str, data: bytes) -> None:
        path = self.root / key
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = path.with_name(path.name + ".tmp")
        tmp.touch(mode=0o600)
        tmp.write_bytes(data)
        os.replace(tmp, path)

    def get(self, key: str) -> bytes | None:
        path = self.root / key
        return path.read_bytes() if path.is_file() else None

    def stat(self, key: str) -> tuple[str, datetime] | None:
        """(a version that changes with the content, when it was written), or None if there is no such key."""
        try:
            found = (self.root / key).stat()
        except FileNotFoundError:
            return None
        return f"{found.st_mtime_ns}-{found.st_size}", datetime.fromtimestamp(found.st_mtime, UTC)

    def list(self, prefix: str) -> list[str]:
        base = self.root / prefix
        if not base.is_dir():
            return []
        return sorted(p.relative_to(self.root).as_posix() for p in base.rglob("*") if p.is_file() and p.suffix != ".tmp")


class S3Store:
    """`location` is s3://bucket[/prefix] or just the bucket name."""

    def __init__(self, location: str, *, profile: str | None = None, region: str | None = None, client=None):
        bucket, _, prefix = location.removeprefix("s3://").partition("/")
        self.bucket = bucket
        self.prefix = prefix.strip("/") + "/" if prefix.strip("/") else ""
        if client is None:
            try:
                import boto3
            except ImportError as exc:
                raise StoreError('S3 sync needs the "sync" extra: uv pip install -e ".[sync]"') from exc
            try:
                client = boto3.Session(profile_name=profile, region_name=region).client("s3")
            except Exception as exc:  # e.g. unknown profile
                raise StoreError(f"cannot set up S3: {exc}") from exc
        self.client = client

    def put(self, key: str, data: bytes) -> None:
        try:
            self.client.put_object(Bucket=self.bucket, Key=self.prefix + key, Body=data)
        except Exception as exc:
            raise StoreError(f"cannot write {key} to s3://{self.bucket}: {exc}") from exc

    def get(self, key: str) -> bytes | None:
        try:
            return self.client.get_object(Bucket=self.bucket, Key=self.prefix + key)["Body"].read()
        except Exception as exc:
            if getattr(exc, "response", {}).get("Error", {}).get("Code") == "NoSuchKey":
                return None
            raise StoreError(f"cannot read {key} from s3://{self.bucket}: {exc}") from exc

    def stat(self, key: str) -> tuple[str, datetime] | None:
        try:
            head = self.client.head_object(Bucket=self.bucket, Key=self.prefix + key)
        except Exception as exc:
            if getattr(exc, "response", {}).get("Error", {}).get("Code") in ("404", "NoSuchKey", "NotFound"):
                return None
            raise StoreError(f"cannot check {key} in s3://{self.bucket}: {exc}") from exc
        return head["ETag"], head["LastModified"]

    def list(self, prefix: str) -> list[str]:
        keys, token = [], None
        try:
            while True:
                extra = {"ContinuationToken": token} if token else {}
                page = self.client.list_objects_v2(Bucket=self.bucket, Prefix=self.prefix + prefix, **extra)
                keys += [o["Key"].removeprefix(self.prefix) for o in page.get("Contents", [])]
                if not page.get("IsTruncated"):
                    return sorted(keys)
                token = page["NextContinuationToken"]
        except Exception as exc:
            raise StoreError(f"cannot list s3://{self.bucket}/{self.prefix}{prefix}: {exc}") from exc


def open_store(config: Config):
    location = config.sync_bucket
    if not location:
        raise StoreError("sync is not set up: set BMK_SYNC_BUCKET (an S3 bucket, or file:///some/folder)")
    if location.startswith("file://"):
        return DirStore(Path(location.removeprefix("file://")).expanduser())
    return S3Store(location, profile=config.sync_profile, region=config.sync_region)
