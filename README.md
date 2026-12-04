# Private multi-region Key Vault secret replication

An original Bicep and Python implementation of asynchronous **current-secret-state
convergence** between independent Key Vaults in **East US** and **Central US**.
These regions are not paired with each other. Each retains its own Azure-managed
regional resiliency; this solution adds customer-controlled cross-region replication.

## Sample code disclaimer

Sample Code is provided for the purpose of illustration only and is not intended to be used in a production environment. THIS SAMPLE CODE AND ANY RELATED INFORMATION ARE PROVIDED "AS IS" WITHOUT WARRANTY OF ANY KIND, EITHER EXPRESSED OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE IMPLIED WARRANTIES OF MERCHANTABILITY AND/OR FITNESS FOR A PARTICULAR PURPOSE. We grant You a nonexclusive, royalty-free right to use and modify the Sample Code and to reproduce and distribute the object code form of the Sample Code, provided that. You agree: (i) to not use Our name, logo, or trademarks to market Your software product in which the Sample Code is embedded; (ii) to include a valid copyright notice on Your software product in which the Sample Code is embedded; and (iii) to indemnify, hold harmless, and defend Us and Our suppliers from and against any claims or lawsuits, including attorneys’ fees, that arise or result from the use or distribution of the Sample Code

The same notice is available in [DISCLAIMER.md](DISCLAIMER.md).

## Architecture diagram

![Two-region private Key Vault replication with Event Grid delivery exceptions and a fenced secondary worker](docs/images/architecture.svg)

