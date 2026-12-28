# GovSource data synchronization

These jobs pull public records from Congress.gov, the Federal Register,
CourtListener, and OpenFEC into the hosted Supabase database and Storage. They do not run or
require a project-local PostgreSQL server.

## Setup

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.lock
```

Required environment variables:

- `SUPABASE_URL`
- `SUPABASE_SERVICE_ROLE_KEY` (server-side ETL only; legacy `SUPABASE_KEY` is
  accepted temporarily with a warning)
- `CONGRESS_API_KEY` for Congress jobs
- `FEC_API_KEY` for committee-contribution imports
- `COURT_LISTENER_API_KEY` for CourtListener jobs
- `OPENAI_API_KEY` for AI topic classification

Apply the migrations under `apps/web/supabase/migrations` to the hosted
Supabase project before running the jobs. The integrity migration adds the
unique keys and service-role-only transaction functions used by the scripts.

## Operational behavior

- Network requests use bounded timeouts, retry transient failures, respect
  `Retry-After`, and follow upstream pagination.
- CourtListener API calls use a default 72-second request interval, and opinion
  updates additionally have a 120-request run budget. These defaults stay
  within the standard 50/hour and 125/day authenticated quotas; accounts with
  a different quota can override them with
  `COURT_LISTENER_MINIMUM_REQUEST_INTERVAL` and
  `COURT_LISTENER_MAX_API_REQUESTS`.
- CourtListener opinion updates use source `date_modified` checkpoints with a
  short overlap window.
- CourtListener content is downloaded only when its source SHA-1 changes. PDF
  downloads prefer CourtListener's durable Storage copy and use an
  unauthenticated HTTP session so the API token is never sent to another host.
- A failed or incomplete fetch is never treated as a successful empty result.
- Child collections are reconciled atomically after their complete source data
  has been fetched and validated.
- `--skip-storage` and `--skip-details` omit unavailable fields instead of
  clearing previously stored values.
- Each command logs a structured `data_sync_summary` and exits nonzero when any
  record fails.

Run the test suite with:

```bash
pytest -q
```

### Targeted source refreshes and Brief imports

Refresh exact Congress records without depending on the bounded newest-first
daily window:

```bash
python scripts/sync_bills_supabase.py --bill HR-6644 --bill HR-6633
```

Before August 2026 the bill sync could store the actions of a same-numbered bill
from another Congress, or none. `repair_bill_actions.py` finds those bills,
removes only actions proven to belong to the other bill, and restores the
official history. It is a dry run unless `--write` is supplied, which also needs a
`--backup` file for the actions being replaced. It does not
queue bills from past Congresses for Briefs. A full run takes about an hour.

```bash
python scripts/repair_bill_actions.py --congress 119 --report repair.json
python scripts/repair_bill_actions.py --congress 119 --write --backup before.jsonl
```

Brief manifests are validated and resolved without writes by default. Pass
`--write` only after the dry run succeeds; imported Briefs are forced to
`review` status and remain hidden from public readers until an editor publishes
them through the admin UI.

```bash
python scripts/import_briefs_supabase.py /path/to/brief-manifest.json
python scripts/import_briefs_supabase.py /path/to/brief-manifest.json --write
```

Classify the most recently updated, currently unclassified agency documents
and Supreme Court clusters from the last 90 days. Classification is a dry run
unless `--write` is supplied. Use `--list-only` to inspect the bounded queue
without making OpenAI requests.

```bash
python scripts/classify_topics.py --list-only
python scripts/classify_topics.py --limit 100 --lookback-days 90
python scripts/classify_topics.py --limit 100 --lookback-days 90 --write
python scripts/classify_topics.py --record-type cluster --limit 25 --write
```

The default model is `gpt-6-luna`; override it with `--model` or the
`OPENAI_TOPIC_MODEL` environment variable. Each successful classification is
immediately stored as an approved primary topic plus up to two approved
secondary topics. The job records the model, prompt version, response ID,
token usage, source timestamp, and a content fingerprint in assignment
evidence.

## Scheduled GitHub Actions

Three scheduled workflows under `.github/workflows` run bounded synchronization jobs:

- `data-sync-daily.yml` refreshes recent bills and their actions, Federal
  Register documents, and Supreme Court opinions at 04:17 UTC each day. Each
  Federal Register sync scans up to two pages of 100 records per document type.
  It skips records with all advertised formats stored, continues past existing
  records, and retries gaps and missing formats within that window.
- `data-sync-weekly.yml` refreshes courts, Congress members, Federal Register
  agencies, and agency relationships at 06:43 UTC each Sunday. An independent
  FEC job attempts direct party/PAC contribution refreshes daily at 06:43 UTC
  for the current reporting period, resuming saved pages. Individual receipts
  refresh daily at 10:43 UTC. Reference data still runs only on Sundays. See [FEC donations](FEC_DONATIONS_PROPOSAL.md)
  for the schema, local setup, pilot commands, coverage, and recovery.
- `topic-classification.yml` classifies up to 100 of the most recently updated
  unclassified agency documents and court clusters from the prior 90 days at
  05:47 UTC each day. Its manual trigger exposes the batch size, lookback, and
  record type.

These workflows can also be started from the repository's **Actions** tab with
the **Run workflow** button. The continuous pipeline uses separate source locks;
see BRIEF_PIPELINE.md for the current schedule and activation rules.

The manual **Recover Federal Register documents** workflow (`data-sync-recovery.yml`)
uses the Federal Register lock and accepts up to 100 space-separated document numbers. Use it
to recover older failures outside the daily window, such as
`2026-17366 X26-20831 X26-10831`. It forces a fresh attempt for each requested
record. The equivalent local command, with server credentials configured, is:

```bash
python scripts/sync_federal_register_docs.py \
  --document-number 2026-17366 \
  --document-number X26-20831 \
  --document-number X26-10831
