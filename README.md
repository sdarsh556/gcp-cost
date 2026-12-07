# GCP Cost Reporter

Builds the daily GCP cost workbook from the Cloud Billing detailed export in BigQuery and emails it. It runs as a Cloud Run Job, which Cloud Scheduler triggers at 08:00 IST.

## What each run produces

| Run day | Content |
|---|---|
| 2nd of the month | The full previous month, compared with the month before |
| 9th, 16th, 23rd | Day T-2, week (1-7, 8-14 or 15-21) and month to date |
| Any other day | Day T-2 and month to date |

On the 2nd, 9th, 16th and 23rd a second, short email follows the main report: `GCP Weekly Cost Report | 15-21 Nov 2026` or `GCP Monthly Cost Report | November 2026`. It has one line with the total and the Management View with only that week's or month's cost and % change. It goes to the same recipients.

## Emails: % change, biggest changes and anomalies

**Management View columns** (email and workbook):

| Report | Columns |
|---|---|
| Daily | Previous day, report day, % change, month to date |
| Weekly | Report day, week, % change against the previous 7 days, month to date |
| Monthly | Month, % change against the previous month |
| Summary email | Week or month, % change |

- **Special cases:** "New" means there was no cost in the previous period, and -100% means the cost stopped.
- **Colour:** red marks an increase of at least the minimum amount, green a decrease of at least that amount.

**Minimum amounts:** none by default. Every line is ranked and highlighted, including small ones such as a line going from ₹2 to ₹40 (+1,900%). Setting `changes.min_amount` in `report.yaml` makes the ranking and highlighting ignore lines below that cost.

**Biggest changes** (every email): owner and service lines compared with the previous period:
- top 5 increases by %
- top 3 decreases
- new cost lines

**Anomalies to question** (every email): checks on the report day for each owner and service line:
1. Unusual against the last 28 days: a robust z-score of at least 3.5 against the median and normal spread.
2. At least 1.5 times the same day last week.
3. A sustained rise: the last 7 days at least 20% above the 7 days before, and at least the weekly minimum amount.
4. A new cost line (no cost in the last 28 days), or a line whose cost stopped after 7 days of steady cost.
5. Gemini cost per 1M tokens for an owner at least 1.3 times its 7-day average, for example after a model change or lost caching.

Anomalies are sorted by the amount above the usual level. The email shows the top 5; the Movers and Anomalies sheet has all of them.

**Label changes** (every email and the Label Changes sheet): the labels that are new, and the labels that are missing, compared with the previous period. The comparison is the day before on daily runs, both the day before and the previous 7 days on weekly runs, and the previous month on monthly runs. For a missing label, the sheet shows the last date it was seen and whether the key is still used with other values.

All of these settings can be changed in an optional `changes` section of `report.yaml`:

```yaml
changes:
  min_amount:
    daily: 0
    weekly: 0
    monthly: 0
  top_increases: 5
  top_decreases: 3
  anomaly_email_max: 5
  anomaly_z_threshold: 3.5
  weekday_ratio: 1.5
  sustained_rise_pct: 0.2
  unit_cost_ratio: 1.3
```

## Archive in Cloud Storage

When `output.gcs_uri` is set, each run that sends an email saves its files under the report day:

```
gs://<bucket>/<prefix>/2026/11/21/
```

| File | Contents |
|---|---|
| `GCP_Cost_Report_..._<type>.xlsx` | Workbook as attached to the email |
| `GCP_Cost_Report_..._<type>_full.xlsx` | Full workbook including the Data sheet |
| `GSU_Economics_<date>.xlsx` | The GSU Economics and GSU Orders and Changes sheets on their own |
| `gsu_hourly_<date>.csv` | Hourly GSU figures |
| `management_view.csv` | Management View with % change |
| `email_main.html`, `email_summary.html` | The email bodies as sent (the summary email only on weekly and monthly runs) |
| `manifest.json` | Run date, report type, periods, totals, which emails were sent, file list |