[Architecture details and flow diagram](docs/architecture.md#solution-diagram) |
[Editable Excalidraw source](docs/images/architecture.excalidraw)
(open in [Microsoft Excalidraw](https://aka.ms/excalidraw)).

## Deployment paths

- [Audit and finalize into existing Container Apps environments](docs/deployment-finalization.md):
  reuse existing vaults, two existing regional worker identities and the existing
  provisioning identity; audit a partial deployment, preview four jobs, and
  explicitly deploy/verify/activate without creating identities or networking.
- [Bicep deployment](docs/deployment-bicep.md): subscription-scope deployment,
  private code publication, activation, and acceptance checks.
- [Azure Portal deployment](docs/deployment-portal.md): manually reproduce the
  same infrastructure and identity configuration without Bicep.
- [Contributor-only deployment](docs/deployment-contributor.md): reuse precreated
  worker identities and administrator-provisioned permissions, without IAM writes.
- [Delegated provisioning](docs/deployment-delegated.md): a Contributor supplies
  one precreated provisioning identity; keyless container jobs create workers
  and apply grants under that identity. Includes the
  [after-`-Apply` checklist](docs/deployment-delegated.md#after--apply-complete-and-test-the-deployment):
  verify, publish code, activate, wait for sync, and run acceptance tests.
- [Reuse existing VNets and private DNS](docs/existing-networks.md): deploy into
  existing regional VNets, subnets, and private DNS zones instead of creating
  new address space, or migrate a deployment that already created its own VNets.
- [Architecture and limitations](docs/architecture.md).
- [Use existing Key Vaults](docs/existing-vaults.md): independent new/existing selection,
  source filters, preserved vault settings, and protected destination collisions.
- [Operating, promoting, and recovering](docs/operations.md).
- [Troubleshooting](docs/troubleshooting.md).
- [Approved decisions](docs/architecture-decisions.md) and [Microsoft references](docs/references.md).
- [Local validation and scanner dispositions](docs/validation.md).

## What this implements

| Area | Configuration |
| --- | --- |
| Compute | Two Linux Python 3.12 Flex Consumption apps by default; alternatively four jobs in two existing Container Apps environments |
| Authority | One writer at a time; manually fenced promotion/failback |
| Replication | Selected current secret values/properties; unmanaged destination collisions rejected by default |
| Recovery | Initial/periodic reconciliation every five minutes; retry-safe lineage |
| Networking | Isolated VNets by default, [reused existing VNets and private DNS](docs/existing-networks.md), or the existing Files Container Apps environments through the [finalization path](docs/deployment-finalization.md) |
| Telemetry | Regional Log Analytics/Application Insights and private-only AMPLS by default; the existing Container Apps path explicitly adopts approved environment logging |
| Identity | Managed identities; vault access policies by default or per-vault RBAC; other services use RBAC; shared keys/local authentication disabled |

New solution-managed vaults default to **Vault access policy**. RBAC is an
independent opt-in for each vault; reused vaults keep their detected model,
including mixed RBAC/access-policy pairs. Microsoft recommends RBAC for stronger
separation of duties; this sample's policy default accommodates environments
that standardize on access policies. See [authorization and upgrade guidance](docs/deployment-bicep.md#vault-authorization).

**Not every hop uses Private Link.** Event Grid push delivery uses a system-assigned
identity and trusted-service exception on the Microsoft backbone. Event Grid
dead-letter writes use a similar explicit exception. No replicated secret value
is placed into an event, coordination blob, or application log.

Both workers and event routes start inactive. Publishing code or an immutable
container image does not enable replication. Activation is an explicit
deployment/configuration step after fencing, private-access probes, and initial
reconciliation.

## Configure parameters, not templates

Copy the appropriate example to `infra\parameters\deployment.local.bicepparam`
and edit only that file. Use `scripts\Deploy.ps1 -ParametersFile` with Azure CLI
2.75.0 or newer (2.76.0+ for delegated provisioning). Worker identities are created by default; supply
`primaryWorkerIdentityResourceId` and/or `secondaryWorkerIdentityResourceId`
to reuse existing identities. Do not supply principal/client IDs or edit Bicep
wiring. For Contributor-only operators, start with
`infra\parameters\contributor.example.bicepparam` and set `managePermissions = false`.
Administrators must first prepare both identities, vaults, system topics, and
their runtime grants; this mode does not create or change IAM permissions.
For active identity/grant creation by a separate provisioning identity, instead
start with `infra\parameters\delegated.example.bicepparam`, keep
`managePermissions = true`, and supply `provisioningIdentityResourceId`; the
provisioning identity may live in another subscription of the same tenant, and
no execution RG is needed. Administrators must pregrant its scoped authority.
Every run begins with a readiness report listing missing prerequisites and the
exact grants required. The supported
runner stages actual Bicep previews and waits for verified job completion; a
first-run preview explicitly defers stages whose prerequisites do not yet exist.
The runner discovers existing-vault/identity metadata and, in managed-permissions
mode, prior vault role-assignment names into temporary parameters,
then uses the same parameters for validation, preview, and an explicitly
authorized `-Apply`. Incomplete what-if coverage blocks deployment, including
`NestedDeploymentShortCircuited` diagnostics; there is no bypass switch.
See the [deployment procedure](docs/deployment-bicep.md#3-validate-preview-and-deploy-infrastructure).

## Demo objectives, not guarantees

The example targets up to 100 secrets and 10 updates/minute, healthy event-driven
convergence within 60 seconds, and manually controlled recovery within 30 minutes.
Reconciliation runs every five minutes and therefore does **not** meet a
60-second objective for metadata-only changes or missed events. Asynchronous
replication has nonzero, unbounded-under-outage RPO.

This repository has local validation, not a completed Azure deployment exercise.
Regional quota, subscription policy, startup, private publication, telemetry,
Portal parity, and recovery objectives require live validation. Such validation
does not change the sample-only, non-production scope stated above.

## Local checks

Use PowerShell from the repository root:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r .\src\replication\requirements.txt
.\.venv\Scripts\python.exe -m unittest discover -s .\tests\unit -v
az bicep build --file .\infra\main.bicep --outfile .\.build\main.json
az bicep build-params --file .\infra\parameters\example.bicepparam --outfile .\.build\parameters.json
```

Create `.build` first if it does not exist. No Azure credentials are needed for
unit tests or Bicep compilation. The smoke test is opt-in and creates retained
synthetic secrets; it never deletes them automatically.

## Provenance

Architectural inspiration:
[jclem2000/KeyVault-MultiRegion-Replication-Private](https://github.com/jclem2000/KeyVault-MultiRegion-Replication-Private).
The nested upstream clone is unchanged and excluded from this repository's Git
tracking. Its Python, Terraform, documentation, ZIP, and diagrams are not copied.
Use and distribution are subject to the [sample code disclaimer](DISCLAIMER.md).

Azure deployment, remote GitHub repository creation, commits, and pushing are
separate actions and are not performed by creating these local files.
