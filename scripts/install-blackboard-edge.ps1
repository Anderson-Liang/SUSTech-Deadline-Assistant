[CmdletBinding(SupportsShouldProcess)]
param(
    [Parameter(Mandatory)]
    [ValidatePattern('^[a-p]{32}$')]
    [string] $ExtensionId,
    [string] $GitExecutable
)

$ErrorActionPreference = 'Stop'
$hostName = 'edu.sustech.ddl_assistant'
$root = Split-Path -Parent $PSScriptRoot
$launcher = Join-Path $PSScriptRoot 'blackboard-native-host.cmd'
$manifestPath = Join-Path $root 'config/blackboard-native-host.local.json'
$gitConfigPath = Join-Path $root 'config/blackboard-git.local'
$registryPath = "HKCU:\Software\Microsoft\Edge\NativeMessagingHosts\$hostName"

if (-not (Test-Path -LiteralPath $launcher -PathType Leaf)) {
    throw 'The Blackboard native host launcher is missing.'
}
& python -c 'import sys; sys.exit(sys.version_info < (3, 11))'
if ($LASTEXITCODE -ne 0) {
    throw 'Python 3.11 or newer must be available through python on PATH.'
}

if (-not $GitExecutable) {
    $GitExecutable = (Get-Command git.exe -CommandType Application -ErrorAction SilentlyContinue |
        Select-Object -First 1).Source
}
if ($GitExecutable) {
    $gitFile = Get-Item -LiteralPath $GitExecutable
    if ($gitFile -isnot [System.IO.FileInfo] -or $gitFile.Name -ine 'git.exe' -or
        $gitFile.FullName -notmatch '^[a-zA-Z]:\\' -or $gitFile.FullName.Length -gt 4096) {
        throw 'GitExecutable must point to a local git.exe file.'
    }
    $GitExecutable = $gitFile.FullName
    & $GitExecutable --version | Out-Null
    if ($LASTEXITCODE -ne 0) {
        throw 'The selected Git executable could not run.'
    }
}

$manifest = [ordered]@{
    name = $hostName
    description = 'SUSTech Blackboard course mapping host'
    path = $launcher
    type = 'stdio'
    allowed_origins = @("chrome-extension://$ExtensionId/")
} | ConvertTo-Json

if ($PSCmdlet.ShouldProcess('Microsoft Edge for the current Windows user', 'Register the Blackboard native host')) {
    $utf8 = [System.Text.UTF8Encoding]::new($false)
    [System.IO.File]::WriteAllText($manifestPath, $manifest, $utf8)
    if ($GitExecutable) {
        [System.IO.File]::WriteAllText($gitConfigPath, $GitExecutable, $utf8)
    }
    New-Item -Path $registryPath -Force | Out-Null
    Set-Item -LiteralPath $registryPath -Value $manifestPath
    Write-Output 'Blackboard native host registered. Refresh the Blackboard calendar in Edge.'
}
