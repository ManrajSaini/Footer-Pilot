"""Cloudflare R2, through its S3-compatible API."""

import asyncio

import boto3
from botocore.config import Config

from app.storage import check_prefix

# Keys contain a content hash, so a stored object never changes and can be cached.
# Thirty days, not longer: when an account is deleted its images are removed here at
# once, and this is how long a copy may still be served from a cache in between.
CACHE_CONTROL = "public, max-age=2592000, immutable"


class R2Storage:
    def __init__(
        self,
        *,
        account_id: str,
        access_key_id: str,
        secret_access_key: str,
        bucket: str,
        public_base_url: str,
    ) -> None:
        self._bucket = bucket
        self._base_url = public_base_url.rstrip("/")
        self._client = boto3.client(
            "s3",
            endpoint_url=f"https://{account_id}.r2.cloudflarestorage.com",
            aws_access_key_id=access_key_id,
            aws_secret_access_key=secret_access_key,
            region_name="auto",
            config=Config(
                connect_timeout=10, read_timeout=30, retries={"max_attempts": 3, "mode": "standard"}
            ),
        )

    def url(self, key: str) -> str:
        return f"{self._base_url}/{key}"

    async def put(self, key: str, data: bytes, content_type: str) -> str:
        await asyncio.to_thread(
            self._client.put_object,
            Bucket=self._bucket,
            Key=key,
            Body=data,
            ContentType=content_type,
            CacheControl=CACHE_CONTROL,
        )
        return self.url(key)

    async def delete_prefix(self, prefix: str) -> int:
        check_prefix(prefix)
        return await asyncio.to_thread(self._remove, prefix)

    def _remove(self, prefix: str) -> int:
        removed = 0
        pages = self._client.get_paginator("list_objects_v2").paginate(
            Bucket=self._bucket, Prefix=prefix
        )
        for page in pages:  # at most 1,000 keys each, which is also the delete limit
            keys = [{"Key": item["Key"]} for item in page.get("Contents", [])]
            if not keys:
                continue
            result = self._client.delete_objects(
                Bucket=self._bucket, Delete={"Objects": keys, "Quiet": True}
            )
            failed = result.get("Errors", [])
            if failed:
                raise RuntimeError(f"{len(failed)} stored files could not be removed")
            removed += len(keys)
        return removed