```

Agency detail requests are paced at 3.6 seconds, with 60- and 120-second cooldowns
if HTTP 429 persists after the HTTP client's retries. File downloads and
idempotent uploads have three complete-transfer attempts for transient failures.
Authorization errors and exhausted retries still fail the job.

Federal Register 404/410 responses for alternate file formats are warnings when
another format is available. Existing storage paths are preserved; missing
paths and their source URLs remain on the record for recovery scans. A record
whose advertised content is entirely unavailable still fails. Daily recovery is
bounded by its scan window; use the manual workflow for older incomplete records.

Scheduled jobs install the minimal pinned dependency set in
`requirements.runtime.txt`; development and test tools are intentionally not
installed on the runner.

Configure these repository Actions secrets before the first run:

- `SUPABASE_URL`
- `SUPABASE_SERVICE_ROLE_KEY`
- `CONGRESS_API_KEY`
- `FEC_API_KEY`
- `COURT_LISTENER_API_KEY`
- `OPENAI_API_KEY`

Keep the service-role key in Actions secrets only. Never commit it or expose it
to frontend code. Apply the Supabase migrations before enabling the schedules.

For initial setup, manually run **Weekly reference data sync** first so court
and agency reference rows exist, then manually run **Daily data sync**. Review
the first few run durations and upstream request volumes before increasing the
bounded page and record limits in the workflow files.

## Congress member roster

`refresh_member_roster.py` decides who is in office by comparing the
`congressman` table with the official [House Clerk](https://clerk.house.gov/xml/lists/MemberData.xml)
and [Senate](https://www.senate.gov/general/contact_information/senators_cfm.xml)
rosters. It records when and why service ended, adds new members, and updates
the chamber, state and district of sitting members. It never deletes anyone, so
their bills, briefs and contributions stay linked. It needs no Congress.gov key.

```bash
python scripts/refresh_member_roster.py --report reports/member-roster.json  # preview
python scripts/refresh_member_roster.py --write
```

- `in_office` is null until a member is first reconciled; the site then falls
  back to open terms from Congress.gov.
- The Clerk publishes dates for House departures. The Senate does not, and both
  rosters can lag by days, so add those to `data/member_service_overrides.json`
  with a source. An override wins over a roster that still lists the member.
- At a new Congress the job changes nothing until both chambers publish rosters
  for it, and fails if that takes more than 14 days. Members missing from the new
  rosters are recorded as `term_ended` on January 3.
- More than 25 departures at once (150 in the first 60 days of a Congress) stops
  the run unless `--allow-large-change` is passed.

`refresh-member-roster.yml` can always be run manually, as a preview unless
**write** is ticked. Its daily schedule runs only when the repository variable
`MEMBER_ROSTER_ENABLED` is `true`; apply the
`20261227230000_member_service_status.sql` migration first. The weekly member
sync still supplies term history and party changes from Congress.gov.

## FEC candidate-to-member mapping

Itemized individual records and employer/occupation summaries are maintained by
the separate [individual-contributions importer](FEC_INDIVIDUALS.md), with its own
weekly workflow and resumable per-campaign publication.

The weekly FEC job runs the mapping backfill after a successful import and saves
its report as an Actions artifact. After manual imports, run it explicitly. The
script defaults to a dry run and uses exact FEC/Bioguide crosswalk IDs, never name-only matching:

```bash
python scripts/map_fec_candidates.py --report /tmp/fec-member-preview.json
python scripts/map_fec_candidates.py --write --report /tmp/fec-member-results.json
```

For a reproducible source, pass the preview's revision with `--source-ref`.
Existing links are preserved, conflicts are reported, and unmatched candidates
stay unlinked. No FEC API key or schema change is needed. See
[the mapping details](FEC_DONATIONS_PROPOSAL.md#backfill-congress-member-links).

## Continuous brief generation

See [BRIEF_PIPELINE.md](BRIEF_PIPELINE.md) for the new models, split ingestion workflows, evidence verification, admin controls, activation steps and recovery procedures. The legacy daily workflow remains available until `BRIEF_PIPELINE_ENABLED=true`; automatic publication starts paused independently.
