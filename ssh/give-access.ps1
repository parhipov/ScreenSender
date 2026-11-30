# Gives Claude Code on another computer SSH access to this PC in one step, and writes everything that
# computer needs into one file. Started by give-claude-access.bat in the repository root, or run from
# an elevated PowerShell:
#     powershell -ExecutionPolicy Bypass -File ssh\give-access.ps1 [-Port 22] [-Out <file>] [-NoTailscale] [-NoFunnel] [-NewKey]
# It sets up the SSH server (ssh\install-server.ps1), authorizes a key for Claude, and writes
# claude-access-<this PC>.json: the private key, the account, the addresses (LAN, Tailscale, public),
# the host keys. On the other computer, ssh\import-access.ps1 reads that file. The last steps install
# Tailscale and sign it in (a link and a QR code to log in with), then turn on Tailscale Funnel:
# ScreenSender at a public https link (https://<this PC>.<tailnet>.ts.net/) that opens in any browser,
# without Tailscale there and without port forwarding. Both go into the file. Closing the window there
# gives up only those steps; -NoTailscale skips both, -NoFunnel only Funnel. Run it again after
# changing ScreenSender's port or https, so Funnel follows.
# The file gives administrator access to this PC: carry it over privately and delete it afterwards.
# Safe to run again. The key stays the same while it is still authorized here (a copy is kept in
# %ProgramData%\ssh, readable by administrators only); -NewKey makes a new one, and the old one
# stops working: do that when the file may have leaked.

param(
    [int]$Port = 22,
    [string]$Out,
    [switch]$NoTailscale,
    [switch]$NoFunnel,
    [switch]$NewKey
)

$ErrorActionPreference = 'Stop'

$admin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $admin) { throw 'Run this from an elevated PowerShell (Run as administrator), or start give-claude-access.bat.' }

$repo = Split-Path $PSScriptRoot
$computer = [Environment]::MachineName
if (-not $Out) { $Out = Join-Path $repo "claude-access-$computer.json" }
$keyName = "claude-access@$computer".ToLower()
$utf8 = New-Object System.Text.UTF8Encoding($false)

$sshDir = Join-Path $env:ProgramData 'ssh'
$keyStore = Join-Path $sshDir 'claude-access_ed25519'

function Find-Keygen {
    @((Join-Path $env:SystemRoot 'System32\OpenSSH\ssh-keygen.exe'), (Join-Path $env:ProgramFiles 'OpenSSH\ssh-keygen.exe')) |
        Where-Object { Test-Path $_ } | Select-Object -First 1
}

function Find-Tailscale {
    @((Get-Command tailscale -ErrorAction SilentlyContinue).Source, "$env:ProgramFiles\Tailscale\tailscale.exe") |
        Where-Object { $_ -and (Test-Path $_) } | Select-Object -First 1
}

function Get-TailscaleStatus($exe) {
    try { return (& $exe status --json 2>$null) -join "`n" | ConvertFrom-Json } catch { return $null }
}

# ---- Tailscale: the last step (below), so whoever does not want it can close the window there and
# keep everything else. Install it before ScreenSender, so the certificate covers its address.

