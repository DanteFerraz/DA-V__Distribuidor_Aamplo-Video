# DA-V — Script de Configuração Segura de Firewall do Windows (v5.3)
# Autor: Dante Ferraz (MonoTech)
# Libera faixas UDP 9000-9020, 19000-19010 apenas em redes Privadas (profile=private)
# e vincula ao executavel DA-V.exe quando instalado. UDP 9005 restrito a localsubnet.

param(
    [string]$AppExePath = "",
    [switch]$IncludeLanBeacon
)

if (-not ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Write-Host "[*] Solicitando privilégios de Administrador para configurar o Windows Firewall..." -ForegroundColor Cyan
    $argList = @("-NoProfile", "-ExecutionPolicy", "Bypass", "-File", "`"$PSCommandPath`"")
    if ($AppExePath) { $argList += @("-AppExePath", "`"$AppExePath`"") }
    if ($IncludeLanBeacon) { $argList += "-IncludeLanBeacon" }
    Start-Process powershell.exe -Verb RunAs -ArgumentList ($argList -join " ")
    exit
}

Write-Host "================================================================" -ForegroundColor Cyan
Write-Host "    DA-V: CONFIGURADOR SEGURO DE FIREWALL DO WINDOWS (v5.3)     " -ForegroundColor Cyan
Write-Host "================================================================" -ForegroundColor Cyan

netsh advfirewall firewall delete rule name="DA-V Video Streaming" 2>$null | Out-Null
netsh advfirewall firewall delete rule name="DA-V LAN Discovery" 2>$null | Out-Null
netsh advfirewall firewall delete rule name="DA-V LAN Beacon" 2>$null | Out-Null

$progArg = @()
if ($AppExePath -and (Test-Path $AppExePath)) {
    $progArg = @("program=$AppExePath")
    Write-Host "[+] Vinculando regra estritamente ao executavel: $AppExePath" -ForegroundColor Green
}

Write-Host "[+] Liberando portas UDP 9000-9020 e 19000-19010 (profile=private)..." -ForegroundColor Yellow
& netsh advfirewall firewall add rule name="DA-V Video Streaming" dir=in action=allow protocol=UDP localport=9000-9020,19000-19010 profile=private @progArg description="Permite transmissao e recepcao P2P/LAN do DA-V em redes privadas"

if ($IncludeLanBeacon) {
    Write-Host "[+] Liberando porta UDP 9005 apenas para sub-rede local (profile=private, localsubnet)..." -ForegroundColor Yellow
    & netsh advfirewall firewall add rule name="DA-V LAN Discovery" dir=in action=allow protocol=UDP localport=9005 profile=private remoteip=localsubnet @progArg description="Descoberta LAN opcional do DA-V restrita a sub-rede local"
}

Write-Host ""
Write-Host "[SUCESSO] Regras seguras de entrada UDP (profile=private) aplicadas!" -ForegroundColor Green
Start-Sleep -Seconds 2
