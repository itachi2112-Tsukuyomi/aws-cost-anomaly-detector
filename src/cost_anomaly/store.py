"""Persistence of cost snapshots, anomalies and actions (S3, or a local folder for CLI runs)."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any, Protocol

from botocore.exceptions import ClientError


class Store(Protocol):
    def put_json(self, key: str, obj: Any) -> None: ...
    def get_json(self, key: str, default: Any = None) -> Any: ...


class S3Store:
    def __init__(self, s3, bucket: str, prefix: str = ""):
        self.s3, self.bucket, self.prefix = s3, bucket, prefix.strip("/")

    def _key(self, key: str) -> str:
        return f"{self.prefix}/{key}" if self.prefix else key

    def put_json(self, key: str, obj: Any) -> None:
        self.s3.put_object(
            Bucket=self.bucket,
            Key=self._key(key),
            Body=json.dumps(obj, indent=2, default=str).encode(),
            ContentType="application/json",
        )

    def get_json(self, key: str, default: Any = None) -> Any:
        try:
            body = self.s3.get_object(Bucket=self.bucket, Key=self._key(key))["Body"].read()
        except ClientError as err:
            if err.response["Error"]["Code"] in ("NoSuchKey", "404"):
                return default
            raise
        return json.loads(body)


class LocalStore:
    def __init__(self, root: str | Path):
        self.root = Path(root)

    def put_json(self, key: str, obj: Any) -> None:
        path = self.root / key
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(obj, indent=2, default=str))

    def get_json(self, key: str, default: Any = None) -> Any:
        path = self.root / key
        return json.loads(path.read_text()) if path.exists() else default


# Key layout (Hive-style partitions so the bucket can be queried with Athena).
def costs_key(day: date) -> str:
    return f"costs/dt={day.isoformat()}/by_service.json"


def anomalies_key(day: date) -> str:
    return f"anomalies/dt={day.isoformat()}/anomalies.json"


def actions_key(day: date, run_id: str) -> str:
    return f"actions/dt={day.isoformat()}/{run_id}.json"


def serialise_series(series: dict[str, dict[date, float]]) -> dict[str, dict[str, float]]:
    return {svc: {d.isoformat(): round(v, 6) for d, v in sorted(days.items())} for svc, days in series.items()}