function Install-Tailscale {
    $arch = if ($env:PROCESSOR_ARCHITECTURE -eq 'ARM64') { 'arm64' } else { 'amd64' }
    $url = "https://pkgs.tailscale.com/stable/tailscale-setup-latest-$arch.msi"
    $msi = Join-Path ([IO.Path]::GetTempPath()) "tailscale-setup-$arch-$([Guid]::NewGuid().ToString('N')).msi"
    Write-Host "Downloading Tailscale ($url)..."
    curl.exe -fsSL --retry 3 --max-time 600 -o $msi $url
    if ($LASTEXITCODE -ne 0) { throw "could not download $url (curl exit $LASTEXITCODE)" }
    try {
        $signature = Get-AuthenticodeSignature $msi
        if ($signature.Status -ne 'Valid' -or $signature.SignerCertificate.Subject -notmatch '^CN=Tailscale Inc\.,') {
            throw "the download is not signed by Tailscale ($($signature.Status))"
        }
        Write-Host 'Installing Tailscale...'
        $run = Start-Process msiexec.exe -ArgumentList "/i `"$msi`" /qn /norestart" -Wait -PassThru
        if ($run.ExitCode -notin 0, 3010) { throw "its installer failed with code $($run.ExitCode)" }
    } finally {
        Remove-Item $msi -Force -ErrorAction SilentlyContinue
    }
}

function Connect-Tailscale {
    $exe = Find-Tailscale
    if (-not $exe) { Install-Tailscale; $exe = Find-Tailscale }
    if (-not $exe) { throw 'it did not install' }
    $status = $null
    for ($i = 0; $i -lt 60 -and -not $status.BackendState; $i++) {  # the service needs a moment after an install
        $status = Get-TailscaleStatus $exe
        if (-not $status.BackendState) { Start-Sleep -Milliseconds 500 }
    }
    if (-not $status.BackendState) { throw 'its service does not answer' }
    if ($status.BackendState -ne 'Running') {
        # Some ISPs freeze the control connection over port 80: the sign-in goes through, but the
        # network map never arrives and it stays "Logged out". Inside TLS on 443 it passes. Set
        # before signing in only, as it restarts the service.
        $envFile = Join-Path $env:ProgramData 'Tailscale\tailscaled-env.txt'
        $knob = 'TS_FORCE_NOISE_443=true'
        if (-not ((Test-Path $envFile) -and (Get-Content $envFile) -contains $knob)) {
            Add-Content -Path $envFile -Value $knob -Encoding ASCII
            Restart-Service Tailscale
            $status = $null
            for ($i = 0; $i -lt 60 -and -not $status.BackendState; $i++) {
                $status = Get-TailscaleStatus $exe
                if (-not $status.BackendState) { Start-Sleep -Milliseconds 500 }
            }
        }
    }
    if ($status.BackendState -eq 'Stopped') {
        # Signed in but turned off: no flags, so it starts with the settings it has.
        & $exe up
    } elseif ($status.BackendState -ne 'Running') {
        Write-Host ''
        Write-Host 'Sign this PC in to Tailscale. Open the link below (or scan the QR code) in any browser, on any' -ForegroundColor Yellow
        Write-Host 'device, and log in there with the Tailscale account this PC is to join; or send the link to the' -ForegroundColor Yellow
        Write-Host 'owner of that account and let them open it. This window waits until it is done.' -ForegroundColor Yellow
        & $exe up --unattended --qr
        if ($LASTEXITCODE -ne 0) { throw 'tailscale up failed' }
    }
    # Unattended: it keeps running while nobody is signed in to Windows.
    & $exe set --unattended
    for ($i = 0; $i -lt 30; $i++) {
        $status = Get-TailscaleStatus $exe
        if ($status.BackendState -eq 'Running' -and @($status.Self.TailscaleIPs).Count) { break }
        Start-Sleep -Milliseconds 500
    }
    if ($status.BackendState -ne 'Running') { throw "it is $($status.BackendState), not Running" }
}

function Get-TailscaleInfo {
    $exe = Find-Tailscale
    if (-not $exe) { return $null }
    $status = Get-TailscaleStatus $exe
    if (-not $status) { return $null }
    $info = [ordered]@{
        state = $status.BackendState
        address = @($status.Self.TailscaleIPs | Where-Object { $_ -match '^\d+\.' })[0]
        addresses = @($status.Self.TailscaleIPs)
        dns_name = "$($status.Self.DNSName)".TrimEnd('.')
        funnel = $null
    }
    if ($status.BackendState -ne 'Running') { $info.address = $null } else { $info.funnel = Get-FunnelUrl $exe }
    return $info
}

# ---- Funnel: ScreenSender at a public https link through Tailscale, for browsers without Tailscale

function Get-ScreenSenderRoot {
    # The installed copy (its task's folder), which may not be this clone.
    $task = Get-ScheduledTask -TaskName 'ScreenSender' -ErrorAction SilentlyContinue
    $dir = if ($task) { "$(@($task.Actions)[0].WorkingDirectory)" } else { '' }
    if ($dir -and (Test-Path (Join-Path $dir 'server.py'))) { return $dir }
    return $repo
}

function Get-FunnelTarget($root) {
    $port = 8005; $https = $false  # server.py's defaults
    foreach ($name in 'config.json', 'config.example.json') {
        $path = Join-Path $root $name
        if (-not (Test-Path $path)) { continue }
        try { $config = Get-Content $path -Raw -Encoding UTF8 | ConvertFrom-Json } catch { continue }
        if ($config.port) { $port = [int]$config.port }
        $https = [bool]$config.https
        break
    }
    # ScreenSender's own certificate is self-signed: Funnel takes it as it is (+insecure) and shows
    # visitors a real one of its own.
    if ($https) { return "https+insecure://127.0.0.1:$port" }
    return "http://127.0.0.1:$port"
}

function Get-FunnelUrl($exe) {
    try { $serve = (& $exe funnel status --json 2>$null) -join "`n" | ConvertFrom-Json } catch { return $null }
    if (-not $serve.AllowFunnel) { return $null }
    foreach ($entry in $serve.AllowFunnel.PSObject.Properties) {
        if ($entry.Value -and $entry.Name -match '^(.+):(\d+)$') {
            if ($Matches[2] -eq '443') { return "https://$($Matches[1])/" }
            return "https://$($Matches[1]):$($Matches[2])/"
        }
    }
    return $null
}

function Enable-Funnel($target) {
    # The first time in a Tailscale network it prints a link to allow Funnel there and waits for it.
    & (Find-Tailscale) funnel --bg --yes $target
    if ($LASTEXITCODE -ne 0) { throw "tailscale funnel failed (exit $LASTEXITCODE)" }
}

# ---- the key: kept while it is still authorized here, else made here; the file gives it to the other computer

$authorizedKeys = @()
$keysFile = Join-Path $sshDir 'administrators_authorized_keys'
if (Test-Path $keysFile) {
    $authorizedKeys = @([IO.File]::ReadAllLines($keysFile) | ForEach-Object { ($_.Trim() -split '\s+')[1] } | Where-Object { $_ })
}
function Test-Authorized($publicKey) { $publicKey -and $authorizedKeys -contains ("$publicKey".Trim() -split '\s+')[1] }

$privateKey = $publicKey = $null
if (-not $NewKey) {
    if ((Test-Path $keyStore) -and (Test-Path "$keyStore.pub")) {
        $candidate = [IO.File]::ReadAllText("$keyStore.pub").Trim()
        if (Test-Authorized $candidate) { $publicKey = $candidate; $privateKey = [IO.File]::ReadAllText($keyStore) }
    }
    if (-not $publicKey -and (Test-Path $Out)) {
        # A file from an earlier run, before the key was kept here.
        try {
            $earlier = Get-Content $Out -Raw -Encoding UTF8 | ConvertFrom-Json
            if ($earlier.private_key -and (Test-Authorized $earlier.public_key)) {
                $publicKey = "$($earlier.public_key)".Trim(); $privateKey = $earlier.private_key
            }
        } catch { }
    }
    if ($publicKey) { Write-Host "Claude's key: the one already given ($(($publicKey -split '\s+')[-1]))." }
}

if (-not $publicKey) {
    $keygen = Find-Keygen
    if (-not $keygen) {
        # The server install brings ssh-keygen when it comes from the MSI.
        & (Join-Path $PSScriptRoot 'install-server.ps1') -Port $Port
        $keygen = Find-Keygen
    }
    if (-not $keygen) {
        Write-Host 'Installing the OpenSSH client (for ssh-keygen)...'
        $client = Get-WindowsCapability -Online -Name 'OpenSSH.Client*' | Select-Object -First 1
        Add-WindowsCapability -Online -Name $client.Name | Out-Null
        $keygen = Find-Keygen
    }
    $temp = Join-Path ([IO.Path]::GetTempPath()) "screensender-key-$([Guid]::NewGuid().ToString('N'))"
    New-Item -ItemType Directory $temp | Out-Null
    try {
        $keyFile = Join-Path $temp 'key'
        # One argument string, so the empty passphrase survives every PowerShell version.
        $run = Start-Process $keygen -ArgumentList ('-q -t ed25519 -N "" -C "{0}" -f "{1}"' -f $keyName, $keyFile) `
            -Wait -NoNewWindow -PassThru
        if ($run.ExitCode -ne 0) { throw 'ssh-keygen failed.' }
        $privateKey = ([IO.File]::ReadAllText($keyFile) -replace "`r`n", "`n").TrimEnd() + "`n"
        $publicKey = [IO.File]::ReadAllText("$keyFile.pub").Trim()
    } finally {
        Remove-Item $temp -Recurse -Force -ErrorAction SilentlyContinue
    }
    Write-Host "Claude's key: a new one ($keyName); a key given earlier under that name stops working."
}

# ---- the SSH server, with that key (it replaces an earlier key of the same name)

& (Join-Path $PSScriptRoot 'install-server.ps1') -Port $Port -PublicKey $publicKey
Write-Host ''

# A copy of the key for the next run, readable by administrators and SYSTEM only, like the host keys:
# whoever can read it is an administrator here already. Restricted before anything is written into it.
foreach ($path in $keyStore, "$keyStore.pub") {
    [IO.File]::WriteAllText($path, '')
    icacls $path /inheritance:r /grant '*S-1-5-32-544:F' /grant '*S-1-5-18:F' | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "Could not set the permissions of $path" }
}
[IO.File]::WriteAllText($keyStore, $privateKey, $utf8)
[IO.File]::WriteAllText("$keyStore.pub", $publicKey + "`n", $utf8)

# ---- what the other computer needs to know

$hostKeys = @(foreach ($type in 'ed25519', 'ecdsa', 'rsa') {
    $path = Join-Path $sshDir "ssh_host_${type}_key.pub"
    try {
        $parts = ([IO.File]::ReadAllText($path).Trim() -split '\s+')
        "$($parts[0]) $($parts[1])"
    } catch { }
})

# Every address of every interface: Claude picks the routes from them later.
$defaultRoutes = @(Get-NetRoute -DestinationPrefix '0.0.0.0/0', '::/0' -ErrorAction SilentlyContinue)
$interfaces = @(Get-NetIPAddress -ErrorAction SilentlyContinue |
    Where-Object { $_.InterfaceAlias -notlike 'Loopback*' -and $_.IPAddress -ne '::1' -and $_.IPAddress -notlike '127.*' } |
    Group-Object InterfaceIndex | ForEach-Object {
        $index = [int]$_.Name
        $adapter = Get-NetAdapter -InterfaceIndex $index -IncludeHidden -ErrorAction SilentlyContinue
        $ips = $_.Group
        [ordered]@{
            name = $ips[0].InterfaceAlias
            description = $adapter.InterfaceDescription
            mac = $adapter.MacAddress
            status = "$($adapter.Status)"
            ipv4 = @($ips | Where-Object AddressFamily -eq 'IPv4' | ForEach-Object { "$($_.IPAddress)/$($_.PrefixLength)" })
            ipv6 = @($ips | Where-Object AddressFamily -eq 'IPv6' | ForEach-Object { "$($_.IPAddress -replace '%\d+$', '')/$($_.PrefixLength)" })
            gateways = @($defaultRoutes | Where-Object InterfaceIndex -eq $index | ForEach-Object NextHop |
                Where-Object { $_ -notin '0.0.0.0', '::' } | Select-Object -Unique)
            dns = @(Get-DnsClientServerAddress -InterfaceIndex $index -ErrorAction SilentlyContinue | ForEach-Object ServerAddresses)
            default_route = [bool]($defaultRoutes | Where-Object InterfaceIndex -eq $index)
        }
    })
# The LAN addresses to reach this PC by: IPv4 on interfaces with a real gateway (a router), not a VPN's.
$lan = @($defaultRoutes | Where-Object { $_.AddressFamily -eq 'IPv4' -and $_.NextHop -ne '0.0.0.0' } |
    Sort-Object RouteMetric | ForEach-Object {
        $route = $_
        Get-NetIPAddress -InterfaceIndex $route.InterfaceIndex -AddressFamily IPv4 -ErrorAction SilentlyContinue |
            Where-Object { $_.IPAddress -notlike '169.254.*' } | ForEach-Object {
                [ordered]@{ address = $_.IPAddress; prefix = $_.PrefixLength; interface = $route.InterfaceAlias; gateway = $route.NextHop }
            }
    })
# A VPN that takes all traffic adds 0.0.0.0/1 and 128.0.0.0/1; the public address seen is then its exit.
$fullVpn = [bool](Get-NetRoute -DestinationPrefix '0.0.0.0/1' -AddressFamily IPv4 -ErrorAction SilentlyContinue)

$tailscale = Get-TailscaleInfo

# ---- public addresses

function Get-TraceIp($url, [string[]]$curlArgs = @()) {
    $ip = $null
    try {
        $trace = curl.exe -s --max-time 8 @curlArgs $url
        $ip = (($trace | Where-Object { $_ -like 'ip=*' }) -replace '^ip=', '' | Select-Object -First 1)
    } catch { }
    if ($ip) { return [string]$ip }
    return $null
}

function Get-RouterWanIp($localAddress) {
    # UPnP: the router's own WAN address. A private or 100.64.0.0/10 one means the provider's CGNAT.
    try {
        $udp = New-Object Net.Sockets.UdpClient (New-Object Net.IPEndPoint ([Net.IPAddress]::Parse($localAddress)), 0)
        $udp.Client.ReceiveTimeout = 2500
        $search = "M-SEARCH * HTTP/1.1`r`nHOST: 239.255.255.250:1900`r`nMAN: `"ssdp:discover`"`r`nMX: 2`r`n" +
                  "ST: urn:schemas-upnp-org:device:InternetGatewayDevice:1`r`n`r`n"
        $bytes = [Text.Encoding]::ASCII.GetBytes($search)
        [void]$udp.Send($bytes, $bytes.Length, '239.255.255.250', 1900)
        $locations = @()
        $deadline = (Get-Date).AddSeconds(3)
        while ((Get-Date) -lt $deadline) {
            $from = New-Object Net.IPEndPoint ([Net.IPAddress]::Any, 0)
            try { $reply = [Text.Encoding]::ASCII.GetString($udp.Receive([ref]$from)) } catch { break }
            if ($reply -match '(?im)^LOCATION:\s*(\S+)') { $locations += $Matches[1] }
        }
        $udp.Close()
        foreach ($location in ($locations | Select-Object -Unique)) {
            $xml = [xml](curl.exe -s --max-time 5 $location | Out-String)
            foreach ($service in $xml.SelectNodes("//*[local-name()='service']")) {
                $type = $service.serviceType
                if ($type -notmatch 'WAN(IP|PPP)Connection') { continue }
                $body = '<?xml version="1.0"?><s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" ' +
                        's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body>' +
                        "<u:GetExternalIPAddress xmlns:u=`"$type`"/></s:Body></s:Envelope>"
                $answer = Invoke-WebRequest -UseBasicParsing -Method Post -TimeoutSec 5 -Body $body `
                    -Uri (New-Object Uri ([Uri]$location), $service.controlURL) -ContentType 'text/xml; charset="utf-8"' `
                    -Headers @{ SOAPAction = "`"$type#GetExternalIPAddress`"" }
                if ($answer.Content -match '<NewExternalIPAddress>([^<]+)<') { return $Matches[1] }
            }
        }
    } catch { }
}

function Test-PrivateIp($ip) {
    $ip -match '^(10\.|192\.168\.|172\.(1[6-9]|2\d|3[01])\.|100\.(6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.)'
}

$publicV4 = Get-TraceIp 'https://1.1.1.1/cdn-cgi/trace'
$publicV6 = Get-TraceIp 'https://[2606:4700:4700::1111]/cdn-cgi/trace' @('-6')
$publicV4WithoutVpn = $null
if ($fullVpn -and $lan) {
    # Ask once more past the VPN, through the router: a host route to 1.0.0.1, removed right after.
    $gateway = Get-NetRoute -DestinationPrefix '0.0.0.0/0' -AddressFamily IPv4 |
        Where-Object NextHop -ne '0.0.0.0' | Sort-Object RouteMetric | Select-Object -First 1
    try {
        New-NetRoute -DestinationPrefix '1.0.0.1/32' -InterfaceIndex $gateway.InterfaceIndex -NextHop $gateway.NextHop `
            -RouteMetric 1 -PolicyStore ActiveStore -ErrorAction Stop | Out-Null
        $publicV4WithoutVpn = Get-TraceIp 'https://1.0.0.1/cdn-cgi/trace'
    } catch {
    } finally {
        Remove-NetRoute -DestinationPrefix '1.0.0.1/32' -InterfaceIndex $gateway.InterfaceIndex -Confirm:$false -ErrorAction SilentlyContinue
    }
}
$routerWan = if ($lan) { Get-RouterWanIp $lan[0].address } else { $null }

# The PC's own internet address, past any VPN.
$publicIp = if ($fullVpn) { $publicV4WithoutVpn } else { $publicV4 }
if (-not $publicIp -and $routerWan -and -not (Test-PrivateIp $routerWan)) { $publicIp = $routerWan }
$ownAddresses = @(Get-NetIPAddress -ErrorAction SilentlyContinue | ForEach-Object { $_.IPAddress -replace '%\d+$', '' })
$publicOnThisPc = [bool]($publicIp -and $ownAddresses -contains $publicIp)
$cgnat = $null
if ($routerWan) { $cgnat = [bool]((Test-PrivateIp $routerWan) -or ($publicIp -and $routerWan -ne $publicIp)) }
$public = [ordered]@{
    ipv4 = $publicV4
    ipv4_without_vpn = $publicV4WithoutVpn
    ipv6 = $publicV6
    ipv6_on_this_pc = [bool]($publicV6 -and $ownAddresses -contains $publicV6)
    router_wan_ipv4 = $routerWan
    behind_cgnat = $cgnat
}

$os = Get-CimInstance Win32_OperatingSystem
$screenSender = [bool](Get-ScheduledTask -TaskName 'ScreenSender' -ErrorAction SilentlyContinue)
$screenSenderRoot = Get-ScreenSenderRoot

$access = [ordered]@{
    format = 'screensender-access/1'
    created = (Get-Date).ToString('o')
    computer = $computer
    user = $env:USERNAME
    account = [Security.Principal.WindowsIdentity]::GetCurrent().Name
    os = "$($os.Caption) $($os.Version)"
    port = $Port
    key_name = $keyName
    private_key = $privateKey
    public_key = $publicKey
    host_keys = $hostKeys
    lan = $lan
    tailscale = $tailscale
    public_ip = $publicIp
    public_ip_on_this_pc = $publicOnThisPc
    full_tunnel_vpn = $fullVpn
    public = $public
    interfaces = $interfaces
    repo = $screenSenderRoot  # the installed copy: its CLAUDE.md and runtime\ are what Claude needs
    screensender_installed = $screenSender
}
function Save-Access {
    # Readable by this user and administrators only, set before the key goes in.
    $me = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
    [IO.File]::WriteAllText($Out, '')
    icacls $Out /inheritance:r /grant "*${me}:F" /grant '*S-1-5-32-544:F' | Out-Null
    [IO.File]::WriteAllText($Out, ($access | ConvertTo-Json -Depth 5), $utf8)
}

function Show-Tailscale {
    if ($access.tailscale.address) {
        Write-Host "Tailscale: $($access.tailscale.addresses -join ', ') $($access.tailscale.dns_name)"
        Write-Host '           In https://login.tailscale.com/admin/machines choose "Disable key expiry" for this PC,' -ForegroundColor Yellow
        Write-Host '           or it drops out of Tailscale in about six months.' -ForegroundColor Yellow
    } elseif ($NoTailscale) {
        Write-Host 'Tailscale: skipped (-NoTailscale).'
    } else {
        Write-Host 'Tailscale: not signed in. For access from anywhere without router setup, run this again' -ForegroundColor Yellow
        Write-Host '           and sign in when it asks.' -ForegroundColor Yellow
    }
}

Save-Access

# ---- summary

Write-Host '==== Claude access is ready ====' -ForegroundColor Green
Write-Host "File:     $Out"
Write-Host "Account:  $env:USERNAME on $computer, SSH port $Port"
foreach ($interface in $interfaces | Where-Object status -eq 'Up') {
    # The file has them all; here only the ones that can carry a connection.
    $addresses = @($interface.ipv4 | Where-Object { $_ -notlike '169.254.*' }) + @($interface.ipv6 | Where-Object { $_ -notlike 'fe80:*' })
    if ($addresses) { Write-Host ("Interface: {0}: {1}" -f $interface.name, ($addresses -join ', ')) }
}
$tailscaleDone = $NoTailscale -or $access.tailscale.address
if ($tailscaleDone) {
    # Signed in already: only make sure it keeps running while nobody is signed in to Windows.
    if (-not $NoTailscale) { & (Find-Tailscale) set --unattended }
    Show-Tailscale
}
if ($publicV4) { Write-Host "Public IPv4: $publicV4$(if ($fullVpn) { ' (the VPN''s exit)' })" }
if ($publicV4WithoutVpn) { Write-Host "Public IPv4 past the VPN: $publicV4WithoutVpn" }
if ($publicV6) { Write-Host "Public IPv6: $publicV6$(if ($public.ipv6_on_this_pc) { ' (on this PC)' })" }
if ($routerWan) { Write-Host "Router WAN: $routerWan$(if ($cgnat) { ' (provider CGNAT: port forwarding cannot help)' })" }
if ($publicIp) {
    $how = if ($publicOnThisPc) { 'on this PC itself: reachable directly' }
           elseif ($cgnat) { 'shared by the provider: not reachable from outside' }
           else { 'the router''s: needs a port forwarded to this PC' }
    Write-Host "This PC on the internet: $publicIp ($how)"
}
Write-Host ''
Write-Host 'Give this file to Claude on the other computer, privately (not by e-mail or chat).' -ForegroundColor Yellow
Write-Host 'It gives administrator access to this PC. Delete it here once it has been copied.' -ForegroundColor Yellow

# ---- the last step: Tailscale. SSH and the file are done: closing the window here gives up Tailscale only.

if (-not $tailscaleDone) {
    Write-Host ''
    Write-Host '==== Last step: Tailscale, a way in from anywhere without router setup ====' -ForegroundColor Green
    Write-Host 'Not wanted? Close this window now: SSH and the file above are ready without it.'
    try {
        Connect-Tailscale
        $access.tailscale = Get-TailscaleInfo
        Save-Access
        Write-Host ''
        Write-Host "Tailscale is on; its address is in $Out now."
    } catch {
        Write-Host "Tailscale: $($_.Exception.Message)." -ForegroundColor Yellow
    }
    Show-Tailscale
}

# ---- and Funnel, once Tailscale runs. Done again on every run: cheap once allowed, and it follows a
# changed port or https.

if ($access.tailscale.address -and -not ($NoFunnel -or $NoTailscale)) {
    $target = Get-FunnelTarget $screenSenderRoot
    if (-not $access.tailscale.funnel) {
        Write-Host ''
        Write-Host '==== Tailscale Funnel: ScreenSender at a public link, for any browser ====' -ForegroundColor Green
        Write-Host 'If a link appears below, the owner of the Tailscale account opens it and allows Funnel; this' -ForegroundColor Yellow
        Write-Host 'window waits for that. Not wanted? Close the window now: everything above is done.' -ForegroundColor Yellow
    }
    try {
        Enable-Funnel $target
        $access.tailscale = Get-TailscaleInfo
        Save-Access
        if (-not $access.tailscale.funnel) { throw 'it is not on after all' }
        Write-Host "ScreenSender for any browser: $($access.tailscale.funnel) (Tailscale Funnel -> $target)" -ForegroundColor Green
        Write-Host '           Open to the whole internet, like a forwarded port: only the ScreenSender password guards it.'
    } catch {
        Write-Host "Funnel: $($_.Exception.Message)." -ForegroundColor Yellow
    }
}
