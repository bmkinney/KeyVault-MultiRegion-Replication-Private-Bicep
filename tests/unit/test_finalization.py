"""Existing-only audit and delegated finalization; all Azure calls are doubled."""

import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from audit_finalization import FinalizationAudit
from deploy_delegated import arm_parameters
from delegated_readiness import ASSIGN_ACTION
from finalize_deployment import Finalization, main

SUB = "00000000-0000-0000-0000-000000000000"
ROOT = f"/subscriptions/{SUB}"


def rid(group, kind, name):
    return f"{ROOT}/resourceGroups/{group}/providers/{kind}/{name}"


class Inventory:
    def __init__(self):
        self.calls, self.resources, self.topics, self.routes = [], {}, [], {}
        self.values = {"workload": "mrkv", "secretNames": ["selected"]}
        self.targets = {"acceptEnvironmentLogging": True}
        self.groups = [{"name": f"rg-mrkv-{short}-abcdefgh"} for short in ("p", "s")]
        self.values["provisioningIdentityResourceId"] = self.add_identity("provisioner", 1)
        registry = rid("platform", "Microsoft.ContainerRegistry/registries", "registry")
        self.resources[registry] = self.resource(registry, {"loginServer": "registry.azurecr.io"})
        self.targets.update(registryResourceId=registry, containerImage="registry.azurecr.io/replication@sha256:" + "a" * 64)
        for number, (side, short, location) in enumerate(
            (("primary", "p", "eastus"), ("secondary", "s", "centralus")), 2,
        ):
            prefix = f"mrkv-{short}-abcdefgh"
            group = "rg-" + prefix
            worker = self.add_identity(side, number)
            self.values[side + "WorkerIdentityResourceId"] = worker
            environment = rid("files", "Microsoft.App/managedEnvironments", side)
            workspace = rid("files", "Microsoft.OperationalInsights/workspaces", side)
            self.resources[workspace] = self.resource(workspace, {"customerId": SUB})
            self.resources[environment] = self.resource(environment, {
                "provisioningState": "Succeeded",
                "vnetConfiguration": {"infrastructureSubnetId": rid("files", "Microsoft.Network/virtualNetworks", side) + "/subnets/jobs"},
                "workloadProfiles": [{"name": "Consumption", "workloadProfileType": "Consumption"}],
                "appLogsConfiguration": {"destination": "log-analytics", "logAnalyticsConfiguration": {"customerId": SUB}},
            }, location)
            self.targets[side + "EnvironmentResourceId"] = environment
            self.targets[side + "LogAnalyticsWorkspaceResourceId"] = workspace
            vault = rid("vaults", "Microsoft.KeyVault/vaults", side)
            self.values[side + "VaultResourceId"] = vault
            self.resources[vault] = self.resource(vault, {
                "publicNetworkAccess": "Disabled", "vaultUri": f"https://{side}.vault.azure.net/",
                "enableRbacAuthorization": True,
            }, location)
            for suffix in ("run", "dl"):
                storage = rid(group, "Microsoft.Storage/storageAccounts", f"stmrkv{short}abcdefgh{suffix}")
                self.resources[storage] = self.resource(storage, {
                    "publicNetworkAccess": "Disabled", "allowSharedKeyAccess": False,
                    "primaryEndpoints": {"blob": f"https://stmrkv{short}abcdefgh{suffix}.blob.core.windows.net/"},
                })
                self.resources[storage + "/blobServices/default/containers/coordination"] = {"id": storage + "/blobServices/default/containers/coordination"}
            bus = rid(group, "Microsoft.ServiceBus/namespaces", "sb-" + prefix)
            self.resources[bus] = self.resource(bus, {
                "publicNetworkAccess": "Disabled", "disableLocalAuth": True,
                "serviceBusEndpoint": f"https://sb-{prefix}.servicebus.windows.net:443/",
            })
            self.resources[bus + "/queues/kv-events"] = {"id": bus + "/queues/kv-events"}
            topic = rid("vaults", "Microsoft.EventGrid/systemTopics", side)
            self.topics.append({"id": topic, "name": side, "source": vault, "identity": {"principalId": SUB}})
            self.routes[side] = [{"name": "secret-events", "labels": ["mrkv-replication"],
                                 "deliveryWithResourceIdentity": {"destination": {"properties": {"resourceId": bus + "/queues/kv-events"}}},
                                 "filter": {"subjectBeginsWith": "__mrkv_inactive__/"}}]
            action_group = rid(group, "Microsoft.Insights/actionGroups", "ag-" + prefix)
            self.resources[action_group] = self.resource(action_group, {"enabled": True, "emailReceivers": [{"name": "ops"}]})

    @staticmethod
    def resource(resource_id, properties, location="eastus"):
        return {"id": resource_id, "name": resource_id.split("/")[-1], "location": location, "properties": properties}

    def add_identity(self, name, number):
        resource_id = rid("identities", "Microsoft.ManagedIdentity/userAssignedIdentities", name)
        principal = f"{number:08d}-1111-1111-1111-111111111111"
        self.resources[resource_id] = self.resource(resource_id, {"clientId": principal, "principalId": principal, "tenantId": SUB})
        return resource_id

    def query(self, *args):
        self.calls.append(args)
        option = lambda key: args[args.index(key) + 1]
        if args[:2] == ("account", "show"):
            return {"tenantId": SUB}
        if args[:2] == ("resource", "show"):
            key = option("--ids")
            if key not in self.resources:
                raise RuntimeError("(ResourceNotFound) missing existing prerequisite")
            return copy.deepcopy(self.resources[key])
        if args[:2] == ("resource", "list"):
            return []
        if args[:2] == ("group", "list"):
            return self.groups
        if args[:2] == ("group", "show"):
            return {"id": ROOT + "/resourceGroups/" + option("--name")}
        if args[:3] == ("eventgrid", "system-topic", "list"):
            return copy.deepcopy(self.topics)
        if args[:4] == ("eventgrid", "system-topic", "event-subscription", "list"):
            return copy.deepcopy(self.routes[option("--system-topic-name")])
        if args[:3] == ("role", "assignment", "list"):
            return [{"scope": ROOT, "roleDefinitionId": "existing-role"}]
        if args[:2] == ("provider", "show"):
            return {"registrationState": "Registered"}
        if args[:3] == ("rest", "--method", "get"):
            return {"value": [{"actions": ["*"], "notActions": []}]}
        raise AssertionError(f"Unexpected or non-read-only audit command: {args}")

    def run(self):
        return FinalizationAudit(self.values, self.targets, SUB, self.query).run()