- **Test runs:** runs with `--no-email` are not archived. Add `--archive` to archive one anyway, or `--no-archive` to skip archiving on a real run.
- **Re-runs:** a re-run of the same report day writes into the same folder. Turn on object versioning on the bucket to keep the earlier copies.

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
5. **Split services** (`rules.yaml`, `unlabelled_splits`): unlabelled Networking is split equally between Sachin Thakkar and Ratan Saxena, and added to each one's Networking line. Add owners to the list to include more portfolios. Add `weights`, for example `[60, 40]`, for an unequal split.
6. **Default owner** (`rules.yaml`, `unlabelled_default_owner`): any other unlabelled service except Vertex AI goes to Sachin Thakkar, but only if he already has cost for that service. For example, unlabelled BigQuery is added to his BigQuery line, while a new service such as AlloyDB stays in UNLABELLED until you add a rule for it.
7. **Everything else** in the main project stays in UNLABELLED, including unlabelled Vertex AI. A project missing from `project_owners.yaml` appears under UNMAPPED PROJECTS.

The run fails if the attributed total does not equal the regular usage total.

## Tokens and GSU economics

**Billed tokens** come from the billing export. Gemini token SKUs bill in unit `requests` with pricing unit `count`; the usage amount is the token count. "Caching Storage" SKUs are a storage charge and are reported separately. Tokens served by the GSUs never appear in billing.

**GSU economics** combines billing with Cloud Monitoring (`consumed_token_throughput`, `dedicated_token_limit`, `dedicated_gsu_limit`, `token_count`, `character_count`) in the project `gsu.project`:

- **Models are detected, not configured.** Every run reads `dedicated_gsu_limit` for all models and regions in the project. Each model and region with GSUs on any day of the period, or with an active order in `gsu_orders.yaml`, gets its own section on the GSU Economics sheet, plus a combined overview. A move from gemini-3.5-flash to gemini-3.5-flash-lite, or both at once during a changeover, needs no config change. `gsu.model_id` and `gsu.location` are only a fallback when nothing is detected, and `gsu.auto_detect: false` fixes the analysis to them.
- **Billed traffic per model:** each billing SKU is assigned to a model from the model name in the SKU, so "Gemini 3.5 Flash" and "Gemini 3.5 Flash Lite" never mix. If a Monitoring model id and the SKU name ever differ, map them with `gsu.model_aliases`.
- **GSU fee, one line per model:** billing has one fee SKU for all models (for example "Agent Platform Models: Provisioned Throughput 3 month Non Global"), so each day's fee is split by each model's GSU-hours and shown on the Management View as one line per model, for example "Gemini 3.5 Flash GSU" and "Gemini 3.5 Flash Lite GSU". A new model gets its own line automatically. GSU-hours come from Cloud Monitoring first (hourly), then the `gsu_daily` history table, then `gsu_orders.yaml`. A day none of them covers is shown as "GSU (model not identified)" with a point to review.
  - The split lines always add up to the billed fee. If the split fails for any reason, the fee is shown as one line with a point to review and the report still runs; a failure in the GSU analysis likewise leaves the rest of the report unaffected.
  - When models are on different terms, each term's fee ("3 months", "1 year", read from the SKU name) is split only among the models on that term, using the terms in `gsu_orders.yaml`.
  - The fee is found by the `gsu` rule's name pattern or SKU IDs in `rules.yaml`, or, if Google renames it, by its billing unit (seconds at a monthly price, in an AI service). A fee found only by its unit is flagged. If Monitoring shows GSUs on a day with no fee in billing, that is flagged too.
  - Line names come from the model id. `gsu.line_name` (default `{model} GSU`) and `gsu.model_names` (for example `gemini-3.5-flash-lite: Gemini 3.5 Flash-Lite`) in `report.yaml` change them; `gsu.split_fee_by_model: false` keeps one line.
- **Units and weights:** Monitoring measures GSU usage in burndown-adjusted units. The weights per token type are calculated per model from Monitoring every run (from `character_count` by token type when available, otherwise fitted from throughput and token counts). `gsu.token_weights` is the fallback, and a flag appears when a calculated weight differs from it by more than `gsu.weight_change_flag` (20%).
- **Pay-as-you-go price per unit:** billed pay-as-you-go cost for the model in the GSU region divided by Monitoring's spillover plus shared units.
- **GSU saving:** GSU-served units at that price, minus the GSU cost. Negative means the GSUs cost more than pay-as-you-go would have. A second value, raw GSU-served tokens by type times each type's billed price, does not depend on the weights and should be close to the first.
- **Scenarios:** every minute of the period is replayed with 0 to 10 GSUs. Shared traffic stays pay-as-you-go, with a variant where it uses the GSUs. Extra columns price the GSUs at other terms when a price is known, from `gsu.term_prices`, `price_per_gsu_day` in `gsu_orders.yaml`, or a term seen in billing. For a model that held GSUs for part of the period, only those days are replayed.

