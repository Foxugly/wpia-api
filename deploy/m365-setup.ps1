<#
.SYNOPSIS
    WPIA mail (Microsoft 365 + SSM) in one go, from the PC. Model: Chronos deploy/m365-setup.ps1.

.DESCRIPTION
    1. Entra app "WPIA" (Graph, client secret, 24 months). NO Graph permission in Entra:
       the right comes from Exchange (RBAC for Applications), limited to the sender mailbox.
    2. Exchange: service principal + management scope "WPIA sender" (the sender mailbox
       only) + role "Application Mail.Send" on that scope. WPIA only sends.
       If a scope with the very same filter already exists (Exchange refuses a duplicate),
       that scope is reused.
    3. SSM /wpia/prod: GRAPH_TENANT_ID, GRAPH_CLIENT_ID, GRAPH_CLIENT_SECRET (SecureString),
       GRAPH_SENDER, DEFAULT_FROM_EMAIL, EMAIL_BACKEND. Written by the AWS CLI if it works on
       this PC; otherwise a JSON file for CloudShell (command printed).

    No secret is printed or passed on a command line. Re-runnable: the app is reused, a new
    secret replaces the old one(s).

.EXAMPLE
    .\deploy\m365-setup.ps1 -Expediteur hello@foxugly.com
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)] [string] $Expediteur,
    [string] $Region = "eu-west-1"
)

$ErrorActionPreference = "Stop"
$Expediteur = $Expediteur.Trim().ToLower()
$NomApp = "WPIA"
$NomPortee = "WPIA sender"
$Role = "Application Mail.Send"

function Etape($texte) { Write-Host "`n=== $texte ===" -ForegroundColor Cyan }
function Ok($texte) { Write-Host "  OK  $texte" -ForegroundColor Green }

# --- 0. Prerequisites ---------------------------------------------------------------------
Etape "Prerequisites"
foreach ($module in "Microsoft.Graph.Applications", "Microsoft.Graph.Identity.DirectoryManagement", "ExchangeOnlineManagement") {
    if (-not (Get-Module -ListAvailable -Name $module)) {
        Write-Host "  Installing module $module (current user)..."
        Install-Module $module -Scope CurrentUser -Force -AllowClobber
    }
}
Ok "Microsoft.Graph and ExchangeOnlineManagement modules"

$awsOk = $false
if (Get-Command aws -ErrorAction SilentlyContinue) {
    $ErrorActionPreference = "Continue"
    aws sts get-caller-identity --output text *> $null
    $awsOk = ($LASTEXITCODE -eq 0)
    $ErrorActionPreference = "Stop"
}
if ($awsOk) { Ok "AWS CLI usable: SSM will be written directly" }
else { Write-Host "  --  no usable AWS CLI: a file for CloudShell will be prepared" -ForegroundColor Yellow }

# --- 1. Connections -----------------------------------------------------------------------
Etape "Microsoft Graph (admin account)"
Connect-MgGraph -Scopes "Application.ReadWrite.All", "Organization.Read.All" -NoWelcome
$tenantId = (Get-MgContext).TenantId
Ok "tenant $tenantId"

Etape "Exchange Online"
Connect-ExchangeOnline -ShowBanner:$false
$mbx = Get-EXOMailbox -Identity $Expediteur -ErrorAction SilentlyContinue
if (-not $mbx) { throw "Mailbox $Expediteur does not exist in Exchange Online." }
Ok "mailbox $Expediteur ($($mbx.RecipientTypeDetails))"

# --- 2. Entra app + secret ----------------------------------------------------------------
Etape "Entra app '$NomApp'"
$app = Get-MgApplication -Filter "displayName eq '$NomApp'" -All
if (@($app).Count -gt 1) { throw "Several Entra apps are named '$NomApp': nothing changed." }
if (-not $app) {
    $app = New-MgApplication -DisplayName $NomApp -SignInAudience AzureADMyOrg
    Ok "app created"
} else { Ok "app reused" }
$sp = Get-MgServicePrincipal -Filter "appId eq '$($app.AppId)'"
if (-not $sp) { $sp = New-MgServicePrincipal -AppId $app.AppId }

$secret = Add-MgApplicationPassword -ApplicationId $app.Id -PasswordCredential @{
    DisplayName = "wpia-prod $(Get-Date -Format yyyy-MM-dd)"
    EndDateTime = (Get-Date).AddMonths(24)
}
$expiry = $secret.EndDateTime.ToString('yyyy-MM-dd')
Ok "client secret created (expires $expiry - note it in OPERATIONS.md, renew before)"
(Get-MgApplication -ApplicationId $app.Id).PasswordCredentials |
    Where-Object { $_.DisplayName -like "wpia-prod*" -and $_.KeyId -ne $secret.KeyId } |
    ForEach-Object { Remove-MgApplicationPassword -ApplicationId $app.Id -KeyId $_.KeyId }

