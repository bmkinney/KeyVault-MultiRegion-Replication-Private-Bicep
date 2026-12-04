"""Bounded Service Bus processing and reconciliation in existing ACA environments."""

import argparse
import ipaddress
import json
import logging
import os
import socket
from urllib.parse import urlsplit

from azure.core.exceptions import AzureError
from azure.servicebus import AutoLockRenewer, ServiceBusClient, ServiceBusReceiveMode
from azure.storage.blob import BlobServiceClient

from replication import EXPIRY_EVENTS, parse_events, report
from runtime import credential, ensure_enabled, required, selection, worker


def process(message, receiver):
    events = parse_events(
        b"".join(message.body).decode("utf-8"), required("SOURCE_VAULT_ID"), required("SOURCE_VAULT_URI"),
    )
    for event in events:
        name = event["data"]["ObjectName"]
        if not selection().includes(name):
            report("excluded", secret=name)
            continue
        if event["eventType"] in EXPIRY_EVENTS:
            report(EXPIRY_EVENTS[event["eventType"]], secret=name)
        worker().sync(name)
    receiver.complete_message(message)


def events():
    ensure_enabled()
    with ServiceBusClient(required("SERVICE_BUS_NAMESPACE"), credential(), logging_enable=False) as client:
        with client.get_queue_receiver(
            queue_name="kv-events", receive_mode=ServiceBusReceiveMode.PEEK_LOCK,
            max_wait_time=10, prefetch_count=0,
        ) as receiver:
            messages = receiver.receive_messages(max_message_count=1, max_wait_time=10)
            for message in messages:
                with AutoLockRenewer(max_lock_renewal_duration=300) as renewer:
                    renewer.register(receiver, message)
                    try:
                        process(message, receiver)
                    except (AzureError, ValueError, RuntimeError, UnicodeError, TypeError):
                        receiver.abandon_message(message)
                        raise
    report("event_batch_complete", messages=len(messages))


def probe():
    current = worker()
    for uri in (required("SOURCE_VAULT_URI"), required("DESTINATION_VAULT_URI"),
                required("COORDINATION_BLOB_URI"), "https://" + required("SERVICE_BUS_NAMESPACE")):
        addresses = socket.getaddrinfo(urlsplit(uri).hostname, 443, type=socket.SOCK_STREAM)
        if not addresses or any(not ipaddress.ip_address(address[4][0]).is_private for address in addresses):
            raise RuntimeError("A dependency did not resolve exclusively to private addresses")
    # Metadata-only reads; never retrieve or log secret values during a probe.
    next(iter(current.source.list_properties_of_secrets()), None)
    next(iter(current.destination.list_properties_of_secrets()), None)
    with BlobServiceClient(required("COORDINATION_BLOB_URI"), credential(), logging_enable=False) as blobs:
        blobs.get_container_client("coordination").get_container_properties()
    with ServiceBusClient(required("SERVICE_BUS_NAMESPACE"), credential(), logging_enable=False) as client:
        with client.get_queue_receiver(queue_name="kv-events", max_wait_time=10) as receiver:
            receiver.peek_messages(max_message_count=1)
    report("probe_complete")


class WorkerLogFilter(logging.Filter):
    def filter(self, record):
        message = record.getMessage()
        if message.startswith("MRKV "):
            payload = json.loads(message[5:])
            payload["worker"] = required("MRKV_JOB_NAME")
            record.msg = "MRKV " + json.dumps(payload, separators=(",", ":"))
            record.args = ()
        return True


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("events", "reconcile", "probe"))
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    if os.environ.get("MRKV_JOB_NAME"):
        for handler in logging.getLogger().handlers:
            handler.addFilter(WorkerLogFilter())
    logging.getLogger("azure").setLevel(logging.WARNING)
    try:
        if args.mode == "probe":
            probe()
        elif args.mode == "events":
            events()
        else:
            ensure_enabled()
            worker().reconcile()
    except (AzureError, ValueError, RuntimeError, OSError, KeyError, TypeError) as error:
        report("failure", stage=args.mode, errorType=type(error).__name__)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
