param(
    [string]$ProjectId = "il-gcp-prj-aiagentspace-ss",
    [string]$Region = "asia-south1",
    [string]$BillingProject = "il-gcp-prj-billing-center",
    [string]$BillingDataset = "billing_export",
    [string]$JobName = "gcp-cost-reporter",
    [string]$ServiceAccountName = "sa-gcp-cost-reporter",
    [string]$SchedulerAccountName = "sa-gcp-cost-scheduler",
    [string]$Schedule = "0 8 * * *",
    [string]$TimeZone = "Asia/Kolkata",
    [string]$Network = "",
    [string]$Subnet = "",
    [string]$ReportBucket = "il-gcp-gcs-cost-automation-center",
    [string]$ConfigPrefix = "config",
    [string]$EmailSecret = "cost-reporter-email",
    [string]$HistoryDataset = "finops_reporting",
    [string]$AlertEmail = "",
    [string]$NotificationChannel = "",
    [switch]$SkipIam,
    [switch]$SkipScheduler,
    [switch]$SkipAlerts,
    [switch]$DryRun
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$runtimeSa = "$ServiceAccountName@$ProjectId.iam.gserviceaccount.com"
$schedulerSa = "$SchedulerAccountName@$ProjectId.iam.gserviceaccount.com"

function Invoke-Cli {
    param(
        [string]$Description,
        [string]$Exe,
        [string[]]$Arguments,
        [switch]$AllowFailure
    )
    Write-Host ""
    Write-Host "== $Description"
    Write-Host ("   " + $Exe + " " + ($Arguments -join " "))
    if ($DryRun) { return $true }
    & $Exe @Arguments | Out-Host
    if ($LASTEXITCODE -ne 0) {
        if ($AllowFailure) {
            Write-Warning "Step did not succeed: $Description"
            return $false
        }
        throw "Step failed: $Description"
    }
    return $true
}

function Test-Cli {
    param([string]$Exe, [string[]]$Arguments)
    if ($DryRun) { return $false }
    & $Exe @Arguments *> $null
    return ($LASTEXITCODE -eq 0)
}

function Get-CliValue {
    param([string]$Exe, [string[]]$Arguments)
    if ($DryRun) { return "" }
    $output = & $Exe @Arguments 2> $null
    if ($LASTEXITCODE -ne 0 -or -not $output) { return "" }
    return (@($output)[0]).ToString().Trim()
}

Invoke-Cli "Enable required APIs" "gcloud" @(
    "services", "enable",
    "run.googleapis.com", "cloudscheduler.googleapis.com", "cloudbuild.googleapis.com",
    "artifactregistry.googleapis.com", "bigquery.googleapis.com", "iam.googleapis.com", "monitoring.googleapis.com",
    "--project", $ProjectId
) | Out-Null

foreach ($account in @(@($ServiceAccountName, "GCP cost reporter job"), @($SchedulerAccountName, "GCP cost reporter scheduler"))) {
    $email = "$($account[0])@$ProjectId.iam.gserviceaccount.com"
    if (Test-Cli "gcloud" @("iam", "service-accounts", "describe", $email, "--project", $ProjectId)) {
        Write-Host ""
        Write-Host "== Service account $email already exists"
    } else {
        Invoke-Cli "Create service account $email" "gcloud" @(
            "iam", "service-accounts", "create", $account[0],
            "--display-name", $account[1], "--project", $ProjectId
        ) | Out-Null
    }
}

if (-not $SkipIam) {
    foreach ($role in @("roles/bigquery.user", "roles/logging.logWriter", "roles/monitoring.viewer")) {
        Invoke-Cli "Grant $role on $ProjectId to the job account" "gcloud" @(
            "projects", "add-iam-policy-binding", $ProjectId,
            "--member", "serviceAccount:$runtimeSa", "--role", $role, "--condition", "None", "--quiet"
        ) | Out-Null
    }

    $granted = Invoke-Cli "Grant read access on the billing export dataset" "bq" @(
        "add-iam-policy-binding",
        "--member=serviceAccount:$runtimeSa",
        "--role=roles/bigquery.dataViewer",
        "$($BillingProject):$BillingDataset"
    ) -AllowFailure
    if (-not $granted) {
        Write-Warning "Grant BigQuery Data Viewer on $BillingProject.$BillingDataset to $runtimeSa from the BigQuery console (dataset Sharing, Permissions)."
    }

    $historyGranted = Invoke-Cli "Grant write access on the history dataset" "bq" @(
        "add-iam-policy-binding",
        "--member=serviceAccount:$runtimeSa",
        "--role=roles/bigquery.dataEditor",
        "$($BillingProject):$HistoryDataset"
    ) -AllowFailure
    if (-not $historyGranted) {
        Write-Warning "Create $BillingProject.$HistoryDataset if it does not exist, then grant BigQuery Data Editor on it to $runtimeSa from the BigQuery console."
    }

    if ($ReportBucket) {
        Invoke-Cli "Grant object access on gs://$ReportBucket (archives and the config folder)" "gcloud" @(
            "storage", "buckets", "add-iam-policy-binding", "gs://$ReportBucket",
            "--member", "serviceAccount:$runtimeSa", "--role", "roles/storage.objectAdmin"
        ) | Out-Null
    }

    if ($EmailSecret) {
        $secretGranted = Invoke-Cli "Grant access to secret $EmailSecret" "gcloud" @(
            "secrets", "add-iam-policy-binding", $EmailSecret,
            "--member", "serviceAccount:$runtimeSa", "--role", "roles/secretmanager.secretAccessor",
            "--project", $ProjectId
        ) -AllowFailure
        if (-not $secretGranted) {
            Write-Warning "Create the secret $EmailSecret in $ProjectId first (see README), then run this script again."
        }
    }
}

$configDir = "/app/config"
if ($ReportBucket -and $ConfigPrefix) {
    $configDir = "gs://$ReportBucket/$ConfigPrefix"
}

$deployArgs = @(
    "run", "jobs", "deploy", $JobName,
    "--source", $root,
    "--region", $Region,
    "--project", $ProjectId,
    "--service-account", $runtimeSa,
    "--memory", "2Gi",
    "--cpu", "1",
    "--task-timeout", "1800s",
    "--max-retries", "1",
    "--set-env-vars", "CONFIG_DIR=$configDir,OUTPUT_DIR=/tmp/output,LOG_LEVEL=INFO",
    "--quiet"
)
if ($EmailSecret) {
    $deployArgs += @("--set-secrets", "EMAIL_SETTINGS=$($EmailSecret):latest")
}
if ($Network -and $Subnet) {
    $deployArgs += @("--network", $Network, "--subnet", $Subnet, "--vpc-egress", "private-ranges-only")
}
Invoke-Cli "Build and deploy the Cloud Run job" "gcloud" $deployArgs | Out-Null

if (-not $SkipScheduler) {
    foreach ($role in @("roles/run.invoker", "roles/run.jobsExecutorWithOverrides")) {
        Invoke-Cli "Allow the scheduler account to start the job ($role)" "gcloud" @(
            "run", "jobs", "add-iam-policy-binding", $JobName,
            "--region", $Region, "--project", $ProjectId,
            "--member", "serviceAccount:$schedulerSa", "--role", $role
        ) | Out-Null
    }

    $bodyFile = Join-Path ([System.IO.Path]::GetTempPath()) "cost-reporter-scheduler-body.json"
    $body = '{"overrides":{"containerOverrides":[{"args":["run","--scheduled"]}]}}'
    [System.IO.File]::WriteAllText($bodyFile, $body, (New-Object System.Text.UTF8Encoding $false))

    $schedulerName = "$JobName-daily"
    $uri = "https://run.googleapis.com/v2/projects/$ProjectId/locations/$Region/jobs/$($JobName):run"
    $common = @(
        "--location", $Region,
        "--project", $ProjectId,
        "--schedule", $Schedule,
        "--time-zone", $TimeZone,
        "--uri", $uri,
        "--http-method", "POST",
        "--message-body-from-file", $bodyFile,
        "--oauth-service-account-email", $schedulerSa,
        "--oauth-token-scope", "https://www.googleapis.com/auth/cloud-platform"
    )
    if (Test-Cli "gcloud" @("scheduler", "jobs", "describe", $schedulerName, "--location", $Region, "--project", $ProjectId)) {
        $common += @("--update-headers", "Content-Type=application/json")
    } else {
        $common += @("--headers", "Content-Type=application/json")
    }
    if (Test-Cli "gcloud" @("scheduler", "jobs", "describe", $schedulerName, "--location", $Region, "--project", $ProjectId)) {
        Invoke-Cli "Update scheduler $schedulerName" "gcloud" (@("scheduler", "jobs", "update", "http", $schedulerName) + $common) | Out-Null
    } else {
        Invoke-Cli "Create scheduler $schedulerName" "gcloud" (@("scheduler", "jobs", "create", "http", $schedulerName) + $common) | Out-Null
    }
}

if (-not $SkipAlerts) {
    $channel = $NotificationChannel
    if (-not $channel -and $AlertEmail) {
        $channel = Get-CliValue "gcloud" @(
            "beta", "monitoring", "channels", "list", "--project", $ProjectId,
            "--filter", "type=`"email`" AND labels.email_address=`"$AlertEmail`"",
            "--format", "value(name)"
        )
        if (-not $channel) {
            Invoke-Cli "Create the email notification channel for $AlertEmail" "gcloud" @(
                "beta", "monitoring", "channels", "create", "--project", $ProjectId,
                "--display-name", "Cost reporter alerts", "--type", "email",
                "--channel-labels", "email_address=$AlertEmail"
            ) -AllowFailure | Out-Null
            $channel = Get-CliValue "gcloud" @(
                "beta", "monitoring", "channels", "list", "--project", $ProjectId,
                "--filter", "type=`"email`" AND labels.email_address=`"$AlertEmail`"",
                "--format", "value(name)"
            )
        }
        if ($DryRun -and -not $channel) { $channel = "projects/$ProjectId/notificationChannels/CHANNEL_ID" }
    }
    if (-not $channel) {
        Write-Warning "Alerts skipped: pass -AlertEmail you@company.com, or -NotificationChannel projects/$ProjectId/notificationChannels/ID, to create the two alert policies."
    } else {
        foreach ($file in @("job_failed.json", "no_successful_run.json")) {
            $template = Get-Content -Raw -Encoding UTF8 (Join-Path $PSScriptRoot "alerts\$file")
            $policyJson = $template.Replace("__JOB_NAME__", $JobName).Replace("__CHANNEL__", $channel)
            $policyFile = Join-Path ([System.IO.Path]::GetTempPath()) "cost-reporter-$file"
            [System.IO.File]::WriteAllText($policyFile, $policyJson, (New-Object System.Text.UTF8Encoding $false))
            $displayName = ($policyJson | ConvertFrom-Json).displayName
            $existing = Get-CliValue "gcloud" @(
                "alpha", "monitoring", "policies", "list", "--project", $ProjectId,
                "--filter", "displayName=`"$displayName`"", "--format", "value(name)"
            )
            if ($existing) {
                $ok = Invoke-Cli "Update alert policy '$displayName'" "gcloud" @(
                    "alpha", "monitoring", "policies", "update", $existing, "--project", $ProjectId, "--policy-from-file", $policyFile
                ) -AllowFailure
            } else {
                $ok = Invoke-Cli "Create alert policy '$displayName'" "gcloud" @(
                    "alpha", "monitoring", "policies", "create", "--project", $ProjectId, "--policy-from-file", $policyFile
                ) -AllowFailure
            }
            if (-not $ok) {
                Write-Warning "Could not create '$displayName' with gcloud alpha. Create it in Monitoring, Alerting, Create policy, using the PromQL query in deploy\alerts\$file (replace __JOB_NAME__ with $JobName)."
            }
        }
    }
}

Write-Host ""
Write-Host "Done. To run once without email:"
Write-Host "   gcloud run jobs execute $JobName --region $Region --project $ProjectId --args=run,--no-email"
