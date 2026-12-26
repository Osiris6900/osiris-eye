param([string]$Hostname = "osiris-eye")
$ErrorActionPreference = "Stop"
if ($Hostname -notmatch "^[a-z0-9-]+$") { throw "Invalid local hostname." }
$hostsPath = Join-Path $env:SystemRoot "System32\drivers\etc\hosts"
$entry = "127.0.0.1 $Hostname"
$current = Get-Content -LiteralPath $hostsPath -Raw
if ($current -notmatch "(?im)^\s*127\.0\.0\.1\s+$([regex]::Escape($Hostname))(\s|$)") {
  Add-Content -LiteralPath $hostsPath -Value ("`r`n" + $entry) -Encoding ascii
}
ipconfig /flushdns | Out-Null
Write-Output ("Local name ready: http://" + $Hostname + ":5173/")
