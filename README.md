# GCP Cost Reporter

Builds the daily GCP cost workbook from the Cloud Billing detailed export in BigQuery and emails it. It runs as a Cloud Run Job, which Cloud Scheduler triggers at 08:00 IST.

## What each run produces

| Run day | Content |
|---|---|
| 2nd of the month | The full previous month, compared with the month before |
| 9th, 16th, 23rd | Day T-2, week (1-7, 8-14 or 15-21) and month to date |
| Any other day | Day T-2 and month to date |

Definitions:

- **Days:** IST days, 00:00 to 23:59 (`DATE(usage_start_time, 'Asia/Kolkata')`).
- **Cost:** usage cost from `cost_at_effective_price_default`. Credits are never deducted.
- **Excluded rows:** tax, adjustment and rounding rows. They appear only on the Reconciliation sheet.
- **Recomputation:** every run recomputes the full month to date, so data that arrives late is picked up the next morning.

## How cost is attributed

The engine assigns every billing row to exactly one line. The first matching rule wins:

1. **Central lines** (`rules.yaml`, `central_lines`): Gemini Enterprise, the GSU subscription and Support. These apply only to rows without a portfolio label.
2. **Owner projects** (`project_owners.yaml`): the whole project goes to its owner, as one line named after the project.
3. **Portfolio label** in `il-gcp-prj-aiagentspace-ss`: the row goes to that portfolio, one line per service. Vector Search gets its own line.
4. **Unlabelled reassignments** (`rules.yaml`, `unlabelled_reassignments`): Vector Search, BigQuery, Firestore, Cloud Run, Cloud Storage and Compute Engine go to Sachin Thakkar; Backup and DR goes to Prakash Choudhary; Cloud Logging and Pub/Sub go to Steve Dsouza. Each is merged into the owner's existing line for that service.
5. **Everything else** in the main project stays in UNLABELLED, for example Networking and unlabelled Vertex AI. A project missing from `project_owners.yaml` appears under UNMAPPED PROJECTS.

The run fails if the attributed total does not equal the regular usage total.

## Tokens and GSU economics

**Billed tokens** come from the billing export. Gemini token SKUs bill in unit `requests` with pricing unit `count`; the usage amount is the token count. "Caching Storage" SKUs are a storage charge and are reported separately. Tokens served by the GSUs never appear in billing.

**GSU economics** combines billing with Cloud Monitoring (`consumed_token_throughput`, `dedicated_token_limit`, `dedicated_gsu_limit`, `token_count`) for the model, region and project in the `gsu` section of `report.yaml`:

- **Units:** Monitoring measures GSU usage in burndown-adjusted units (6 GSUs = 4,050 units per second). Billed tokens are converted with `gsu.token_weights` (input 1, cached input 0.1, output 6) and a calibration factor, shown on the sheet.
- **Pay-as-you-go price per unit:** billed pay-as-you-go cost for the model divided by Monitoring's spillover plus shared units.
- **GSU saving:** GSU-served units at that price, minus the GSU cost. Negative means the GSUs cost more than pay-as-you-go would have.
- **Scenarios:** every minute of the period is replayed with 0 to 10 GSUs. Shared traffic stays pay-as-you-go, with a variant where it uses the GSUs.

**Shared traffic** (requests that never use the GSUs) is attributed to portfolio and team from the hourly billing labels:

- **Confirmed shared:** any pay-as-you-go traffic in an hour without spillover, or above that hour's total spillover, must be shared.
- **Estimated shared:** each team's share of shared traffic in idle-capacity hours, applied to busy hours.
- **Outside the GSU region:** traffic in another region (for example asia-southeast1) is listed separately, because the GSUs cannot serve it.

Exact per-request attribution of GSU tokens to portfolios needs Vertex AI request-response logging, which is not enabled.

The job's service account needs `roles/monitoring.viewer` on the GSU project. `deploy.ps1` grants it. If Monitoring is unavailable, the report still builds and the GSU sheet explains why.

## Configuration files (`config/`)

