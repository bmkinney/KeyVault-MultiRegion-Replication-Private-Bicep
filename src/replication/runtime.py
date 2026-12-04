"""Shared identity-only worker configuration for Functions and finite ACA jobs."""

import json
import os
from functools import lru_cache

from azure.identity import ManagedIdentityCredential
from azure.keyvault.secrets import SecretClient
from azure.storage.blob import BlobServiceClient

from coordination import BlobLock
from replication import Replicator, SecretSelection


def required(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise ValueError(f"Missing required setting: {name}")
    return value


def ensure_enabled() -> None:
    if not boolean_setting("REPLICATION_ENABLED"):
        raise RuntimeError("Worker is fenced; its triggers must also be disabled")


def boolean_setting(name: str) -> bool:
    value = required(name).lower()
    if value not in {"true", "false"}:
        raise ValueError(f"{name} must be true or false")
    return value == "true"


def selection() -> SecretSelection:
    return SecretSelection(
        json.loads(required("SECRET_NAMES")),
        os.environ.get("SECRET_PREFIX", ""),
        boolean_setting("REPLICATE_ALL_SECRETS"),
    )


@lru_cache(maxsize=1)
def credential():
    return ManagedIdentityCredential(client_id=required("WORKER_CLIENT_ID"))


@lru_cache(maxsize=1)
def worker() -> Replicator:
    source_uri = required("SOURCE_VAULT_URI")
    destination_uri = required("DESTINATION_VAULT_URI")
    if source_uri.rstrip("/").lower() == destination_uri.rstrip("/").lower():
        raise ValueError("Source and destination vaults must differ")
    source = SecretClient(source_uri, credential(), retry_total=3, logging_enable=False)
    destination = SecretClient(destination_uri, credential(), retry_total=3, logging_enable=False)
    blobs = BlobServiceClient(
        required("COORDINATION_BLOB_URI"), credential(), retry_total=3, logging_enable=False,
    )
    container = blobs.get_container_client("coordination")
    return Replicator(
        source, destination, required("SOURCE_VAULT_ID"),
        lambda name: BlobLock(container, name),
        selection(), required("DESTINATION_VAULT_ID"),
        boolean_setting("ALLOW_UNMANAGED_OVERWRITE"),
    )
