[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$SubscriptionId,
    [string]$ParametersFile = "$PSScriptRoot\..\infra\parameters\deployment.local.bicepparam",
    [Parameter(Mandatory)][string]$TargetsFile,
    [string]$ReportFile = "$PSScriptRoot\..\.build\finalization-audit.json",
    [string]$PythonExecutable = 'python',
    [switch]$Apply,
    [switch]$Activate
)
$ErrorActionPreference = 'Stop'
if ($Activate -and -not $Apply) { throw '-Activate requires -Apply.' }
Get-Command az, $PythonExecutable -ErrorAction Stop | Out-Null
$ParametersFile = (Resolve-Path $ParametersFile).Path
$TargetsFile = (Resolve-Path $TargetsFile).Path
$ReportFile = [System.IO.Path]::GetFullPath($ReportFile)
if ($ReportFile -in @($ParametersFile, $TargetsFile)) { throw 'ReportFile must not overwrite an input configuration.' }
$CompiledParameters = [System.IO.Path]::GetTempFileName()
try {
    & az bicep build-params --file $ParametersFile `
        --outfile $CompiledParameters --only-show-errors
    if ($LASTEXITCODE -ne 0) { throw 'Parameter compilation failed; no Azure changes attempted.' }
    $Arguments = @(
        "$PSScriptRoot\finalize_deployment.py", '--parameters', $CompiledParameters,
        '--targets', $TargetsFile, '--subscription', $SubscriptionId,
        '--report', $ReportFile
    )
    if ($Apply) { $Arguments += '--apply' }
    if ($Activate) { $Arguments += '--activate' }
    & $PythonExecutable @Arguments
    if ($LASTEXITCODE -ne 0) { throw "Audit/finalization incomplete. Review $ReportFile and the reported stage." }
} finally {
    Remove-Item -LiteralPath $CompiledParameters -Force
}
