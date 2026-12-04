@description('Audited existing regional dependencies. No identities, networks or environments are created.')
param local object
param remote object
param secretNames array
#disable-next-line secure-secrets-in-params // Name selection only.
param secretPrefix string
param replicateAllSecrets bool
param allowUnmanagedOverwrite bool
param enabled bool = false

var modes = ['events', 'reconcile']
var manual = {
  triggerType: 'Manual'
  manualTriggerConfig: { parallelism: 1, replicaCompletionCount: 1 }
}
var event = {
  triggerType: 'Event'
  eventTriggerConfig: {
    parallelism: 1
    replicaCompletionCount: 1
    scale: {
      minExecutions: 0
      maxExecutions: 1
      pollingInterval: 15
      rules: [
        {
          name: 'vault-events'
          type: 'azure-servicebus'
          identity: local.identityId
          metadata: {
            namespace: first(split(local.busNamespace, '.'))
            queueName: 'kv-events'
            messageCount: '1'
          }
        }
      ]
    }
  }
}
var schedule = {
  triggerType: 'Schedule'
  scheduleTriggerConfig: {
    parallelism: 1
    replicaCompletionCount: 1
    cronExpression: '*/5 * * * *'
  }
}

resource jobs 'Microsoft.App/jobs@2025-01-01' = [for (mode, index) in modes: {
  name: 'job-${local.prefix}-${mode}'
  location: local.location
  tags: { workload: 'mrkv-replication', 'mrkv-worker-owner': local.prefix }
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: { '${local.identityId}': {} }
  }
  properties: {
    environmentId: local.environmentId
    workloadProfileName: 'Consumption'
    configuration: union(enabled ? (index == 0 ? event : schedule) : manual, {
      replicaRetryLimit: 2
      replicaTimeout: 600
      registries: [{ server: local.registryServer, identity: local.identityId }]
    })
    template: {
      containers: [
        {
          name: 'worker'
          image: local.image
          command: ['python', 'job.py']
          args: [mode]
          resources: { cpu: json('0.5'), memory: '1Gi' }
          env: [
            { name: 'MRKV_JOB_NAME', value: 'job-${local.prefix}-${mode}' }
            { name: 'WORKER_CLIENT_ID', value: local.clientId }
            { name: 'SOURCE_VAULT_ID', value: local.vaultId }
            { name: 'SOURCE_VAULT_URI', value: local.vaultUri }
            { name: 'DESTINATION_VAULT_ID', value: remote.vaultId }
            { name: 'DESTINATION_VAULT_URI', value: remote.vaultUri }
            { name: 'COORDINATION_BLOB_URI', value: local.blobUri }
            { name: 'SERVICE_BUS_NAMESPACE', value: local.busNamespace }
            { name: 'SECRET_NAMES', value: string(secretNames) }
            { name: 'SECRET_PREFIX', value: secretPrefix }
            { name: 'REPLICATE_ALL_SECRETS', value: string(replicateAllSecrets) }
            { name: 'ALLOW_UNMANAGED_OVERWRITE', value: string(allowUnmanagedOverwrite) }
            { name: 'REPLICATION_ENABLED', value: string(enabled) }
          ]
        }
      ]
    }
  }
}]

output jobIds array = [for (mode, index) in modes: jobs[index].id]

var logFilter = 'ContainerAppConsoleLogs_CL | where Log_s startswith "MRKV " | extend report = parse_json(substring(Log_s, 5)) | where tostring(report.worker) startswith "job-${local.prefix}-"'
var alertQueries = [
  '${logFilter} | where report.outcome in ("failure", "source_missing", "expired", "near_expiry", "destination_only") or (report.outcome == "source_inactive" and report.destinationExists == false) or todouble(report.lagSeconds) > 60'
  '${logFilter} | where report.outcome == "reconciliation_complete" and toint(report.failures) == 0'
]

resource alerts 'Microsoft.Insights/scheduledQueryRules@2023-12-01' = [for index in range(0, 2): {
  name: 'alert-${local.prefix}-jobs-${index == 0 ? 'failure' : 'heartbeat'}'
  location: local.location
  kind: 'LogAlert'
  properties: {
    displayName: index == 0 ? 'Key Vault job failure, drift, expiry or replication lag' : 'Key Vault job reconciliation heartbeat missing'
    severity: 1
    enabled: enabled
    evaluationFrequency: 'PT5M'
    windowSize: index == 0 ? 'PT5M' : 'PT15M'
    scopes: [local.workspaceId]
    skipQueryValidation: true
    criteria: {
      allOf: [
        {
          query: alertQueries[index]
          timeAggregation: 'Count'
          operator: index == 0 ? 'GreaterThan' : 'LessThan'
          threshold: index == 0 ? 0 : 1
          failingPeriods: { numberOfEvaluationPeriods: 1, minFailingPeriodsToAlert: 1 }
        }
      ]
    }
    actions: { actionGroups: [local.actionGroupId] }
  }
}]