**GSU orders (`gsu_orders.yaml`, optional):** neither billing nor Monitoring records an order's term or end date, so keep this file in the config folder and update it when you place, renew, restructure or cancel an order. Start and end can carry a Pacific time in quotes, for example `'2026-12-02 10:30'`. When an order's GSU count changes, list the order once per period; periods of one order must not overlap. Each run uses it for the commitment end, the renewal countdown (a flag 30 days before an order ends, `gsu.renewal_warning_days`) and a daily cross-check of GSUs billed, GSUs in Monitoring and GSUs ordered. If the file is missing, costs and verdicts are unchanged; only terms, end dates and the cross-check are left out.

**Changes in GSU count or model** are on the GSU Orders and Changes sheet. Each change gets a before-and-after table of up to 7 days each side (`gsu.change_compare_days`): GSU fee, pay-as-you-go cost and total per day, tokens per day, cost per 1M tokens, utilisation, spillover and shared. For a count change, the later days are also replayed minute by minute with the old count, which separates the effect of the change from demand growth. Daily GSU figures are saved in `finops_reporting.gsu_daily`, so changes older than the current month are found too (120 days, `gsu.history_days`).

**Shared traffic** (requests that never use the GSUs) is attributed to portfolio and team from the hourly billing labels:

- **Confirmed shared:** any pay-as-you-go traffic in an hour without spillover, or above that hour's total spillover, must be shared.
- **Estimated shared:** each team's share of shared traffic in idle-capacity hours, applied to busy hours.
- **Outside the GSU region:** traffic in another region (for example asia-southeast1) is listed separately, because the GSUs cannot serve it.

Exact per-request attribution of GSU tokens to portfolios needs Vertex AI request-response logging, which is not enabled.

The job's service account needs `roles/monitoring.viewer` on the GSU project. `deploy.ps1` grants it. If Monitoring is unavailable, the report still builds and the GSU sheet explains why.

## Days, settings and secrets in production