# --- 3. Exchange RBAC for Applications ----------------------------------------------------
Etape "Exchange: send as $Expediteur only"
# A just-created Entra app takes 1-3 minutes to be visible to Exchange.
if (-not (Get-ServicePrincipal -ErrorAction SilentlyContinue | Where-Object AppId -eq $app.AppId)) {
    $done = $false
    for ($try = 1; $try -le 12 -and -not $done; $try++) {
        try {
            New-ServicePrincipal -AppId $app.AppId -ObjectId $sp.Id -DisplayName $NomApp -ErrorAction Stop | Out-Null
            $done = $true
        } catch {
            if ("$_" -notmatch "AADServicePrincipalNotFound") { throw }
            Write-Host "  ...  Exchange does not see '$NomApp' yet, retry in 15 s ($try/12)"
            Start-Sleep -Seconds 15
        }
    }
    if (-not $done) { throw "Exchange still does not see '$NomApp' after 3 minutes: run the script again in a few minutes." }
}
Ok "Exchange service principal"

$filtre = "PrimarySmtpAddress -eq '$Expediteur'"
$portee = Get-ManagementScope -ErrorAction SilentlyContinue | Where-Object { $_.RecipientFilter -eq $filtre } | Select-Object -First 1
if ($portee) {
    $NomPortee = $portee.Name
    Ok "management scope '$NomPortee' reused (same filter)"
} else {
    New-ManagementScope -Name $NomPortee -RecipientRestrictionFilter $filtre -ErrorAction Stop | Out-Null
    Ok "management scope '$NomPortee' created ($filtre)"
}

$existing = Get-ManagementRoleAssignment -RoleAssignee $app.AppId -Role $Role -ErrorAction SilentlyContinue
if (-not $existing) {
    New-ManagementRoleAssignment -App $app.AppId -Role $Role -CustomResourceScope $NomPortee -ErrorAction Stop | Out-Null
}
$check = @(Get-ManagementRoleAssignment -RoleAssignee $app.AppId -Role $Role -ErrorAction Stop)
$bad = @($check | Where-Object { $_.CustomResourceScope -ne $NomPortee })
if ($check.Count -eq 0 -or $bad.Count -gt 0) {
    throw "$Role on the app is missing or not limited to '$NomPortee' everywhere: remove the extra assignment(s) (Remove-ManagementRoleAssignment) and run again."
}
Ok "$Role limited to $Expediteur"

# --- 4. SSM -------------------------------------------------------------------------------
Etape "SSM parameters /wpia/prod"
$parametres = [ordered]@{
    GRAPH_TENANT_ID     = @("String", $tenantId)
    GRAPH_CLIENT_ID     = @("String", $app.AppId)
    GRAPH_CLIENT_SECRET = @("SecureString", $secret.SecretText)
    GRAPH_SENDER        = @("String", $Expediteur)
    DEFAULT_FROM_EMAIL  = @("String", $Expediteur)
    EMAIL_BACKEND       = @("String", "apps.accounts.mail.GraphEmailBackend")
}
if ($awsOk) {
    foreach ($nom in $parametres.Keys) {
        $type, $valeur = $parametres[$nom]
        $tmp = Join-Path $env:TEMP "wpia-ssm-$([guid]::NewGuid())"
        try {
            [IO.File]::WriteAllText($tmp, $valeur)   # never on a command line
            aws ssm put-parameter --region $Region --name "/wpia/prod/$nom" --type $type `
                --value "file://$tmp" --overwrite --no-cli-pager | Out-Null
            if ($LASTEXITCODE -ne 0) { throw "Writing /wpia/prod/$nom failed." }
        } finally { Remove-Item $tmp -Force -ErrorAction SilentlyContinue }
        Ok "/wpia/prod/$nom ($type)"
    }
} else {
    # Never the Desktop (often synced to OneDrive): a local, non-synced folder, locked
    # down BEFORE the secret is written.
    $dossier = Join-Path $env:LOCALAPPDATA "wpia-ssm"
    New-Item -ItemType Directory -Force -Path $dossier | Out-Null
    $fichier = Join-Path $dossier "wpia-ssm.json"
    if (-not (Test-Path $fichier)) { New-Item -ItemType File -Path $fichier | Out-Null }
    icacls $fichier /inheritance:r /grant:r "$($env:USERNAME):F" | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "Could not restrict the permissions of ${fichier}: nothing written." }
    $parametres.GetEnumerator() | ForEach-Object {
        [ordered]@{ Name = "/wpia/prod/$($_.Key)"; Type = $_.Value[0]; Value = $_.Value[1] }
    } | ConvertTo-Json | Set-Content -Path $fichier -Encoding utf8
    Write-Host @"

  File ready: $fichier  (holds the secret - readable by you only)
  1. CloudShell -> Actions -> Upload file -> this file (paste the path above in the dialog).
  2. Paste in CloudShell:

     python3 -c "import json,subprocess; [subprocess.run(['aws','ssm','put-parameter','--region','$Region','--name',p['Name'],'--type',p['Type'],'--value',p['Value'],'--overwrite','--no-cli-pager'],check=True,stdout=subprocess.DEVNULL) and print('OK',p['Name']) for p in json.load(open('wpia-ssm.json',encoding='utf-8-sig'))]" && shred -u wpia-ssm.json

  3. Come back here and press Enter once CloudShell printed $($parametres.Count) OK:
     this script then deletes the local file.
"@ -ForegroundColor Yellow
    Read-Host "  Press Enter when SSM is written"
    Remove-Item $fichier -Force -ErrorAction SilentlyContinue
    Ok "local file deleted"
}
Remove-Variable secret, parametres -ErrorAction SilentlyContinue

Etape "Done"
Write-Host "  App id: $($app.AppId)  -  secret expires $expiry"
Write-Host "  Exchange can take up to 30 minutes to apply a new role assignment."