| File | Purpose |
|---|---|
| `project_owners.yaml` | `project-id: Owner Name`, one per line. Any spelling of the owner works (`prakash choudhary`, `Prakash Choudhary`, `prakash_choudhary`). |
| `project_display_names.yaml` | Optional line names for owner projects, for example `il-gcp-prj-transit-hub-net: Transit Project`. Without one, the project ID is used. |
| `portfolios.yaml` | Display names for portfolios, plus `aliases` for spellings that should merge, for example `ratan_saxsena: ratan_saxena`. |
| `label_keys.yaml` | Which label keys mean portfolio, application, app_owner, team and env. Every other key is reported as an independent label. |
| `env_values.yaml` | Env value synonyms, for example production and prd mean prod. |
| `rules.yaml` | Central lines, unlabelled reassignments and labelled line-item overrides. |
| `report.yaml` | Billing table, schedule, timezone, cost measure, thresholds, email and run history. |

When a new project appears, the workbook lists it under UNMAPPED PROJECTS. The Label Quality sheet shows the exact line to add to `project_owners.yaml`.

Portfolio values that differ only in case or separators merge automatically: `Ratan Saxena`, `ratan_saxena` and `RATAN-SAXENA` all count as one. Near-misses such as `ratan_saxsena` are not merged. They are flagged with a suggested alias instead.

## Setup on the office laptop

Run these from the `gcp-cost-reporter` folder.

