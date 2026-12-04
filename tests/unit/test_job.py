"""ACA worker settlement and secret-safe failure behavior."""

import json
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src" / "replication"))
import job
from replication import NEW_VERSION


class JobTests(unittest.TestCase):
    def test_message_completed_only_after_all_selected_secrets_succeed(self):
        receiver, replicator = Mock(), Mock()
        event = {"data": {"ObjectName": "selected"}, "eventType": NEW_VERSION}
        message = SimpleNamespace(body=[b"not-logged"])
        with patch.object(job, "parse_events", return_value=[event]), patch.object(job, "required", return_value="configured"), \
                patch.object(job, "selection") as selection, patch.object(job, "worker", return_value=replicator):
            selection.return_value.includes.return_value = True
            replicator.sync.side_effect = RuntimeError("secret-value-must-not-appear")
            with self.assertRaises(RuntimeError):
                job.process(message, receiver)
            receiver.complete_message.assert_not_called()
            replicator.sync.side_effect = None
            job.process(message, receiver)
            receiver.complete_message.assert_called_once_with(message)

    def test_failed_processing_is_abandoned_and_job_fails(self):
        message = Mock()
        receiver = Mock()
        receiver.receive_messages.return_value = [message]
        client = Mock()
        client.get_queue_receiver.return_value.__enter__ = Mock(return_value=receiver)
        client.get_queue_receiver.return_value.__exit__ = Mock(return_value=False)
        with patch.object(job, "ensure_enabled"), patch.object(job, "required", return_value="configured"), \
                patch.object(job, "credential"), patch.object(job, "ServiceBusClient") as service_bus, \
                patch.object(job, "AutoLockRenewer") as renewer, \
                patch.object(job, "process", side_effect=RuntimeError("secret")), patch.object(job, "report") as report:
            service_bus.return_value.__enter__.return_value = client
            renewer.return_value.__enter__.return_value = Mock()
            self.assertEqual(job.main(["events"]), 1)
            receiver.abandon_message.assert_called_once_with(message)
            self.assertEqual(report.call_args.kwargs["errorType"], "RuntimeError")
            self.assertNotIn("secret", str(report.call_args))

    def test_fenced_reconciliation_cannot_write(self):
        with patch.dict(os.environ, {"REPLICATION_ENABLED": "false"}), patch.object(job, "worker") as worker:
            self.assertEqual(job.main(["reconcile"]), 1)
            worker.assert_not_called()

    def test_probe_rejects_public_resolution_without_reading_secrets(self):
        replicator = Mock()
        with patch.object(job, "worker", return_value=replicator), \
                patch.object(job, "required", return_value="https://vault.vault.azure.net"), \
                patch.object(job.socket, "getaddrinfo", return_value=[(2, 1, 6, "", ("20.1.1.1", 443))]):
            with self.assertRaisesRegex(RuntimeError, "private"):
                job.probe()
            replicator.source.list_properties_of_secrets.assert_not_called()
            replicator.source.get_secret.assert_not_called()

    def test_console_records_identify_the_job_for_shared_environment_alerts(self):
        import logging

        record = logging.LogRecord("root", logging.INFO, "", 1, 'MRKV {"outcome":"reconciliation_complete"}', (), None)
        with patch.dict(os.environ, {"MRKV_JOB_NAME": "job-primary-reconcile"}):
            job.WorkerLogFilter().filter(record)
        self.assertEqual(json.loads(record.msg[5:])["worker"], "job-primary-reconcile")


if __name__ == "__main__":
    unittest.main()
