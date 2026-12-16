# NPPES Automation Agent

## Roadmap

| Phase | Status | Scope |
| --- | --- | --- |
| 1. Database connectivity | **Complete** | Verify Windows Authentication and read access to all three NPPES tables in Dev. |
| 2. Monthly CMS download | **Complete** | Find and download the monthly NPPES Version 2 full replacement ZIP, validate the archive, and skip releases already downloaded and verified. [CMS NPI download files](https://download.cms.gov/nppes/NPI_Files.html) |
| 3. File inspection and mapping | **Complete** | Map the primary provider CSV to Dev, verify keys and column widths, and check a sample of the November release. |
| 4. SQL Server import | **Complete** | Load and validate both Dev staging tables, then promote the validated release to the main tables in one transaction. |
| 5. Import verification, history, and backups | **Complete** | Reconcile row counts, report rejected rows, record the import outcome, and verify a recoverable backup of the prior release before future promotions. |
| 6. Monthly scheduling and monitoring | **Complete** | Run the pipeline from Windows Task Scheduler and monitor daily attempts, release state, and import outcomes. |
| 7. Preserve deactivated provider details | **Complete** | Preserve existing provider details when an NPI deactivates, apply its deactivation information, and handle reactivation. |
| 8. Weekly incremental updates | **Complete** | Discover and process weekly releases in order, track their coverage, and coordinate them with the monthly baseline. |
| 9. Import all provider columns | **Complete** | Import all 330 main-provider CSV columns, expand the final and staging schemas, and verify wider imports and backups. |
| 10. Completion notifications | **In progress** | Send approved success, failure, and warning notifications through the company Teams workflow. |
| 11. Secondary practice locations | Planned | Import the PL supplemental file into a new related table, preserve raw values, and add cleaned ZIP, telephone, and fax columns. |

## Provider audit timestamps

The final provider-details table now requires nullable `datetime2(7)` audit fields:
`InsertedUTC` records the first insertion by this application, and `LastUpdatedUTC`
records insertion or the latest effective data change. Unchanged rows keep their
timestamps. Existing rows retain NULL insertion times because their original
insertion dates are unknown. The migration initializes their last-updated time
from the existing `ImportedUTC` value, which remains maintained for compatibility.
These UTC audit fields are separate from the dates supplied by CMS.

Run `migrate_provider_timestamps.py --sql-server <server>` to preview, then add
`--apply` to migrate the final details table transactionally. This can update
millions of existing rows; run while the scheduled import is idle. Repeated
migrations do not reset timestamps. Staging and historical backup tables are
unchanged. Run readiness checks after migration, before deploying the updated
importer. The Dev migration committed on November 24, 2026. A fresh connection
verified 9,922,896 provider rows, all with NULL insertion times and populated
last-updated times. The updated importer was deployed to the server before the December monthly import; updated audit timestamps were observed in that run.

## Phase 1 — Database connectivity

The database check uses Python 3.14.4, `pyodbc`, Microsoft ODBC Driver 17 for SQL Server, and Windows Authentication. Run it from the company network or while connected to the company VPN. The connection to the Dev database uses encryption and skips server certificate validation.

In the PyCharm terminal with the project virtual environment active, run:

```powershell
python -m pip install pyodbc
$env:NPPES_SQL_SERVER = "your-sql-server-hostname"
python test_database.py
```

For the PyCharm Run button, set `NPPES_SQL_SERVER` in the script's run configuration.

The script confirms the connection and checks these tables:

- `dedup.NPPES_reference`
- `dedup.NPPES_provider_details`
- `dedup.NPPES_import_history`

For each visible table, it prints the column names and up to three sample rows without a defined sort order. All queries are read-only. A live run verified read access to all three tables.

## Phase 2 — Monthly CMS download

Run release discovery from the PyCharm terminal:

```powershell
python download_nppes.py
```

The script prints the latest monthly Version 2 full replacement release and its ZIP URL. To download it, run:

```powershell
python download_nppes.py --download
```

The archive is about 1 GB and is saved under the Git-ignored `downloads/` folder. The script checks for the provider CSV and verifies the ZIP's integrity before saving it under its final name. On a rerun, it reuses a local copy that passes the same checks. The ZIP stays compressed for the file inspection phase.

## Phase 3 — File inspection and mapping

The November 2026 primary provider CSV has 330 columns and is about 11.8 GB uncompressed. The inspection script reads the CSV directly from the ZIP and checks the header, row shape, NPI, entity type, and dates for the first 10,000 records by default:

```powershell
python inspect_nppes.py downloads/NPPES_Data_Dissemination_November_2026_V2.zip
```

The initial 3 reference mappings and 115 provider-detail mappings matched the live Dev column names. The first 10,000 November records passed inspection and fit the Dev text column widths. Phase 9 expands the provider-detail mapping to all 330 source columns.

| Dev table | Source and key |
| --- | --- |
| `dedup.NPPES_reference` | Take NPI, entity type, and deactivation date from the primary provider CSV. The primary key is NPI and SQL Server supplies the default for `LastUpdated`. |
| `dedup.NPPES_provider_details` | Use the primary provider CSV for names, addresses, dates, authorized officials, and the 15 taxonomy and license groups. The primary key is NPI and SQL Server supplies the default for `ImportedUTC`. |
| `dedup.NPPES_import_history` | Use release metadata and the final imported row count. The primary key is `ReleaseName` and SQL Server supplies the default for `ImportedUTC`. |

The initial mapping covers the primary provider CSV. The endpoint, secondary practice location, and other-name CSVs have no dedicated destination among these three tables. The loader will need to validate each record as it streams the full release.

## Phase 4 — SQL Server import

To validate the first 10,000 provider records without connecting to SQL Server:

```powershell
python stage_nppes.py downloads/NPPES_Data_Dissemination_November_2026_V2.zip --sample-rows 10000
```

Omit `--sample-rows` to validate the full CSV locally. The explicit `--stage` option instead streams the full release into `dedup.NPPES_Reference_Staging` and `dedup.NPPES_Provider_Details_Staging`. It requires the Dev connection settings from Phase 1 and both staging tables to be empty. It commits only after row counts and NPI sets agree. A failure rolls back both inserts.

The full November 2026 dry run passed CSV structure and format checks for 9,891,116 provider records. The live Dev load committed 9,891,116 rows to each staging table after verifying row counts and matching NPI sets. The load took about 2 hours and 19 minutes. Promotion then committed in about 3 minutes and 19 seconds after confirming that both final tables contained all staged NPIs.

Check the committed staging tables before promotion:

```powershell
python promote_nppes.py --expected-rows 9891116
```

Use the row count reported by the staging loader for the release being promoted. To promote, add `--apply --backup-label <prior-release> --source-url <staged-release-url>`. Use the CMS ZIP URL printed by the downloader for the release you staged. The backup label identifies the release currently in the final tables.

Before updating either final table, the script locks both tables and streams their current rows into a ZIP under the Git-ignored `backups/` folder. Use `--backup-dir` to select a different approved location. The ZIP contains a manifest with the release label, column names and types, and row counts. Each table is stored as UTF-8 JSON Lines with values in manifest order, ISO dates and timestamps, and explicit JSON nulls. The script verifies the row counts and ZIP integrity before it updates either final table. Plan for extra time and local disk space because both tables are exported while the locks are held.

Promotion updates changed rows and inserts new NPIs in one transaction. It checks that every staged NPI is present before committing. Existing NPIs absent from staging are preserved, and staging remains available for reconciliation. The backup remains available if a subsequent promotion step fails. Backup creation was added after the November promotion and verified with fixtures. The live backup and restore rehearsals subsequently passed; see Phase 5.

## Phase 5 — Import history and table backups

A successful promotion records the ZIP filename, source URL, and validated staging row count in `dedup.NPPES_Import_History`. SQL Server supplies the UTC import time. The history record and both final-table updates commit together. A release already in history is rejected before any backup or update.

ZIP is the default backup mode. Add `--backup-mode tables` to copy both prior final tables into new, release-labeled and UTC-timestamped snapshot tables in `dedup`. The script verifies both snapshot counts before updating the final tables, then commits the snapshots, updates, and import history together. The snapshots copy the columns and data. Their source indexes and constraints stay on the original tables. Table mode requires permission to create tables in Dev and alter the `dedup` schema.

The live Dev rehearsal reused the committed November 2026 staging data. It finished in about 5 minutes and 30 seconds. A fresh connection verified 9,891,116 rows in each backup table and the November import history row with the same count and its CMS source URL. Both snapshots restored into session-local tables, with matching counts, unique NPIs, and matching field values. The temporary tables were removed after verification.

A separate end-to-end rehearsal downloaded and validated a fresh November ZIP, then loaded and promoted all 9,891,116 provider records through isolated Dev tables. A fresh connection verified both final row counts, exact backups of the 100-row baseline in each table, and one matching import-history entry. The SQL phase took about 2 hours and 40 minutes. The rehearsal tables were removed afterward.

If CSV record validation fails, the staging loader stops and writes a JSON report under the Git-ignored `reports/` folder. It identifies the first rejected record by archive, CSV member, record number, starting line, field when available, and reason. Provider values are omitted. During live staging, the load rolls back. Archive, header, and database errors are reported separately because they may have no identifiable CSV record.

## Phase 6 — Monthly scheduling and monitoring

The [monthly import skill](skills/nppes-monthly-import/SKILL.md) describes the operating rules. The Windows runner checks the current Eastern-time month, retries transient CMS failures up to four times with ten minutes between attempts, and stops polling once the archive is verified. A completed month exits before contacting CMS.

On the intended Windows host, install the dependencies in the project virtual environment. The scheduled check runs daily at 6:00 a.m. Eastern. The registration script uses the signed-in Windows account, which must have access to the company network or VPN. After a reboot, sign in again if Windows has returned to the sign-in screen.

```powershell
python -m pip install pyodbc tzdata
.\register_monthly_task.ps1 -SqlServer 'your-sql-server-hostname' -BackupMode tables -ReadinessOnly
```

Review the readiness task's last run result and `monthly-work/monthly.log`. Exit code 0 indicates the CMS and Dev checks passed. Exit code 1 indicates a deployment blocker. To repeat the test, start the existing `NPPES Monthly Import Readiness` task from Task Scheduler. After the checks pass, register the daily task:

```powershell
.\register_monthly_task.ps1 -CheckTime '06:00' -SqlServer 'your-sql-server-hostname' -BackupMode tables
```

Before enabling the schedule, reconcile any staging rows left by earlier manual imports. The automated loader starts with empty staging. It loads and validates the release, backs up both final tables, promotes the rows, records import history, and truncates both staging tables before committing the SQL transaction. If any step fails, SQL Server rolls back the transaction. The scheduled account needs `ALTER` on both staging tables, plus the existing load, promotion, and backup permissions. If import history is empty, pass `--initial-backup-label` on the first live run to identify the data being backed up.

Review `monthly-work/monthly.log`, `monthly-work/state.json`, and Task Scheduler's last run result. A processing failure requires operator review. After resolving the issue, rerun `python run_monthly_nppes.py --resume` with the same SQL Server, backup mode, and work directory. The runner checks committed import history before retrying. Rejected CSV records are recorded under `reports/`. Outbound notices remain phase-ten work.

A one-time Task Scheduler test on the development PC launched Python 3.14.4 under the intended Windows account, reached the CMS listing, and wrote a local readiness log. Before the one-time Dev staging cleanup, the November history entry and staged NPIs were checked against the final tables. A fresh connection verified that both staging tables were empty and November history remained intact. The follow-up readiness check passed on the PC. Server readiness subsequently passed. The December 14 scheduled import completed successfully (Task Scheduler result 0), committing 9,953,620 records at 08:39 Eastern after starting at 06:00. Both staging tables were empty afterward, and the December history row matched the count and CMS source URL.

## Phase 7 — Preserve deactivated provider details

For an existing NPI, promotion treats an incoming record as deactivated when it has a deactivation date and its reactivation date is absent or no later than that deactivation date. It preserves the existing provider details and applies the incoming deactivation date. It applies a supplied deactivation reason and retains the existing reason when the source reason is missing. The reference table retains its existing entity type when a deactivated source omits it.

An incoming record with a reactivation date later than its deactivation date follows normal provider updates. A record with no deactivation date also follows normal updates, including clearing fields when the active source contains blanks. Previously unseen NPIs are inserted with the information available in the source.

The update timestamp changes only when an effective stored value changes. Synthetic SQL tests using the complete Dev column definitions passed for field preservation, missing reasons, repeated imports, reactivation, subsequent deactivation, active updates, and previously unseen deactivated NPIs. The test used session-local tables and rolled back afterward. The full December live verification passed, including 364,367 existing deactivated providers, 793 newly deactivated providers, and 53 reactivated providers. Effective stored values matched the preservation rules across all 330 source fields. Existing data already absent from the final tables can only be recovered from an earlier source or backup.

## Phase 8 — Weekly incremental updates

The daily runner accepts `--include-weekly`. The scheduler registration script accepts `-IncludeWeekly` when weekly processing is ready to deploy. The same task and work-directory lock coordinate both monthly and weekly imports.

Weekly processing uses the latest committed monthly release, including a prior month's release while a new monthly file is unavailable. It reads the monthly provider CSV's end date to establish coverage. On its first run, it may download the imported monthly ZIP to determine that date. It then selects all available Version 2 weekly files whose end dates extend coverage and imports them oldest first. An overlapping first week is eligible. A missing week stops processing before any later week is applied. Each weekly release receives its own committed history entry. No weekly imports are permitted before an initial monthly baseline is committed.

Each weekly import uses the existing staging, validation, prior-data backup, promotion, and transactional staging truncation. Deactivated records retain the provider details required by Phase 7. The configured backup mode applies to every weekly import, so table mode creates a pair of full prior-data snapshots for each imported week.

The job continues checking for eligible weeklies across month boundaries without waiting for a new monthly baseline. For example, the November 30-December 6 weekly file can extend November's baseline. When a monthly file arrives, its actual provider CSV coverage date must include every committed weekly end date; the monthly label alone is insufficient. A snapshot covering December 6 can replace the data already updated through that date, and subsequent weekly selection skips dates covered by the new baseline. An older monthly snapshot is held before staging or promotion, retained as ready for operator review, and logged with a warning; weekly processing can continue from the last committed baseline. The job does not automatically replay weekly releases over a stale monthly snapshot. Review or replace a held archive before attempting its import. Processing failures still stop the run and require recovery. The shared `cms-attempts.json` file limits CMS attempts across both workflows to five per day.

The month-boundary change has passed 20 local regression tests, including cross-month weekly loading, duplicate avoidance, selecting the latest baseline across a year boundary, requiring an initial baseline, and monthly coverage checks. The change was deployed and verified on the server: the cross-month weekly release ending December 6 committed 31,572 records using the November baseline. Verification checked five committed weekly releases and confirmed December monthly coverage through December 13. Existing SQL history and work-directory state are reused; do not clear them to deploy this change.

Weekly release state is stored in `monthly-work/weekly-state.json`. A weekly processing failure stops subsequent weeks and requires operator review followed by `--resume --include-weekly`. Committed SQL history resolves a restart after commit. The weekly option is enabled on the server and successful weekly commits have been verified.

Both November weekly archives passed full CSV validation, with 31,562 and 29,288 provider records. A SQL rehearsal imported them in date order through uniquely named temporary tables. It verified 59,934 distinct final NPIs, two import-history entries, preservation of an existing deactivated provider's details, and empty staging after each promotion. All temporary tables were removed afterward. Automated regression checks cover ordered selection, overlapping coverage, missing weeks, blocked hosts, shared retry limits, monthly coverage protection, commit recovery, and stopping on a failed week.

## Phase 9 — Import all provider columns

The provider-details mapping now covers every one of the 330 columns in the main provider CSV. The 215 added fields contain 50 groups of other-provider identifiers, type codes, states, and issuers, plus 15 taxonomy groups. Staging has these source columns plus `ImportedUTC`, for 331 columns. The final table additionally has `InsertedUTC` and `LastUpdatedUTC`, for 333 columns. Leading zeroes in identifiers and type codes are stored as text.

The migration adds nullable `nvarchar` fields to the existing tables and verifies compatible definitions on reruns. The added fields use CMS's documented maximum lengths of 20, 2, 2, and 80 for identifier groups and 70 for taxonomy groups. The CSV validator checks these limits in UTF-16 units and reports the first overlength record. [CMS file layout](https://www.cms.gov/regulations-and-guidance/administrative-simplification/nationalprovidentstand/downloads/data_dissemination_file-readme.pdf)

Inspect the required changes before deploying to another database environment:

```powershell
python migrate_provider_columns.py --sql-server your-sql-server-hostname
python migrate_provider_columns.py --sql-server your-sql-server-hostname --apply
```

Apply the schema migration before running the expanded importer. The migration targets the configured Dev database and changes both provider-details tables in one transaction. Readiness checks and import entry points verify the expanded definitions.

An isolated SQL rehearsal verified migration, idempotent reruns, preservation of existing rows, a 1,001-record import, active-source values, a 331-column backup, and preservation of all added fields during deactivation. All 330 headers matched the monthly and weekly files. The monthly sample and both complete weekly files passed CSV validation.

The Dev migration added 215 nullable fields to each provider-details table. Verification found 331 columns in each table, 9,891,116 rows in the final table, and zero staging rows. A second migration inspection reported zero columns to add. An isolated failure test confirmed that an incompatible definition in the second table rolls back the first table's additions.

The December monthly import populated the expanded fields for active providers. Full verification compared all 330 source fields against the effective values in all 9,953,620 final provider records, with zero differences. Weekly imports populate only the NPIs in those updates. Deactivated providers retain prior details, including unknown values; previously suppressed details require an earlier source or backup.

## Phase 10 - Completion notifications (in progress)

Add success, failure, and warning notifications through the IT-provided Teams workflow. Read the webhook URL from `NPPES_TEAMS_WEBHOOK`, available to the scheduled task account; never store it in source code or logs. Confirm recipients and the workflow payload before live testing.

The runner now queues a success card after each monthly or weekly promotion returns
from its committed transaction. Cards include the release, processed record count,
server, UTC timestamp, and event ID. Held monthly snapshots generate a warning;
unsuccessful runs generate a failure with recovery guidance. Ordinary unpublished
days and already-completed releases produce no new notices. Failure notices are
deduplicated per local calendar day; held-release warnings and success notices are
deduplicated by release. Readiness-only checks send no notices.

Pending and accepted notices are stored in `monthly-work/notifications.sqlite3`,
excluded from Git. Pending deliveries retry at the next normal scheduled run and
after new notices are queued. A notification failure leaves the import outcome
unchanged. Keep this queue with the work-directory state and use the existing run
lock; do not run independent notification senders concurrently. The workflow URL
must use HTTPS on the approved Power Platform environment domain; redirects are
rejected. The payload follows the IT-provided Adaptive Card envelope described in
[Microsoft's Teams workflow documentation](https://learn.microsoft.com/en-us/connectors/teams/).

For the unattended Windows account, configure the variable persistently (enter
the secret through a masked prompt rather than pasting it into command history):

```powershell
$teamsSecret = Read-Host 'Teams workflow URL' -AsSecureString
$teamsCredential = [System.Net.NetworkCredential]::new('', $teamsSecret)
[Environment]::SetEnvironmentVariable('NPPES_TEAMS_WEBHOOK', $teamsCredential.Password, 'User')
Remove-Variable teamsSecret, teamsCredential
```

Run this under the scheduled account. A user environment variable is persistent
but is not encrypted secret storage; apply your IT account/access policy. Refresh
the scheduled account's logon session before testing so unattended processes see
the variable. The URL is never committed or logged by the sender. The workflow
determines the approved channel and recipients; there are no recipient overrides.

After configuring the variable, explicitly send a test without accessing CMS or SQL:

```powershell
& .\.venv\Scripts\python.exe -B run_monthly_nppes.py --test-notification
```

This sends a labeled test card and also retries pending notices. Exit 0 means the
test request was accepted; exit 1 means it is still pending. Confirm the card in
the approved Teams channel before enabling production notices. Each explicit test
has a unique ID, so repeating the command creates another test message.

Local mocked tests cover the card, pending retries, duplicate prevention, secret-safe
errors, endpoint validation, redirect rejection, and post-processing success.
On December 16, 2026, the local test was accepted by the workflow and its labeled
test card was confirmed visible in the approved Teams channel. All 38 local tests
passed. The server was updated from main, and its direct notification test returned
exit code 0 with a test card showing the server name confirmed in Teams.

A separate on-demand scheduled test using the import task's Windows account and
Python executable also passed: task state Ready, LastTaskResult 0, and a new test
card confirmed in Teams. This verifies that the scheduled account can access the
saved webhook and deliver notifications. These tests did not run an import.

Phase 10 remains **In progress** until the first success notification from an
actual automated monthly or weekly import is confirmed in Teams. Leave the normal
import schedule enabled; do not rerun an already committed release just to obtain
a notification. HTTP acceptance alone confirms the workflow accepted the request,
not that a person received it. A crash after delivery but before recording acceptance
can duplicate a notice; a crash between SQL commit and queuing can miss one.
Resolve uncertain outcomes using SQL history and the queue rather than rerunning
an import to obtain a notification.

## Phase 11 - Secondary practice locations

Import the `pl_pfile` supplemental CSV supplied in monthly and weekly dissemination
archives. This contains non-primary practice locations; primary practice addresses
remain in provider details. Create a new related Dev table, provisionally named
`dedup.NPPES_Practice_Locations`, with one row per location and an NPI link to the
provider. NPI alone cannot be the table's primary key because providers may have
multiple locations. Final keys, staging, backup, and migration design are pending.

Retain every source field unchanged, including address lines, city, state, country,
postal code, telephone, telephone extension, and fax. Keep these as appropriate
text fields to preserve leading zeroes. Add three separate derived columns:

| Raw source value | Additional cleaned value | Planned rule |
| --- | --- | --- |
| Postal code | ZIP5 | For recognized U.S. addresses, accept a five-digit ZIP or valid nine-digit ZIP+4 (with or without its hyphen); store the first five digits as text. |
| Telephone | TelephoneFormatted | Format a valid ten-digit U.S. number as `XXX-XXX-XXXX`; retain the telephone extension separately. |
| Fax | FaxFormatted | Format a valid ten-digit U.S. number as `XXX-XXX-XXXX`. |

Do not overwrite raw values or force international, malformed, or ambiguous values
into U.S. formats. Leave the derived value NULL when normalization is not possible
and record a validation status or reason; distinguish blank values from invalid
ones. Define handling of country-code prefixes and blank country codes during
implementation, with representative source examples and regression tests.

Before live loading, verify the supplemental files' monthly/weekly coverage and
their behavior for deleted locations, deactivated providers, and providers whose
location list becomes empty. Specify reconciliation rules so weekly changes do
not create duplicate or stale locations, and preserve existing provider details.
Include transactional loading, verification, recoverable backups, release history,
and audit timestamps in the implementation design.

This is a roadmap addition only. No practice-location table has been created and
no PL records have been imported.

## Deferred backup-file transfer and cleanup

Retain the original CMS monthly and weekly ZIP downloads unchanged, separately
from ZIP exports of database snapshots. The scheduled runner currently keeps
source archives in `monthly-work/archives`; database ZIP exports use
`monthly-work/backups` when ZIP mode is enabled. Source archives are not deleted
after import. They include supplemental CSVs and documentation that database
exports do not replace.

In the later backup-storage phase, keep one related folder per monthly or weekly
import under the configured backup share. Each folder contains the original CMS
ZIP, the related pre-import database-backup ZIP, and a verification manifest;
do not split these into separate category folders. The manifest must identify
the incoming release and the prior release represented by the database backup,
along with row counts and checksums. Verify destination checksums and retain the
original source filenames. Export and verify existing
database backup-table pairs before considering their deletion. Successful export,
transfer, or database-table cleanup must not trigger deletion of CMS source ZIPs.
Any future local or shared source-archive retention/deletion policy requires
separate agreement. Keep share configuration outside source code. This transfer
and cleanup workflow is deferred; no database backup tables have been deleted.

## Read-only verification of phases 7-9

`verify_nppes_import.py` streams the committed monthly provider CSV and compares
all 330 mapped source fields against the final details table, plus the reference
fields. For existing deactivated providers it checks retained values against the
exact pre-import backup pair; deactivation date and reason follow their separate
update rules. Reactivated and active providers must match the source, including
blank fields. Reports include counts for new, newly deactivated, and reactivated
providers, field-level discrepancy counts without provider values, final/backup
counts and NPI checks, and weekly history/coverage evidence. A category with zero
observed records is not live verification of that behavior.

Use the monthly ZIP retained on the server and the common suffix from its backup
pair. For example, from the server project folder:

```powershell
& .\.venv\Scripts\python.exe -B verify_nppes_import.py `
  .\monthly-work\archives\NPPES_Data_Dissemination_December_2026_V2.zip `
  --sql-server your-sql-server-hostname `
  --backup-suffix NPPES_Data_Dissemination_113026_120626_Weekly_V2_20261214T133017574652Z
```

Default execution requires snapshot isolation already enabled in Dev; the verifier
never changes database settings. A read-only precheck on December 14 found it OFF.
As an alternative, `--lock-tables` holds shared locks on history, final tables,
and the selected backup pair for the entire comparison. This blocks import writes
and must be scheduled during a quiet maintenance window, avoiding the daily task.
No SQL Server data or objects are created, modified, or deleted in either mode.

The December verification is a manual validation step, not part of every scheduled
monthly or weekly import. Its hidden worker runs on the development workstation,
separately from the server's `NPPES Monthly Import` scheduled task. During this run,
progress and errors are retained under `reports/verification-progress.log` and
`reports/verification-errors.log`; the final result is
`reports/december-2026-verification.json`. A progress line means records have been
compared, not that the full run has passed. Require the final JSON's `passed: true`
and review its observed deactivation/reactivation counts before closing phases.
Keep the workstation awake, signed in, and connected to the VPN until the worker
ends. Its database read locks release when its connection closes. No phase should
be marked verified merely because the chat timer ended or the scheduled task is
Ready. Use `reports/verification-worker.pid` to identify this separate worker.

If a cache is supplied with `--backup-cache` after an interruption, the verifier
checks its identity and counts and then compares every cached value with the
freshly locked backup pair before using it. It does not trust counts alone or
combine partially completed source comparisons from different database views.

The full scan can take hours and creates a temporary compressed SQLite cache on
the local temporary drive, removed on normal completion or handled failure. Allow
sufficient temporary disk space; a forced process termination can leave the cache
for manual cleanup. The cache contains provider data and should be kept on an
approved protected drive. Aggregate results are written to the ignored
`reports/import-verification.json` only after a completed comparison. Check the
process exit code and current report, not an earlier successful report. A later
committed release prevents comparison against final tables because those would
represent a different point in time.

The full December verification completed successfully (`passed: true`, no differences). The local aggregate report is `reports/december-2026-verification.json` and is excluded from Git. This closes phases 6–9 with the following evidence:

| Check | Verified result |
| --- | --- |
| Final reference and details | 9,953,620 rows each, with matching unique NPIs |
| Prior-release backup pair | 9,942,573 rows each |
| Source-field comparison | All 330 fields across every source record; zero differences |
| Preservation and reactivation | 364,367 existing deactivated, including 793 newly deactivated; 53 reactivated |
| New providers | 11,047, including 9 already deactivated |
| Release coordination | Five weekly history entries verified; December coverage through December 13 |

The verifier finished and released its database read locks. It performs no database writes. Phase 10 (completion notifications) is deployed and awaiting verification of the first automated import notification; phase 11 secondary practice locations and the deferred backup-transfer work remain planned.

## Branches

Use `main` for verified milestones and `development` for ongoing work. See [AGENTS.md](AGENTS.md) for push and merge permissions.
