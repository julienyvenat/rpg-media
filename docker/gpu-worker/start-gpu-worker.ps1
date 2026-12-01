# Serveur GPU local de rpg-media (identité des PNJ, lot 1) : à lancer dans PowerShell sur le PC GTX 1080.
#   .\start-gpu-worker.ps1          construit l'image si besoin et démarre le serveur (port 8090)
#   .\start-gpu-worker.ps1 -Stop    arrête le serveur
# Si PowerShell refuse le script : powershell -ExecutionPolicy Bypass -File .\start-gpu-worker.ps1
param([switch]$Stop)

$ErrorActionPreference = "Continue"
$compose = Join-Path $PSScriptRoot "..\..\compose.gpu.yaml"

function Fail($message) {
    Write-Host "ERREUR : $message" -ForegroundColor Red
    exit 1
}

if (-not (Get-Command docker -ErrorAction SilentlyContinue)) { Fail "Docker Desktop est introuvable." }
docker info *> $null
if ($LASTEXITCODE -ne 0) { Fail "Docker Desktop n'est pas démarré." }

if ($Stop) {
    docker compose -f $compose down
    exit $LASTEXITCODE
}

Write-Host "== Construction et démarrage (premier lancement : 10 à 20 min)" -ForegroundColor Cyan
docker compose -f $compose up -d --build
if ($LASTEXITCODE -ne 0) { Fail "le démarrage a échoué." }

Write-Host "== Attente du serveur" -ForegroundColor Cyan
for ($i = 0; $i -lt 60; $i++) {
    try {
        $health = Invoke-RestMethod -Uri "http://127.0.0.1:8090/health" -TimeoutSec 4
        Write-Host "Serveur prêt : $($health | ConvertTo-Json -Compress)" -ForegroundColor Green
        Write-Host "Les modèles se téléchargent à la première génération de chaque type (voix, clonage, image)."
        exit 0
    } catch {
        Start-Sleep -Seconds 5
    }
}
Fail "le serveur ne répond pas : docker compose -f compose.gpu.yaml logs gpu-worker"
