"""Audit first, then explicitly finalize existing-only ACA jobs using the existing provisioner."""

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

from audit_finalization import FinalizationAudit
from deploy_delegated import DelegatedDeployment


class Finalization(DelegatedDeployment):
    def __init__(self, document, report, *, activate=False, **kwargs):
        super().__init__(document, report["subscription"], "eastus", **kwargs)
        self.report, self.activate = report, activate
        self.provisioner = report["provisioner"]
        self.provisioner_id = self.provisioner["id"]
        self.execution_group = report["executionResourceGroup"]
        self.regions = report["regions"]

    def job_values(self, index, enabled=False):
        return {
            "local": self.regions[index], "remote": self.regions[1 - index],
            "secretNames": self.values.get("secretNames", []),
            "secretPrefix": self.values.get("secretPrefix", ""),
            "replicateAllSecrets": self.values.get("replicateAllSecrets", False),
            "allowUnmanagedOverwrite": self.values.get("allowUnmanagedOverwrite", False),
            "enabled": enabled,
        }

    def routes(self, enabled_side=None):
        for region in self.regions:
            self.privileged("modules/event-routing.bicep", {
                "topicName": region["topicId"].split("/")[-1], "queueId": region["queueId"],
                "deadletterStorageId": region["deadletterStorageId"],
                "enabled": region["side"] == enabled_side, "subscriptionName": region["routeName"],
            }, region["topicId"].split("/")[4], region["side"] + "-job-route")

    def execute(self, region, mode, *, probe=False):
        job_name = f"job-{region['prefix']}-{mode}"
        job_id = f"/subscriptions/{self.subscription}/resourceGroups/{region['resourceGroup']}/providers/Microsoft.App/jobs/{job_name}"
        job = self.query("resource", "show", "--ids", job_id, "--subscription", self.subscription)
        properties = job["properties"]
        if properties.get("provisioningState") != "Succeeded":
            raise RuntimeError(f"{job_name}: deployment did not produce a ready job")
        source_containers = properties["template"].get("containers", [])
        if len(source_containers) != 1 or source_containers[0].get("name") != "worker":
            raise ValueError("Unexpected job container template")
        source = source_containers[0]
        allowed = ("args", "command", "env", "image", "name", "resources")
        container = {key: source[key] for key in allowed if key in source}
        container = json.loads(json.dumps(container))
        container["args"] = ["probe" if probe else mode]
        if not probe:
            for variable in container["env"]:
                if variable["name"] == "REPLICATION_ENABLED":
                    variable["value"] = "true"
        body = self.directory / f"{uuid4().hex}-execution.json"
        body.write_text(json.dumps({"containers": [container]}), encoding="utf-8")
        execution = self.query(
            "rest", "--method", "post", "--url",
            f"https://management.azure.com{job_id}/start?api-version=2025-01-01",
            "--body", "@" + str(body), "--subscription", self.subscription,
        )
        execution_id = execution.get("id", "")
        if not re.fullmatch(re.escape(job_id) + r"/executions/[^/]+", execution_id, re.IGNORECASE):
            raise ValueError("Job start did not return the expected execution resource ID; inspect submitted executions")
        deadline = self.clock() + self.timeout
        while self.clock() < deadline:
            result = self.query("rest", "--method", "get", "--url",
                                f"https://management.azure.com{execution_id}?api-version=2025-01-01",
                                "--subscription", self.subscription)
            if result.get("id", "").lower() != execution_id.lower():
                raise ValueError("Azure returned a different job execution")
            status = result.get("properties", {}).get("status")
            if status == "Succeeded":
                self.completed.append(region["side"] + ("-probe" if probe else "-initial-reconciliation"))
                self.emit(f"Verified job execution: {execution_id}")
                return
            if status in ("Failed", "Stopped"):
                try:
                    logs = self.stop(
                        "containerapp", "job", "logs", "show",
                        "--name", job_name, "--resource-group", region["resourceGroup"],
                        "--execution", execution_id.rsplit("/", 1)[1], "--container", "worker",
                        "--tail", "200", "--format", "text", "--subscription", self.subscription,
                    )
                except (RuntimeError, ValueError, TypeError, OSError, subprocess.SubprocessError) as log_error:
                    self.emit(f"Could not retrieve job execution logs: {log_error}")
                else:
                    self.emit(logs or "Job failed without console output; inspect Container Apps system events.")
                self.system_job_diagnostics(region, job_name, execution_id)
                raise RuntimeError(f"Job execution {status}: {execution_id}; inspect console/system logs")
            if status not in ("Running", "Processing", "Pending", "Starting", "Unknown", "Degraded"):
                raise ValueError(f"Unknown job execution state {status}: {execution_id}")
            self.sleep(min(5, max(0, deadline - self.clock())))
        raise TimeoutError(f"Job deadline exceeded: {execution_id}; execution may still run; inspect before retrying")

    def system_job_diagnostics(self, region, job_name, execution_id):
        workspace_id = region.get("workspaceId")
        if not workspace_id:
            self.emit("Container Apps system logs unavailable: no workspace ID was audited for this environment.")
            return
        execution_name = execution_id.rsplit("/", 1)[1]
        try:
            workspace = self.query(
                "resource", "show", "--ids", workspace_id, "--subscription", workspace_id.split("/")[2],
            )
            customer_id = workspace["properties"]["customerId"]
            query = (
                "ContainerAppSystemLogs_CL\n"
                "| where TimeGenerated > ago(2h)\n"
                f"| extend Payload = tostring(pack_all())\n"
                f"| where Payload contains '{job_name}' or Payload contains '{execution_name}'\n"
                "| project TimeGenerated, Payload\n"
                "| order by TimeGenerated asc"
            )
            result = self.query(
                "monitor", "log-analytics", "query", "--workspace", customer_id, "--analytics-query", query,
            )
            records = result if isinstance(result, list) else (
                result.get("value") or result.get("tables") or []
            )
            if records:
                self.emit("Container Apps system diagnostics: " + json.dumps(records, separators=(",", ":")))
            else:
                self.emit("Container Apps system query returned no matching records; inspect environment system events in the portal.")
        except (RuntimeError, ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError, StopIteration) as error:
            self.emit(f"Could not retrieve Container Apps system diagnostics: {error}")

    def _run(self):
        if not self.report["readyForDeploymentPreview"]:
            raise ValueError("Audit contains blockers; nothing will be deployed")
        if tuple(int(part) for part in self.query("version")["azure-cli"].split(".")[:3]) < (2, 76, 0):
            raise ValueError("Delegated finalization requires Azure CLI 2.76.0 or newer")
        if type(self.timeout) is not int or not 120 <= self.timeout <= 7200:
            raise ValueError("provisioningTimeoutSeconds must be between 120 and 7200")
        authoritative = self.values.get("authoritativeRegion", "primary")
        if authoritative not in ("primary", "secondary"):
            raise ValueError("Invalid authoritativeRegion")
        # Routes stay muted while both regional workers are deployed and verified.
        self.routes()
        for index, region in enumerate(self.regions):
            self.privileged("modules/container-jobs.bicep", self.job_values(index), region["resourceGroup"],
                             region["side"] + "-container-jobs")
        if not self.apply:
            self.emit("Audit and deployment previews complete. No compute was started and no Azure resources changed.")
            return
        for region in self.regions:
            self.execute(region, "events", probe=True)
        self.report["connectivityProbesVerified"] = True
        if not self.activate:
            self.emit("Four jobs deployed and read-only probes succeeded. Jobs/routes remain fenced. Rerun -Apply -Activate after review.")
            return
        active_index = next(index for index, region in enumerate(self.regions) if region["side"] == authoritative)
        active = self.regions[active_index]
        self.execute(active, "reconcile")
        self.report["initialReconciliationVerified"] = True
        self.privileged("modules/container-jobs.bicep", self.job_values(active_index, True),
                         active["resourceGroup"], authoritative + "-activate-jobs")
        self.routes(authoritative)
        self.report["runtimeVerified"] = True
        self.emit("Delegated finalization and initial reconciliation completed; only " + authoritative + " is active.")
        self.report["activatedRegion"] = authoritative


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--parameters", required=True)
    parser.add_argument("--targets", required=True)
    parser.add_argument("--subscription", required=True)
    parser.add_argument("--report", required=True)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--activate", action="store_true")
    args = parser.parse_args(argv)
    report = {"schemaVersion": 1, "readyForDeploymentPreview": False, "runtimeVerified": False, "checks": []}
    deployment = None
    output = Path(args.report)
    # Never overwrite the source configuration with a report.
    if output.resolve() in (Path(args.parameters).resolve(), Path(args.targets).resolve()):
        parser.error("--report must differ from the input configuration paths")
    try:
        if args.activate and not args.apply:
            raise ValueError("--activate requires --apply")
        document = json.loads(Path(args.parameters).read_text(encoding="utf-8-sig"))
        targets = json.loads(Path(args.targets).read_text(encoding="utf-8-sig"))
        values = {key: item["value"] for key, item in document["parameters"].items()}
        report = FinalizationAudit(values, targets, args.subscription).run()
        for check in report["checks"]:
            print(f"{check['status']}: {check['check']}: {check['detail']}")
        if not report["readyForDeploymentPreview"]:
            raise ValueError("Audit found prerequisites requiring customer action; no Azure changes attempted")
        deployment = Finalization(document, report, apply=args.apply, activate=args.activate)
        deployment.run()
        return 0
    except (RuntimeError, ValueError, KeyError, TypeError, OSError, TimeoutError, subprocess.TimeoutExpired) as error:
        report["error"] = str(error)
        print("Not complete: " + str(error), file=sys.stderr)
        return 1
    finally:
        if deployment:
            report["completedStages"] = deployment.completed
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        print(f"Audit report: {output.resolve()}")


if __name__ == "__main__":
    raise SystemExit(main())