class AuditTests(unittest.TestCase):
    def test_existing_only_audit_is_read_only_and_distinguishes_runtime_unknowns(self):
        cloud = Inventory()
        report = cloud.run()
        self.assertTrue(report["readyForDeploymentPreview"], report["checks"])
        self.assertFalse(report["runtimeVerified"])
        self.assertEqual(len(report["regions"]), 2)
        self.assertEqual(report["regions"][0]["busNamespace"], "sb-mrkv-p-abcdefgh.servicebus.windows.net")
        self.assertTrue(any(check["status"] == "UNVERIFIED" for check in report["checks"]))

    def test_missing_and_shared_identities_are_blockers_not_creation_requests(self):
        for shared in (False, True):
            cloud = Inventory()
            cloud.values["secondaryWorkerIdentityResourceId"] = (
                cloud.values["primaryWorkerIdentityResourceId"] if shared else ""
            )
            report = cloud.run()
            self.assertFalse(report["readyForDeploymentPreview"])
            self.assertTrue(any(item["status"] == "BLOCKED" for item in report["checks"]))

    def test_ordinary_service_principal_id_is_not_treated_as_an_attachable_identity(self):
        cloud = Inventory()
        cloud.values["primaryWorkerIdentityResourceId"] = SUB
        report = cloud.run()
        self.assertFalse(report["readyForDeploymentPreview"])
        self.assertIn("not attachable", str(report["checks"]))

    def test_missing_route_can_be_added_without_creating_a_system_identity(self):
        cloud = Inventory()
        cloud.routes["primary"] = []
        report = cloud.run()
        self.assertTrue(report["readyForDeploymentPreview"], report["checks"])
        self.assertEqual(report["regions"][0]["routeName"], "mrkv-abcdefgh-secret-events")
        cloud.topics[0].pop("identity")
        self.assertFalse(cloud.run()["readyForDeploymentPreview"])

    def test_cli_flattened_event_destination_is_recognized(self):
        cloud = Inventory()
        destination = cloud.routes["primary"][0]["deliveryWithResourceIdentity"]["destination"]
        destination.update(destination.pop("properties"))
        report = cloud.run()
        self.assertTrue(report["readyForDeploymentPreview"], report["checks"])
        self.assertEqual(report["regions"][0]["routeName"], "secret-events")

    def test_scoped_managed_identity_operator_permission_is_accepted(self):
        cloud = Inventory()
        original_query = cloud.query
        provisioner = cloud.values["provisioningIdentityResourceId"]

        def query(*args):
            if args[:3] == ("rest", "--method", "get") and provisioner in args[args.index("--url") + 1]:
                return {"value": [{"actions": [ASSIGN_ACTION], "notActions": []}]}
            return original_query(*args)

        report = FinalizationAudit(cloud.values, cloud.targets, SUB, query).run()
        self.assertTrue(report["readyForDeploymentPreview"], report["checks"])

    def test_active_routes_wrong_workspace_logging_and_mutable_images_block(self):
        for fault in ("route", "workspace", "logging", "image"):
            with self.subTest(fault=fault):
                cloud = Inventory()
                if fault == "route":
                    cloud.routes["primary"][0]["filter"]["subjectBeginsWith"] = ""
                elif fault == "workspace":
                    workspace = cloud.targets["primaryLogAnalyticsWorkspaceResourceId"]
                    cloud.resources[workspace]["properties"]["customerId"] = "different"
                elif fault == "logging":
                    cloud.targets["acceptEnvironmentLogging"] = False
                else:
                    cloud.targets["containerImage"] = "registry.azurecr.io/replication:latest"
                self.assertFalse(cloud.run()["readyForDeploymentPreview"])

    def test_existing_running_function_blocks_duplicate_writer(self):
        cloud = Inventory()
        original_query = cloud.query
        app_id = rid("rg-mrkv-p-abcdefgh", "Microsoft.Web/sites", "func-mrkv-p-abcdefgh")

        def query(*args):
            if args[:2] == ("resource", "list") and args[3] == "rg-mrkv-p-abcdefgh":
                return [{"id": app_id, "type": "Microsoft.Web/sites"}]
            if args[:2] == ("resource", "show") and args[3] == app_id:
                return {"properties": {"state": "Running"}}
            if args[:4] == ("functionapp", "config", "appsettings", "list"):
                return [{"name": "REPLICATION_ENABLED", "value": "true"}]
            return original_query(*args)

        report = FinalizationAudit(cloud.values, cloud.targets, SUB, query).run()
        self.assertFalse(report["readyForDeploymentPreview"])
        self.assertIn("concurrent", str(report["checks"]))


