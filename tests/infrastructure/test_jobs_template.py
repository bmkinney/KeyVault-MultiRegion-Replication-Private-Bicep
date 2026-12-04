"""Evaluate the job template offline; no Azure credentials or resources required."""

import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BICEP = shutil.which("bicep") or str(Path.home() / ".azure" / "bin" / "bicep.exe")
SUB = "00000000-0000-0000-0000-000000000000"


@unittest.skipUnless(Path(BICEP).is_file(), "Bicep CLI with snapshot support is required")
class JobsTemplateTests(unittest.TestCase):
    def evaluate(self, enabled):
        prefix = f"/subscriptions/{SUB}/resourceGroups/sample/providers"
        local = {
            "prefix": "mrkv-p-sample", "location": "eastus",
            "environmentId": prefix + "/Microsoft.App/managedEnvironments/files",
            "identityId": prefix + "/Microsoft.ManagedIdentity/userAssignedIdentities/existing",
            "clientId": SUB, "vaultId": prefix + "/Microsoft.KeyVault/vaults/source",
            "vaultUri": "https://source.vault.azure.net/",
            "blobUri": "https://runtime.blob.core.windows.net/",
            "busNamespace": "events.servicebus.windows.net",
            "registryServer": "registry.azurecr.io",
            "image": "registry.azurecr.io/replication@sha256:" + "a" * 64,
            "workspaceId": prefix + "/Microsoft.OperationalInsights/workspaces/files",
            "actionGroupId": prefix + "/Microsoft.Insights/actionGroups/notifications",
        }
        remote = {"vaultId": prefix + "/Microsoft.KeyVault/vaults/destination",
                  "vaultUri": "https://destination.vault.azure.net/"}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            shutil.copyfile(ROOT / "infra" / "modules" / "container-jobs.bicep", root / "container-jobs.bicep")
            parameters = root / "jobs.bicepparam"
            parameters.write_text(
                "using './container-jobs.bicep'\n"
                + "\n".join(f"param {key} = json('{json.dumps(value)}')" for key, value in {
                    "local": local, "remote": remote, "secretNames": ["selected"],
                    "secretPrefix": "", "replicateAllSecrets": False,
                    "allowUnmanagedOverwrite": False, "enabled": enabled,
                }.items()),
                encoding="utf-8",
            )
            result = subprocess.run(
                [BICEP, "snapshot", str(parameters), "--mode", "overwrite", "--subscription-id", SUB,
                 "--tenant-id", SUB, "--location", "eastus", "--resource-group", "sample"],
                capture_output=True, text=True, timeout=120,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            snapshots = list(root.glob("*.json"))
            self.assertEqual(len(snapshots), 1, result.stdout + result.stderr)
            return json.loads(snapshots[0].read_text())

    def test_only_jobs_and_alerts_created_and_triggers_match_fencing(self):
        for enabled in (False, True):
            with self.subTest(enabled=enabled):
                snapshot = self.evaluate(enabled)
                self.assertEqual(snapshot["diagnostics"], [])
                resources = snapshot["predictedResources"]
                jobs = [resource for resource in resources if resource["type"].lower() == "microsoft.app/jobs"]
                self.assertEqual(len(jobs), 2)
                self.assertEqual({resource["type"].lower() for resource in resources},
                                 {"microsoft.app/jobs", "microsoft.insights/scheduledqueryrules"})
                self.assertEqual([resource["properties"]["configuration"]["triggerType"] for resource in jobs],
                                 ["Event", "Schedule"] if enabled else ["Manual", "Manual"])
                for resource in jobs:
                    props = resource["properties"]
                    self.assertTrue(props["environmentId"].endswith("/files"))
                    self.assertEqual(resource["identity"]["type"], "UserAssigned")
                    self.assertEqual(len(resource["identity"]["userAssignedIdentities"]), 1)
                    env = {item["name"]: item["value"] for item in props["template"]["containers"][0]["env"]}
                    self.assertEqual(env["REPLICATION_ENABLED"].lower(), str(enabled).lower())
                    self.assertNotIn("secrets", props["configuration"])
                if enabled:
                    rule = jobs[0]["properties"]["configuration"]["eventTriggerConfig"]["scale"]["rules"][0]
                    self.assertIn(rule["identity"], jobs[0]["identity"]["userAssignedIdentities"])
                    self.assertEqual(rule["metadata"]["namespace"], "events")
                    self.assertEqual(jobs[1]["properties"]["configuration"]["scheduleTriggerConfig"]["cronExpression"],
                                     "*/5 * * * *")


if __name__ == "__main__":
    unittest.main()
