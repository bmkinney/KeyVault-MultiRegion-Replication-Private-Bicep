# Audit and finalize an existing deployment with Container Apps Jobs

**Illustration only; not intended for production use.** See [DISCLAIMER.md](../DISCLAIMER.md).
This path has local tests, not live Azure qualification.

Use this path when vaults and the Key Vault deployment's storage/messaging already
exist, and the customer wants its replication workers in the **existing Files
Container Apps environments**. The original Function deployment remains available;
this is an explicit alternative, not a change to its defaults.

## Existing identities only

Supply these in the existing Key Vault Bicep parameter file:

- `primaryVaultResourceId` and `secondaryVaultResourceId`.
- `primaryWorkerIdentityResourceId` and `secondaryWorkerIdentityResourceId`:
  **two different, existing user-assigned managed identity ARM IDs**.
- `provisioningIdentityResourceId`: a third, existing provisioning UAMI, never
  attached to the runtime jobs.
- Explicit secret names/prefix or whole-vault opt-in. Preserve collision protection.

A UAMI is backed by a service principal. An app-registration client ID or service
principal object ID is **not** an attachable UAMI resource ID. No client secrets,
certificates, new managed identities, system-topic identities, role definitions,
role assignments, or vault access policies are created by this workflow.
Existing vault authorization models and grants remain unchanged.

The provisioner needs scoped deployment/job/alert permissions in both solution
groups, event-subscription write on both existing system topics, existing
environment read/join, runtime identity read/assign, and monitoring resource access.
The operator needs read/audit and `ProviderNoRbac` preview access, permission to
deploy/start/inspect/delete ACI in the existing execution group, attach the
provisioning identity, and read/start/read executions of the Container Apps Jobs
in both solution groups for runtime verification.
Starting jobs can exercise their available managed identities: restrict this
permission to trusted operators. No extra IAM administrator rights are needed
when all runtime grants are already established.

The runtime identities need source secret Get/List, destination Get/List/Set and
attribute update, coordination Blob read/write/lease, queue receiver/scaler access,
and registry image-pull permissions. Inventory does not prove effective grants,
including conditional assignments, policies, propagation or cross-subscription ACR
roles. Customers remediate gaps through their existing permissions process.

## 1. Configure target environments and image

Copy [finalization.example.json](../scripts/finalization.example.json) to
`.build/finalization.targets.json` and replace its placeholders:

- Both existing Files environment ARM IDs, in the configured primary/secondary regions.
- The existing workspaces those environments **actually log to**.
- Existing registry ARM ID and the replication image's immutable digest.
- `acceptEnvironmentLogging`: set `true` only after approving those environments'
  existing logging paths. They are not automatically the Function AMPLS path.

Optional `primaryResourceGroupName` / `secondaryResourceGroupName` disambiguate
multiple matching Key Vault solution groups. Normally the audit discovers exactly
one `rg-<workload>-p-<token>` / `rg-<workload>-s-<token>` pair.

Build [the worker image](../src/replication/Dockerfile) through the customer's
approved build/push/import process, using `src\replication` as its build context.
For example, on an authorized Docker runner:

```powershell
docker build -t '<registry>.azurecr.io/keyvault-replication:<release>' .\src\replication
docker push '<registry>.azurecr.io/keyvault-replication:<release>'
```

Resolve its digest and put `<registry>.azurecr.io/keyvault-replication@sha256:<digest>`
in the targets file. This workflow does not provision a registry/build service,
enable public registry access, or publish through Function SCM. Private registries
still need an authorized build/push path.

## 2. Run the read-only audit and previews

Requires Azure CLI 2.76.0+, Bicep, and Python with the existing scripts' requirements.
Use `-PythonExecutable` if `python` does not select the intended interpreter.

```powershell
.\scripts\Finalize-Deployment.ps1 -SubscriptionId '<subscription-id>' `
  -ParametersFile .\infra\parameters\deployment.local.bicepparam `
  -TargetsFile .\.build\finalization.targets.json `
  -PythonExecutable .\.venv\Scripts\python.exe
