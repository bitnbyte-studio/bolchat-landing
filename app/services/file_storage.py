import re
from functools import lru_cache

import boto3

from app.config import settings


class FileStorageError(RuntimeError):
    """Raised when document object storage is not configured or unavailable."""


@lru_cache
def get_s3_client():
    if not settings.aws_access_key_id or not settings.aws_secret_access_key:
        raise FileStorageError("AWS S3 credentials are not configured.")
    if not settings.aws_s3_bucket:
        raise FileStorageError("AWS S3 bucket is not configured.")

    return boto3.client(
        "s3",
        region_name=settings.aws_region,
        aws_access_key_id=settings.aws_access_key_id,
        aws_secret_access_key=settings.aws_secret_access_key,
    )


def document_object_key(organization_id, document_id, filename: str) -> str:
    safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", filename).strip("._") or "document"
    return f"organizations/{organization_id}/documents/{document_id}/{safe_name}"


def upload_document_bytes(key: str, data: bytes, content_type: str) -> None:
    get_s3_client().put_object(
        Bucket=settings.aws_s3_bucket,
        Key=key,
        Body=data,
        ContentType=content_type,
        StorageClass="STANDARD",
    )


def download_document_bytes(key: str) -> bytes:
    response = get_s3_client().get_object(Bucket=settings.aws_s3_bucket, Key=key)
    return response["Body"].read()


def delete_document_object(key: str) -> None:
    get_s3_client().delete_object(Bucket=settings.aws_s3_bucket, Key=key)
