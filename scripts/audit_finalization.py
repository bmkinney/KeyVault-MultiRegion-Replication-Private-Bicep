"""Read-only inventory for migrating an existing deployment to existing ACA environments."""

import re
from datetime import datetime, timezone
from uuid import UUID
from urllib.parse import urlsplit

from check_vault_integration import azure_json, authorization_model, SECRET_NAME
from delegated_readiness import ASSIGN_ACTION, effective_permissions, permits

SIDES = ("primary", "secondary")
KINDS = {
    "identity": "Microsoft.ManagedIdentity/userAssignedIdentities",
    "environment": "Microsoft.App/managedEnvironments",
    "vault": "Microsoft.KeyVault/vaults",
    "storage": "Microsoft.Storage/storageAccounts",
    "bus": "Microsoft.ServiceBus/namespaces",
    "registry": "Microsoft.ContainerRegistry/registries",
    "workspace": "Microsoft.OperationalInsights/workspaces",
}


def resource_id(value, kind):
    match = re.fullmatch(
        r"/subscriptions/([^/]+)/resourceGroups/([^/]+)/providers/" + re.escape(kind) + r"/([^/]+)",
        value if isinstance(value, str) else "", re.IGNORECASE,
    )
    if not match:
        raise ValueError(f"Supply a full existing {kind} ARM resource ID; client/object IDs are not attachable identities")
    UUID(match[1])
    return match


def route_destination(route):
    properties = route.get("properties", route)
    destination = properties.get("deliveryWithResourceIdentity", {}).get("destination", {})
    return destination.get("properties", destination).get("resourceId", "")