```

The default writes `.build/finalization-audit.json`, inventories dependencies and
previews the proposed job/route/alert changes. **It creates no Azure resources,
starts no jobs, changes no permissions, and retrieves no secret values.**
It may read the old Function's app settings solely to verify fencing; those
settings are not included in the report. Reports contain resource/identity IDs
and grant scopes: keep them within the customer's environment.

Audit outcomes:

- **BLOCKED:** wrong/missing identity type, missing dependencies, active old
  workers/routes/jobs, incompatible environment/workspace, unapproved logging,
  mutable image, incomplete operator prerequisites, or ambiguous resource ownership.
- **CHANGE:** two job resources per region, job-aware failure/heartbeat alerts,
  and creation of a fenced event subscription if absent. Existing topics must
  already have their identities; delivery grants must already be in place.
- **UNVERIFIED:** effective data-plane grants, DNS/routes from the target
  environment, registry pull, quota/policy and live telemetry delivery. Read-only
  ARM inventory cannot prove these. Provider previews and runtime checks remain gates.

Missing infrastructure is reported, not recreated. Correct its prerequisite
deployment separately. Keep the existing Functions stopped or fully fenced, all
solution event subscriptions muted, and any previously deployed new jobs Manual
and application-fenced with no running executions. Do not use the Function
`-MigrateNetwork` switch to move a Function into the Files subnet.

The audit reruns on **every** invocation; saved reports are evidence, not executable
deployment plans or authorization tokens. An audit can report blockers before an
image is available; complete previews require a valid digest and complete prerequisites.

## 3. Deploy and verify without activation

Repeat the same command with `-Apply`. The existing delegated ACI mechanism uses
the existing provisioning identity to preview/apply routes, jobs and alerts. Each
privileged deployment is independently checked for completion; ACI creation alone
is not success. The Files environments, subnets, jobs, registry and workspaces are
referenced, never redeployed.

Four Key Vault jobs are created:

| Region | Event worker | Reconciliation worker |
| --- | --- | --- |
| Primary | `job-<primary-prefix>-events` | `job-<primary-prefix>-reconcile` |
| Secondary | `job-<secondary-prefix>-events` | `job-<secondary-prefix>-reconcile` |

Both regions start with Manual triggers and application fencing. The caller then
starts a read-only probe in each environment using the event job's identity.
Probes check private DNS resolution, vault metadata list access, coordination
container access and queue peek. Image pull/start and execution exit status must
succeed. They do not consume messages, read secret values, or prove destination
write permissions. No new environment, VNet, subnet or private endpoint is created.

Existing endpoints must be reachable **from the Files environments**; endpoint
existence in an isolated Key Vault VNet is insufficient. Verify vault/Blob HTTPS
443 and Service Bus AMQP 5671 connectivity plus platform/registry egress. DNS must
resolve the selected dependencies to private addresses. Network gaps require
customer-approved remediation; the audit does not silently rewire DNS.

## 4. Explicitly activate

After review, repeat with **`-Apply -Activate`**. This:

1. Reruns the audit and deployment previews, keeping everything fenced.
2. Deploys/verifies both regional job configurations and repeats both probes.
3. Runs initial reconciliation in `authoritativeRegion` (default `primary`).
   This is the first step authorized to read/copy selected secret values.
4. Only after success enables that region's event trigger, five-minute schedule,
   job alerts and event route. The opposite region stays Manual and fenced.

The event worker receives one Service Bus message per execution, renews its lock,
validates the entire event batch, completes only after successful processing, and
abandons failures for retry/DLQ handling. Blob leases and destination lineage
remain in use. Job parallelism does not provide global writer fencing.

There is no atomic multi-region activation or automatic rollback. A failed stage
can leave earlier confirmed stages in place. The report lists them; inspect ARM
operations and running job executions before retrying. After partial activation
or when changing authority, explicitly fence the active job triggers/application,
mute its event route, and drain/stop executions before rerunning. Do not rerun
the original Function deployment with activation flags enabled after cutover.

Review `MRKV` console records in the existing environment workspace. New failure
and reconciliation-heartbeat alerts use the worker label in those records and
the existing Key Vault action groups. Verify actual log ingestion, notification
delivery, DLQ behavior, replication lag and manual recovery before acceptance.
The scale polling interval is 15 seconds, but cold starts/execution time mean the
60-second objective is **not guaranteed**. Standby write readiness needs a
separately approved failover exercise. Remove old Function resources only after
acceptance; this workflow performs no deletions of existing workload resources.