```powershell
python -m venv .venv
```

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
```

```powershell
.\.venv\Scripts\python.exe -m pip install -e .
```

```powershell
gcloud auth application-default login
```

```powershell
gcloud auth application-default set-quota-project il-gcp-prj-aiagentspace-ss
```

Your account needs:

- BigQuery Data Viewer on `il-gcp-prj-billing-center.billing_export`
- BigQuery Job User (or BigQuery User) on `il-gcp-prj-aiagentspace-ss`

Check the installation. Neither of these commands needs GCP access:

```powershell
.\.venv\Scripts\python.exe -m cost_reporter validate-config
```

```powershell
.\.venv\Scripts\python.exe -m pytest
```

```powershell
.\.venv\Scripts\python.exe -m cost_reporter sample --run-date 2026-11-22
```

The `sample` command builds a workbook and an email preview from synthetic data in `output\`.

## First runs against real data

### 1. Discovery

Discovery runs read-only queries against October:

```powershell
.\.venv\Scripts\python.exe -m cost_reporter discover --month 2026-10
```

It writes `output\discovery_2026-10-01_2026-10-31.xlsx` and `output\project_owners.draft.yaml`. Check these sheets:

- **Projects:** fill in owners for unmapped projects, including the logmon projects. Copy the lines into `config\project_owners.yaml`. The report reads only that file, not the draft in `output\`; if the draft holds owners that the config file lacks, every run warns about it.
- **Main Unlabelled SKUs:** confirm that the GSU, Gemini Enterprise and Vector Search SKUs land on the intended lines. If a GSU SKU is not caught, add its SKU ID to `sku_ids` under the `gsu` rule.
- **Cost Measures** and **Consumption Models:** any difference between `cost` and `cost_at_effective_price_default` needs a decision before go-live.
- **Label Keys:** add any portfolio, app, team or env variants that show as independent.

### 2. Reproduce the October email

Your manual October figures used UTC days. This run uses the same basis:

```powershell
.\.venv\Scripts\python.exe -m cost_reporter run --report-date 2026-10-31 --type monthly --day-boundary-tz UTC --no-email --no-history
```

### 3. Check the IST reports

```powershell
.\.venv\Scripts\python.exe -m cost_reporter run --run-date 2026-11-23 --no-email --no-history
```

```powershell
.\.venv\Scripts\python.exe -m cost_reporter run --run-date 2026-12-02 --no-email --no-history
```

The second command produces the November month report once November data is complete.

### 4. Email

Fill in the `email` section of `config\report.yaml`: `smtp_host`, `username`, `sender`, `to` and `cc`. Use the same values as your existing email service: port 465 with SSL and login with an empty password. If the relay needs a password, put it in the `SMTP_PASSWORD` environment variable. Then send a test:

```powershell
.\.venv\Scripts\python.exe -m cost_reporter send-test --to your.name@company.com
```

The existing email service turns off TLS certificate checking. This tool keeps checking on. If the test fails with a certificate error, either:

- set `ca_file` to the relay's CA certificate (preferred), or
- set `verify_tls: false` to match the existing service.

## Deployment

The script `deploy\deploy.ps1` does the following:

- creates the service accounts
- grants the roles
- builds the image with Cloud Build
- deploys the Cloud Run Job in `il-gcp-prj-aiagentspace-ss`
- creates the 08:00 IST scheduler

Preview the commands first:

```powershell
powershell -ExecutionPolicy Bypass -File .\deploy\deploy.ps1 -DryRun
```

```powershell
powershell -ExecutionPolicy Bypass -File .\deploy\deploy.ps1
```

Optional parameters:

- `-ReportBucket <bucket>` archives workbooks. Also set `output.gcs_uri` in `report.yaml`.
- `-SmtpPasswordSecret <secret>` uses a password from Secret Manager.
- `-Network <vpc> -Subnet <subnet>` is for when the relay is only reachable over a private route.

If the dataset grant on `il-gcp-prj-billing-center` fails, grant BigQuery Data Viewer to `sa-gcp-cost-reporter@il-gcp-prj-aiagentspace-ss.iam.gserviceaccount.com` from the dataset's Sharing settings.

Run the deployed job once without sending email:

```powershell
gcloud run jobs execute gcp-cost-reporter --region asia-south1 --project il-gcp-prj-aiagentspace-ss --args=run,--no-email
```

## Run history and re-runs

With `history.enabled`, each run records itself in `il-gcp-prj-aiagentspace-ss.finops_reporting`, in two tables:

- `run_log`: one row per run
- `daily_totals`: the run's daily totals

History is used for three things:

- a retry never emails the same report twice
- the Reconciliation sheet shows days that changed since the previous run
- in the days after the 2nd, it shows how much the previous month moved after its report

To re-run a past day without touching history:

```powershell
.\.venv\Scripts\python.exe -m cost_reporter run --report-date 2026-11-20 --no-history --no-email
```

`--force-email` resends a report that was already emailed.

## Workbook sheets

| Sheet | Content |
|---|---|
| Summary | Run details, data cut-off, completeness, headline figures, composition, month-end projection, points to review |
| Management View | The table for management: central lines, portfolios with line items and totals, UNLABELLED, grand total |
| Portfolio x Service | Every owner by line item, project and service |
| Portfolio Hierarchy | Main project by portfolio, application, team, env and app owner, as labelled |
| Env View | Portfolio by env matrix |
| Team View | Portfolio by team, with the portfolio spellings that were merged |
| Projects | Every project with its handling, owner and service-wise cost |
| BIU Labels | Label-wise distribution for the BIU projects only |
| GenAI Usage | Tokens and cost by owner, model and token type, plus main project by portfolio, team and env |
| Token Analysis | Billed (pay-as-you-go) tokens: main project by owner, all projects by owner, period comparisons, portfolio/team/env/application drill-down, daily trend, model and tier mix, unit economics, movers, spikes, caching storage cost |
| GSU Economics | GSU utilisation, cost against pay-as-you-go, break-even, scenarios for 0 to 10 GSUs, value of each GSU, hour-of-day profile, daily economics, shared traffic by portfolio and team, traffic outside the GSU region, calibration |
| Independent Labels | Labels outside the portfolio hierarchy, such as data_type |
| Daily Trend | Daily cost by owner and by service, with a chart |
| Movers and Anomalies | Largest changes, spikes against the 7-day average, first-seen items |
| Unlabelled | Unlabelled main-project cost, where it was attributed, and the top resources |
| Label Quality | Mandatory label compliance, merges, suggested aliases, conflicts, unmapped projects with the reason |
| New Labels | Labels (main project and BIU) new on the report day vs the day before, and on weekly runs new in the week vs the previous 7 days. Not produced for monthly runs |
| Reconciliation | Cost measures side by side, excluded rows, Pacific-day totals for console comparison, late data |
| Allocation Audit | Cost by attribution method and rule |
| Data | Flat daily table for your own pivots |