class FinalizationAudit:
    def __init__(self, values, targets, subscription, query=azure_json):
        UUID(subscription)
        self.values, self.targets, self.subscription, self.query = values, targets, subscription, query
        self.checks, self.regions = [], []
        self.resources = {}
        self.tenant = None

    def record(self, name, status, detail):
        self.checks.append({"check": name, "status": status, "detail": detail})

    def attempt(self, name, operation):
        try:
            return operation()
        except (RuntimeError, ValueError, KeyError, TypeError) as error:
            self.record(name, "BLOCKED", str(error))
            return None

    def require(self, condition, message):
        if not condition:
            raise ValueError(message)

    def read(self, value, kind):
        match = resource_id(value, kind)
        if value.lower() in self.resources:
            return self.resources[value.lower()]
        account = self.query("account", "show", "--subscription", match[1])
        self.require(account["tenantId"].lower() == self.tenant, "Referenced resource is in another tenant")
        result = self.query("resource", "show", "--ids", value, "--subscription", match[1])
        self.require(result["id"].lower() == value.lower(), "Azure returned a different resource")
        state = result.get("properties", {}).get("provisioningState")
        self.require(state in (None, "Succeeded"), f"Resource is not ready: {value}: {state}")
        self.resources[value.lower()] = result
        self.record("Existing resource: " + value, "PASS", "Read successfully in the deployment tenant; no replacement planned")
        return result

    def identity(self, value):
        result = self.read(value, KINDS["identity"])
        props = result["properties"]
        for field in ("clientId", "principalId"):
            UUID(props[field])
        self.require(props["tenantId"].lower() == self.tenant, "Managed identity tenant differs from deployment tenant")
        return {"id": result["id"], "clientId": props["clientId"], "principalId": props["principalId"]}

    def operator_permissions(self, scope, actions):
        permissions = effective_permissions(self.query, scope)
        missing = [action for action in actions if not permits(permissions, action)]
        self.require(not missing, f"Operator lacks {', '.join(missing)} at {scope}")
        self.record("Operator permissions: " + scope, "PASS", "Required management actions are present; conditions/deny assignments still apply")

    def region(self, side, groups, registry):
        values = self.values
        workload = values.get("workload", "mrkv")
        short = "p" if side == "primary" else "s"
        override = self.targets.get(side + "ResourceGroupName")
        matches = [group["name"] for group in groups if re.fullmatch(
            rf"rg-{re.escape(workload)}-{short}-[a-z0-9]{{8}}", group["name"], re.IGNORECASE,
        ) and (not override or group["name"].lower() == override.lower())]
        self.require(len(matches) == 1, f"Cannot uniquely identify {side} solution group; set {side}ResourceGroupName in targets")
        group = matches[0]
        token = group.rsplit("-", 1)[1]
        prefix = group.removeprefix("rg-")
        base = f"/subscriptions/{self.subscription}/resourceGroups/{group}/providers"
        location = values.get(side + "Location", "eastus" if side == "primary" else "centralus")
        worker = self.identity(values.get(side + "WorkerIdentityResourceId", ""))
        environment = self.read(self.targets.get(side + "EnvironmentResourceId", ""), KINDS["environment"])
        self.require(environment["location"].lower().replace(" ", "") == location.lower().replace(" ", ""),
                     f"{side} environment must be in configured region {location}")
        props = environment["properties"]
        self.require(props.get("vnetConfiguration", {}).get("infrastructureSubnetId"),
                     "Existing environment is not integrated with a customer VNet")
        self.require(any(profile["name"] == "Consumption" and profile["workloadProfileType"] == "Consumption"
                         for profile in props.get("workloadProfiles", [])), "Existing environment needs a Consumption workload profile")
        logging = props.get("appLogsConfiguration", {})
        self.require(logging.get("destination") == "log-analytics", "Existing environment must already deliver console logs to Log Analytics")
        workspace = self.read(self.targets.get(side + "LogAnalyticsWorkspaceResourceId", ""), KINDS["workspace"])
        self.require(workspace["properties"]["customerId"].lower() ==
                     logging.get("logAnalyticsConfiguration", {}).get("customerId", "").lower(),
                     "Selected workspace does not match the existing Files environment logging destination")
        self.require(self.targets.get("acceptEnvironmentLogging") is True,
                     "Set acceptEnvironmentLogging=true only after approving the existing environment's logging path; it is not the Functions AMPLS path")
        vault = self.read(values.get(side + "VaultResourceId", ""), KINDS["vault"])
        self.require(vault["location"].lower().replace(" ", "") == location.lower().replace(" ", ""),
                     f"{side} vault location differs from configured {location}")
        self.require(vault["properties"].get("publicNetworkAccess") == "Disabled", "Existing vault must have public network access disabled")
        storage_id = f"{base}/Microsoft.Storage/storageAccounts/st{workload}{short}{token}run"
        deadletter_id = f"{base}/Microsoft.Storage/storageAccounts/st{workload}{short}{token}dl"
        bus_id = f"{base}/Microsoft.ServiceBus/namespaces/sb-{prefix}"
        storage = self.read(storage_id, KINDS["storage"])
        self.read(deadletter_id, KINDS["storage"])
        bus = self.read(bus_id, KINDS["bus"])
        self.require(storage["properties"].get("publicNetworkAccess") == "Disabled"
                     and storage["properties"].get("allowSharedKeyAccess") is False,
                     "Existing coordination storage must remain private and keyless")
        self.require(bus["properties"].get("publicNetworkAccess") == "Disabled"
                     and bus["properties"].get("disableLocalAuth") is True, "Existing Service Bus must remain private and keyless")
        self.query("resource", "show", "--ids", storage_id + "/blobServices/default/containers/coordination",
                   "--subscription", self.subscription)
        self.query("resource", "show", "--ids", bus_id + "/queues/kv-events", "--subscription", self.subscription)
        topics = self.query("eventgrid", "system-topic", "list", "--subscription", self.subscription)
        selected = [topic for topic in topics if (
            topic.get("source") or topic.get("properties", {}).get("source", "")
        ).lower() == vault["id"].lower()]
        topic_id = values.get(side + "SystemTopicResourceId", "")
        if topic_id:
            selected = [topic for topic in selected if topic["id"].lower() == topic_id.lower()]
        self.require(len(selected) == 1, "Exactly one existing system topic must match the selected vault")
        topic = selected[0]
        self.require(topic.get("identity", {}).get("principalId"), "Existing system topic needs its pre-established system identity; none will be created")
        subscriptions = self.query("eventgrid", "system-topic", "event-subscription", "list",
                                   "--system-topic-name", topic["name"], "--resource-group", topic["id"].split("/")[4],
                                   "--subscription", self.subscription)
        queue_id = bus_id + "/queues/kv-events"
        routes = [item for item in subscriptions if route_destination(item).lower() == queue_id.lower()]
        self.require(len(routes) <= 1, "Multiple event subscriptions target the solution queue; resolve duplicates first")
        if routes:
            route = routes[0]
            route_props = route.get("properties", route)
            self.require("mrkv-replication" in route_props.get("labels", []), "Refusing to modify an event subscription without the solution ownership label")
            self.require(route_props.get("filter", {}).get("subjectBeginsWith") == "__mrkv_inactive__/",
                         "Existing event route is active; explicitly fence it before finalization")
            route_name = route["name"].split("/")[-1]
        else:
            route_name = f"{workload}-{token}-secret-events"
            self.require(not any(item["name"].split("/")[-1].lower() == route_name.lower() for item in subscriptions),
                         "The proposed event subscription name is already in use by another route")
            self.record(side + " event route", "CHANGE", "Create a fenced subscription on the existing system topic; reuse its identity and existing delivery grants")
        inventory = self.query("resource", "list", "--resource-group", group, "--subscription", self.subscription)
        app_id = f"{base}/Microsoft.Web/sites/func-{prefix}"
        if any(item["id"].lower() == app_id.lower() for item in inventory):
            app = self.query("resource", "show", "--ids", app_id, "--subscription", self.subscription)
            settings = self.query("functionapp", "config", "appsettings", "list", "--name", f"func-{prefix}",
                                  "--resource-group", group, "--subscription", self.subscription)
            settings = {item["name"]: item.get("value", "") for item in settings}
            stopped = app.get("properties", {}).get("state") == "Stopped"
            fenced = settings.get("REPLICATION_ENABLED", "").lower() == "false" and all(
                settings.get("AzureWebJobs." + trigger + ".Disabled", "").lower() == "true"
                for trigger in ("Replicate", "Reconcile")
            )
            self.require(stopped or fenced, "Old Function is not verifiably fenced/stopped; do not allow concurrent old/new workers")
        for mode in ("events", "reconcile"):
            job_name = f"job-{prefix}-{mode}"
            existing = [item for item in inventory if item["type"].lower() == "microsoft.app/jobs"
                        and item["name"].lower() == job_name.lower()]
            if existing:
                self.require(existing[0].get("tags", {}).get("mrkv-worker-owner") == prefix,
                             f"Refusing to adopt unrelated job {job_name}")
                current = self.query("resource", "show", "--ids", existing[0]["id"], "--subscription", self.subscription)
                self.require(current["properties"]["configuration"]["triggerType"] == "Manual"
                             and all(any(variable.get("name") == "REPLICATION_ENABLED"
                                         and variable.get("value", "").lower() == "false"
                                         for variable in container.get("env", []))
                                     for container in current["properties"]["template"]["containers"]),
                             f"Job {job_name} must be application-fenced with a Manual trigger before finalization")
                executions = self.query("containerapp", "job", "execution", "list", "--name", job_name,
                                        "--resource-group", group, "--subscription", self.subscription)
                self.require(all(item.get("properties", {}).get("status") in ("Succeeded", "Failed", "Stopped")
                                 for item in executions), f"Job {job_name} has running or unknown executions; fence and drain it first")
        action_group_id = f"{base}/Microsoft.Insights/actionGroups/ag-{prefix}"
        action_group = self.query("resource", "show", "--ids", action_group_id, "--subscription", self.subscription)
        self.require(action_group["properties"].get("enabled") is True
                     and bool(action_group["properties"].get("emailReceivers")),
                     "Existing action group must be enabled and have a notification recipient before finalization")
        assignments = self.query("role", "assignment", "list", "--assignee", worker["principalId"], "--all",
                                 "--include-inherited", "--subscription", self.subscription,
                                 "--fill-principal-name", "false", "--fill-role-definition-name", "false")
        self.record(side + " identity grants", "UNVERIFIED",
                    {"principalId": worker["principalId"], "vaultAuthorization": authorization_model(vault["properties"]),
                     "assignments": [{key: assignment.get(key) for key in ("scope", "roleDefinitionId", "condition")}
                                     for assignment in assignments],
                     "required": ["Source secret Get/List", "Destination secret Get/List/Set/attribute update",
                                  "Coordination Blob read/write/lease", "Queue receive and scaler access",
                                  "Image pull from selected registry"],
                     "note": "Role inventory is not proof of effective data access; existing policies, conditions and propagation require runtime probes"})
        self.operator_permissions(environment["id"], ["Microsoft.App/managedEnvironments/read"])
        self.operator_permissions(
            f"/subscriptions/{self.subscription}/resourceGroups/{group}",
            ["Microsoft.App/jobs/read", "Microsoft.App/jobs/start/action", "Microsoft.App/jobs/executions/read"],
        )
        self.record(side + " network", "UNVERIFIED",
                    {"environmentSubnet": props["vnetConfiguration"]["infrastructureSubnetId"],
                     "existingPrivateEndpoints": [item["id"] for item in inventory
                                                  if item["type"].lower() == "microsoft.network/privateendpoints"],
                     "note": "Endpoint existence is not DNS/routing proof from the Files environment; activation probes run there"})
        self.record(side + " deployment", "CHANGE",
                    "Create two fenced jobs; reuse vault, identity, storage, messaging and environment; no identity/network creation")
        return {
            "side": side, "resourceGroup": group, "prefix": prefix, "location": location,
            "environmentId": environment["id"], "identityId": worker["id"], "clientId": worker["clientId"],
            "principalId": worker["principalId"], "vaultId": vault["id"], "vaultUri": vault["properties"]["vaultUri"],
            "storageId": storage_id, "blobUri": storage["properties"]["primaryEndpoints"]["blob"],
            "busId": bus_id, "busNamespace": urlsplit(bus["properties"]["serviceBusEndpoint"]).hostname,
            "queueId": queue_id, "topicId": topic["id"], "routeName": route_name,
            "deadletterStorageId": deadletter_id, "registryServer": registry["properties"]["loginServer"],
            "image": self.targets["containerImage"],
            "workspaceId": workspace["id"], "actionGroupId": action_group_id,
        }

    def run(self):
        unknown = set(self.targets) - {
            "registryResourceId", "containerImage", "acceptEnvironmentLogging",
            *(side + suffix for side in SIDES for suffix in
              ("EnvironmentResourceId", "ResourceGroupName", "LogAnalyticsWorkspaceResourceId")),
        }
        self.require(not unknown, "Unknown target configuration keys: " + ", ".join(sorted(unknown)))
        self.tenant = self.query("account", "show", "--subscription", self.subscription)["tenantId"].lower()
        self.require(bool(re.fullmatch(r"[a-z0-9]{3,8}", self.values.get("workload", "mrkv"))), "Invalid workload")
        names, prefix = self.values.get("secretNames", []), self.values.get("secretPrefix", "")
        self.require(isinstance(names, list) and all(isinstance(name, str) and SECRET_NAME.fullmatch(name) for name in names),
                     "secretNames must contain valid names")
        self.require(isinstance(prefix, str) and (not prefix or SECRET_NAME.fullmatch(prefix)), "Invalid secretPrefix")
        self.require(type(self.values.get("replicateAllSecrets", False)) is bool
                     and type(self.values.get("allowUnmanagedOverwrite", False)) is bool, "Selection/overwrite flags must be booleans")
        self.require(names or prefix or self.values.get("replicateAllSecrets") is True,
                     "Explicitly select names, a prefix or the whole existing vault")
        provisioner = self.attempt("Existing provisioning identity", lambda: self.identity(
            self.values.get("provisioningIdentityResourceId", "")))
        # Inspect the independently supplied resources even when another regional prerequisite is missing.
        for side in SIDES:
            self.attempt(side + " existing worker identity", lambda side=side: self.identity(
                self.values.get(side + "WorkerIdentityResourceId", "")))
            for suffix, kind in (("VaultResourceId", "vault"), ("EnvironmentResourceId", "environment"),
                                 ("LogAnalyticsWorkspaceResourceId", "workspace")):
                source = self.values if kind == "vault" else self.targets
                self.attempt(side + " " + kind, lambda side=side, suffix=suffix, kind=kind, source=source:
                             self.read(source.get(side + suffix, ""), KINDS[kind]))
        registry = self.attempt("Existing registry", lambda: self.read(
            self.targets.get("registryResourceId", ""), KINDS["registry"]))
        if registry:
            image = self.targets.get("containerImage", "")
            self.attempt("Immutable image", lambda: self.require(
                bool(re.fullmatch(re.escape(registry["properties"]["loginServer"]) + r"/[a-z0-9][a-z0-9._/-]*@sha256:[a-f0-9]{64}", image)),
                "containerImage must reference the selected registry and an immutable sha256 digest; build/push the image first"))
        groups = self.query("group", "list", "--subscription", self.subscription)
        if registry:
            for side in SIDES:
                region = self.attempt(side + " prerequisites", lambda side=side: self.region(side, groups, registry))
                if region:
                    self.regions.append(region)
        if len(self.regions) == 2:
            first, second = self.regions
            for field in ("identityId", "principalId", "vaultId", "environmentId"):
                self.attempt("Distinct regional " + field, lambda field=field: self.require(
                    first[field].lower() != second[field].lower(), f"Regional {field} values must differ"))
            if provisioner:
                self.attempt("Provisioning isolation", lambda: self.require(
                    all(item["principalId"].lower() != provisioner["principalId"].lower() for item in self.regions),
                    "Provisioning identity cannot be used by runtime jobs"))
        if provisioner:
            self.attempt("Provisioner attachment", lambda: self.operator_permissions(
                provisioner["id"], [ASSIGN_ACTION]))
            assignments = self.attempt("Provisioning identity grants", lambda: self.query(
                "role", "assignment", "list", "--assignee", provisioner["principalId"],
                "--all", "--include-inherited", "--subscription", self.subscription,
                "--fill-principal-name", "false", "--fill-role-definition-name", "false"))
            if assignments is not None:
                self.attempt("Provisioning identity grant presence", lambda: self.require(
                    bool(assignments), "Existing provisioner has no visible role assignments in the deployment subscription"))
                self.record("Provisioning authority", "UNVERIFIED", {
                    "assignments": [{key: assignment.get(key) for key in ("scope", "roleDefinitionId", "condition")}
                                    for assignment in assignments],
                    "required": ["Deployments, jobs and scheduled query alerts in both solution groups",
                                 "Event subscription writes on the selected existing system topics",
                                 "Read/join existing Container Apps environments",
                                 "Read/assign each existing runtime identity",
                                 "Read existing monitoring workspaces and action groups"],
                    "note": "No grants are created. Delegated Provider validation is rerun under this identity before each apply.",
                })
        execution_group = self.values.get("provisioningResourceGroupName") or (
            self.regions[0]["resourceGroup"] if self.regions else "")
        if execution_group:
            self.attempt("Existing execution group", lambda: self.query(
                "group", "show", "--name", execution_group, "--subscription", self.subscription))
            scope = f"/subscriptions/{self.subscription}/resourceGroups/{execution_group}"
            self.attempt("Provisioning execution permissions", lambda: self.operator_permissions(
                scope, ["Microsoft.Resources/deployments/write", "Microsoft.ContainerInstance/containerGroups/write"]))
        for namespace in ("Microsoft.App", "Microsoft.ContainerInstance", "Microsoft.Resources", "Microsoft.EventGrid",
                          "Microsoft.Insights"):
            self.attempt(namespace, lambda namespace=namespace: self.require(
                self.query("provider", "show", "--namespace", namespace, "--subscription", self.subscription)["registrationState"] == "Registered",
                f"Register {namespace} through the customer's approved process"))
        self.record("Remaining live gates", "UNVERIFIED",
                    "Image digest availability/pull, policy/quota, effective provisioner grants, queue scaling and telemetry/alert delivery require live validation")
        return {
            "schemaVersion": 1, "auditedAt": datetime.now(timezone.utc).isoformat(),
            "subscription": self.subscription, "checks": self.checks, "regions": self.regions,
            "provisioner": provisioner, "executionResourceGroup": execution_group,
            "readyForDeploymentPreview": len(self.regions) == 2 and not any(item["status"] == "BLOCKED" for item in self.checks),
            "runtimeVerified": False,
            "identityPolicy": "Existing identities only; missing resources/grants are blockers, never auto-created",
        }