class FinalizationTests(unittest.TestCase):
    def runner(self, apply=False, activate=False):
        cloud = Inventory()
        report = cloud.run()
        deployment = Finalization(arm_parameters(cloud.values), report, apply=apply, activate=activate,
                                  query=Mock(return_value={"azure-cli": "2.91.0"}), emit=lambda value: None)
        deployment.privileged = Mock()
        deployment.execute = Mock()
        return deployment

    def test_preview_never_starts_compute_and_uses_only_existing_resources(self):
        deployment = self.runner()
        deployment.run()
        deployment.execute.assert_not_called()
        sources = [call.args[0] for call in deployment.privileged.call_args_list]
        self.assertEqual(sources.count("modules/container-jobs.bicep"), 2)
        self.assertEqual(set(sources), {"modules/container-jobs.bicep", "modules/event-routing.bicep"})
        jobs = [call.args[1] for call in deployment.privileged.call_args_list if call.args[0].endswith("container-jobs.bicep")]
        self.assertTrue(all(not job["enabled"] for job in jobs))

    def test_apply_probes_both_regions_but_keeps_all_triggers_fenced(self):
        deployment = self.runner(apply=True)
        deployment.run()
        self.assertEqual(deployment.execute.call_count, 2)
        self.assertTrue(all(call.kwargs["probe"] for call in deployment.execute.call_args_list))
        self.assertTrue(deployment.report["connectivityProbesVerified"])
        self.assertFalse(deployment.report["runtimeVerified"])

    def test_activation_reconciles_then_enables_only_authoritative_region(self):
        deployment = self.runner(apply=True, activate=True)
        deployment.values["authoritativeRegion"] = "secondary"
        deployment.run()
        self.assertEqual(deployment.execute.call_args_list[-1].args[0]["side"], "secondary")
        self.assertEqual(deployment.execute.call_args_list[-1].args[1], "reconcile")
        enabled = [call.args[1] for call in deployment.privileged.call_args_list if call.args[1].get("enabled")]
        self.assertEqual(len(enabled), 2)  # Active jobs and the active route only.
        self.assertEqual(deployment.report["activatedRegion"], "secondary")

    def test_probe_failure_prevents_reconciliation_and_activation(self):
        deployment = self.runner(apply=True, activate=True)
        deployment.execute.side_effect = RuntimeError("Probe failed")
        with self.assertRaisesRegex(RuntimeError, "Probe failed"):
            deployment.run()
        self.assertFalse(any(call.args[1].get("enabled") for call in deployment.privileged.call_args_list))

    def test_job_failure_is_not_treated_as_successful_start(self):
        deployment = self.runner(apply=True)
        region = deployment.regions[0]
        job_id = rid(region["resourceGroup"], "Microsoft.App/jobs", f"job-{region['prefix']}-events")
        deployment.query.side_effect = [
            {"properties": {"provisioningState": "Succeeded", "template": {"containers": [{"name": "worker", "env": []}]}}},
            {"id": job_id + "/executions/test"},
            {"id": job_id + "/executions/test", "properties": {"status": "Failed"}},
        ]
        deployment.stop = Mock(return_value='MRKV {"outcome":"failure","stage":"probe","errorType":"HttpResponseError"}')
        with tempfile.TemporaryDirectory() as directory:
            deployment.directory = Path(directory)
            with self.assertRaisesRegex(RuntimeError, "Job execution Failed"):
                Finalization.execute(deployment, region, "events", probe=True)
        deployment.stop.assert_called_once_with(
            "containerapp", "job", "logs", "show",
            "--name", f"job-{region['prefix']}-events", "--resource-group", region["resourceGroup"],
            "--execution", "test", "--container", "worker",
            "--tail", "200", "--format", "text", "--subscription", SUB,
        )

    def test_failed_job_without_replicas_queries_environment_system_logs(self):
        deployment = self.runner(apply=True)
        region = deployment.regions[0]
        job_id = rid(region["resourceGroup"], "Microsoft.App/jobs", f"job-{region['prefix']}-events")
        customer_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        outputs = []
        deployment.emit = outputs.append

        def query(*args):
            if args[:2] == ("resource", "show") and args[args.index("--ids") + 1] == job_id:
                return {"properties": {
                    "provisioningState": "Succeeded",
                    "template": {"containers": [{"name": "worker", "env": []}]},
                }}
            if args[:3] == ("rest", "--method", "post"):
                return {"id": job_id + "/executions/failed"}
            if args[:3] == ("rest", "--method", "get"):
                return {"id": job_id + "/executions/failed", "properties": {"status": "Failed"}}
            if args[:2] == ("resource", "show") and args[args.index("--ids") + 1] == region["workspaceId"]:
                return {"properties": {"customerId": customer_id}}
            if args[:3] == ("monitor", "log-analytics", "query"):
                analytics = args[args.index("--analytics-query") + 1]
                self.assertIn(f"'{job_id.rsplit('/', 1)[1]}'", analytics)
                return [{"TimeGenerated": "2026-12-16T00:00:00Z", "Payload": "ErrImagePull"}]
            raise AssertionError(args)

        deployment.query.side_effect = query
        deployment.stop = Mock(return_value="No replicas found for execution")
        with tempfile.TemporaryDirectory() as directory:
            deployment.directory = Path(directory)
            with self.assertRaisesRegex(RuntimeError, "Job execution Failed"):
                Finalization.execute(deployment, region, "events", probe=True)
        self.assertTrue(any("ErrImagePull" in line for line in outputs))

    def test_execution_start_filters_unsupported_job_template_properties(self):
        deployment = self.runner(apply=True)
        region = deployment.regions[0]
        job_id = rid(region["resourceGroup"], "Microsoft.App/jobs", f"job-{region['prefix']}-events")
        payloads = []

        def query(*args):
            if args[:2] == ("resource", "show"):
                return {"properties": {
                    "provisioningState": "Succeeded",
                    "template": {
                        "containers": [{
                            "name": "worker",
                            "image": "registry/image@sha256:" + "a" * 64,
                            "command": ["python", "job.py"],
                            "args": ["events"],
                            "env": [{"name": "REPLICATION_ENABLED", "value": "false"}],
                            "resources": {"cpu": 0.5, "memory": "1Gi"},
                            "volumeMounts": [{"mountPath": "/tmp", "volumeName": "data"}],
                            "probes": [{"type": "Liveness"}],
                        }],
                        "volumes": [{"name": "data", "storageType": "EmptyDir"}],
                        "initContainers": [],
                    },
                }}
            if args[:3] == ("rest", "--method", "post"):
                body = Path(args[args.index("--body") + 1].removeprefix("@"))
                payloads.append(json.loads(body.read_text()))
                return {"id": job_id + "/executions/probe"}
            if args[:3] == ("rest", "--method", "get"):
                return {"id": job_id + "/executions/probe", "properties": {"status": "Succeeded"}}
            raise AssertionError(args)

        deployment.query.side_effect = query
        with tempfile.TemporaryDirectory() as directory:
            deployment.directory = Path(directory)
            Finalization.execute(deployment, region, "events", probe=True)
        self.assertEqual(set(payloads[0]), {"containers"})
        self.assertEqual(payloads[0]["containers"][0]["args"], ["probe"])
        self.assertEqual(
            set(payloads[0]["containers"][0]),
            {"name", "image", "command", "args", "env", "resources"},
        )

    def test_transient_unknown_execution_status_is_polled_to_completion(self):
        deployment = self.runner(apply=True)
        deployment.sleep = Mock()
        region = deployment.regions[0]
        job_id = rid(region["resourceGroup"], "Microsoft.App/jobs", f"job-{region['prefix']}-events")
        statuses = iter(("Unknown", "Running", "Succeeded"))

        def query(*args):
            if args[:2] == ("resource", "show"):
                return {"properties": {
                    "provisioningState": "Succeeded",
                    "template": {"containers": [{"name": "worker", "env": []}]},
                }}
            if args[:3] == ("rest", "--method", "post"):
                return {"id": job_id + "/executions/probe"}
            if args[:3] == ("rest", "--method", "get"):
                return {"id": job_id + "/executions/probe", "properties": {"status": next(statuses)}}
            raise AssertionError(args)

        deployment.query.side_effect = query
        with tempfile.TemporaryDirectory() as directory:
            deployment.directory = Path(directory)
            Finalization.execute(deployment, region, "events", probe=True)
        self.assertIn(region["side"] + "-probe", deployment.completed)

    def test_failed_inventory_is_persisted_and_does_not_finalize(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            parameters, targets, report = (root / name for name in ("parameters.json", "targets.json", "audit.json"))
            parameters.write_text(json.dumps(arm_parameters({"secretNames": ["selected"]})))
            targets.write_text("{}")
            with patch("audit_finalization.azure_json"), patch(
                "finalize_deployment.FinalizationAudit.run", side_effect=RuntimeError("Reader denied"),
            ), patch("finalize_deployment.Finalization") as finalize:
                self.assertEqual(main(["--parameters", str(parameters), "--targets", str(targets),
                                       "--subscription", SUB, "--report", str(report)]), 1)
                finalize.assert_not_called()
            self.assertEqual(json.loads(report.read_text())["error"], "Reader denied")


if __name__ == "__main__":
    unittest.main()
