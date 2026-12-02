param([Parameter(Mandatory=$true)][string]$ApiPath)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
if ($ApiPath -cnotmatch '^/(user|vps/[1-9][0-9]*|vps\?offset=0&limit=[12](&search=[0-9.]+)?)$') {exit 4}
try {
    $credential = $env:CLOUDOPS_RAK_CREDENTIAL_FILE
    if (-not $credential) { $credential = Join-Path $env:LOCALAPPDATA 'cloudops/rak-api-key.xml' }
    $secure = Import-Clixml -LiteralPath $credential
    $headers = @{'X-API-Key'=([PSCredential]::new('key',$secure)).GetNetworkCredential().Password; Accept='application/json'}
} catch {exit 3}
try {
    $res = Invoke-WebRequest -UseBasicParsing -TimeoutSec 10 -MaximumRedirection 0 -Method Get -Uri ('https://rak-api.raksmart.com/rakapi/v2'+$ApiPath) -Headers $headers
    if ($res.StatusCode -ne 200 -or $res.Headers['Content-Type'] -notmatch 'application/json' -or $res.Content.Length -gt 1048576) {exit 4}
    $body = $res.Content | ConvertFrom-Json
    if ($ApiPath -eq '/user') {
        $data = $body | Select-Object credit,credit_suffix
    } elseif ($ApiPath.StartsWith('/vps?')) {
        $data = @{services=@($body.services | ForEach-Object {if($_){$_ | Select-Object id}});count=$body.count;offset=$body.offset;limit=$body.limit}
    } else {
        $data = @{service=($body.service | Select-Object id,domainstatus,billingcycle,nextduedate);status=$body.status;interfaces=@($body.interfaces | ForEach-Object {if($_){$_ | Select-Object ip_address,floating_ips}})}
    }
    [Console]::WriteLine((ConvertTo-Json -InputObject $data -Depth 6 -Compress))
} catch {
    if ($_.Exception.Response -and [int]$_.Exception.Response.StatusCode -in 401,403) {exit 2}
    exit 4
} finally {
    $headers.Clear()
    $secure.Dispose()
}