- **Billing days** use Pacific time (`timezone: America/Los_Angeles`), the same days as the billing console. The run date follows `schedule_timezone: Asia/Kolkata`, so a run at 08:00 IST on the 22nd reports Pacific 20th. To tie out with the console, set its Savings filter to negotiated savings only; the Reconciliation sheet shows the comparison.
- **Email settings** come from the Secret Manager secret `cost-reporter-email`, mounted as the environment variable `EMAIL_SETTINGS`. It uses `KEY=VALUE` lines (comments with `#` allowed; a JSON object also works). Allowed keys: `SMTP_HOST`, `SMTP_PORT`, `SMTP_SECURITY` (ssl, starttls or none), `SMTP_VERIFY_TLS`, `SMTP_CA_FILE`, `SMTP_LOGIN`, `SMTP_USERNAME`, `SMTP_PASSWORD`, `SMTP_TIMEOUT_SECONDS`, `SENDER_EMAIL`, `EMAIL_TO`, `EMAIL_CC`, `EMAIL_FAILURE_TO` (lists separated by commas), `EMAIL_SUBJECT_PREFIX`, `EMAIL_ENABLED`. Any key present overrides the `email` section of `report.yaml`. Add a new secret version to change recipients or SMTP settings; the next run uses it.
- **Config files** are read from `gs://il-gcp-gcs-cost-automation-center/config` (`CONFIG_DIR`) at every run. Upload all seven YAML files there, plus the optional `gsu_orders.yaml`; edit one and the next run picks it up. Check an edit before the next run with `python -m cost_reporter validate-config --config gs://il-gcp-gcs-cost-automation-center/config`.
- **Run history** lives in `il-gcp-prj-billing-center.finops_reporting`. Create the dataset once; the job creates its tables.
- **Scheduled runs** pass `run --scheduled`. Only scheduled runs are protected against sending the same email twice, so a manual run never stops the 08:00 email.
- **Data check:** if the report day's total is below 50% of the average of the previous 7 days (`thresholds.data_check_min_ratio`, `thresholds.data_check_days`), the subject ends with "Data check failed" and the first point to review explains why. This catches a partly loaded billing export.
- **Console tie-out:** if the report total differs from the console basis by more than ₹1,000 (`thresholds.tieout_max_difference`), a point to review says so.
- **New billing export columns:** each run reads the column list of the billing export (`INFORMATION_SCHEMA.COLUMN_FIELD_PATHS`, about 10 MB). A column that was not there before is a point to review for a week. A column that looks like service account or API key attribution is a point to review on every run, because the billing console already shows cost by service account and API key but the export does not have it yet; when it arrives, that report can be built. The columns seen are kept in `finops_reporting.export_fields`; without run history, only unknown top-level columns are flagged. The Reconciliation sheet lists the result.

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
| `gsu_orders.yaml` | Optional. GSU orders: order number, model, region, GSUs, term, start, end (optionally with a time) and an optional price per GSU per day. One entry per period when an order's GSU count changes. |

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
- creates two Cloud Monitoring alert policies: a failed job execution, and no successful execution in 25 hours (about 09:00 IST when the day's run did not happen)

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
- `-AlertEmail <address>` creates (or reuses) an email notification channel for the alerts. `-NotificationChannel projects/<project>/notificationChannels/<id>` uses an existing channel instead. Without either, the alerts are skipped with a warning. `-SkipAlerts` skips them.

The alert policies use `gcloud alpha monitoring policies`. If that component is not installed, the script prints a warning; create the policies in Monitoring, Alerting, Create policy, with the PromQL query in `deploy\alerts\*.json`. The "no successful run" alert fires straight away if the job has never run, so run the job once after deploying.

If the dataset grant on `il-gcp-prj-billing-center` fails, grant BigQuery Data Viewer to `sa-gcp-cost-reporter@il-gcp-prj-aiagentspace-ss.iam.gserviceaccount.com` from the dataset's Sharing settings.

Run the deployed job once without sending email:

```powershell
gcloud run jobs execute gcp-cost-reporter --region asia-south1 --project il-gcp-prj-aiagentspace-ss --args=run,--no-email
```

## Run history and re-runs

With `history.enabled`, each run records itself in `il-gcp-prj-aiagentspace-ss.finops_reporting`, in two tables:

- `run_log`: one row per run
- `daily_totals`: the run's daily totals
- `gsu_hours` and `gsu_daily`: hourly and daily GSU figures by model, kept beyond Cloud Monitoring's 6 weeks and used for the change analysis
- `email_log`: one row per email sent
- `export_fields`: the billing export columns each run has seen, with the date each was first seen

History is used for three things:

- a retry never emails the same report twice
- the Reconciliation sheet shows days that changed since the previous run
- in the days after the 2nd, it shows how much the previous month moved after its report

To re-run a past day without touching history:

```powershell
.\.venv\Scripts\python.exe -m cost_reporter run --report-date 2026-11-20 --no-history --no-email
```

Each email is also recorded on its own in `email_log`, so a retry after a partial failure sends only the email that is missing.

`--force-email` resends a report that was already emailed. `--email main` or `--email summary` sends only one of the two emails on a weekly or monthly run.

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
| GSU Economics | Overview by model and region, then for each model: utilisation, cost against pay-as-you-go, break-even, scenarios for 0 to 10 GSUs (and at other terms), value of each GSU, hour-of-day profile, daily economics, shared traffic by portfolio and team, traffic outside the GSU region, weights and calibration |
| GSU Orders and Changes | Orders from `gsu_orders.yaml` with status and days left, GSU fee by month and term (fee per GSU per day), the GSU fee by model and day with the source of the GSU-hours, daily cross-check of billing, Monitoring and orders, and a before-and-after table for each change in GSU count or model |
| Independent Labels | Labels outside the portfolio hierarchy, such as data_type |
| Daily Trend | Daily cost by owner and by service, with a chart |
| Movers and Anomalies | Largest changes, spikes against the 7-day average, first-seen items |
| Unlabelled | Unlabelled main-project cost, where it was attributed, and the top resources |
| Label Quality | Mandatory label compliance, merges, suggested aliases, conflicts, unmapped projects with the reason |
| New Labels | Labels (main project and BIU) new on the report day vs the day before, and on weekly runs new in the week vs the previous 7 days. Not produced for monthly runs |
| Reconciliation | Cost measures side by side, excluded rows, Pacific-day totals for console comparison, late data |
| Allocation Audit | Cost by attribution method and rule |
| Data | Flat daily table for your own pivots |
