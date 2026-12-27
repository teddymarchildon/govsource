"""Dispatch overdue workflows without duplicating active runs or tight retry loops."""
import json
import os
import sys
import time
from datetime import datetime, timezone
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


# Normal cadence, not the much longer health-alert thresholds.
CADENCES = {
    'sync-federal-register.yml': 60,
    'sync-congress.yml': 120,
    'brief-processing.yml': 30,
    'data-sync-weekly.yml': 1440,
    'fec-individuals.yml': 1440,
}
INPUTS = {'data-sync-weekly.yml': {'fec_only': 'true'}}
ACTIVE = {'queued', 'in_progress', 'waiting', 'pending', 'requested'}


def due(runs, minutes, now):
    # Include unsuccessful attempts in the cooldown to avoid a dispatch storm.
    if any(run['status'] in ACTIVE for run in runs):
        return False
    if not runs:
        return True
    latest = max(datetime.fromisoformat(run['created_at'].replace('Z', '+00:00')) for run in runs)
    return (now - latest).total_seconds() >= minutes * 60


def request(url, headers, payload=None, attempts=3, opener=urlopen, sleep=time.sleep):
    # GitHub's API intermittently returns 5xx; retry those and network errors.
    data = None if payload is None else json.dumps(payload).encode()
    for attempt in range(1, attempts + 1):
        try:
            with opener(Request(url, data=data, headers=headers), timeout=30) as response:
                body = response.read()
                return json.loads(body) if body else None
        except HTTPError as error:
            if error.code < 500 or attempt == attempts:
                raise
        except URLError:
            if attempt == attempts:
                raise
        sleep(5 * attempt)


def main(api=None, now=None):
    if api is None:
        base = f"https://api.github.com/repos/{os.environ['GITHUB_REPOSITORY']}/actions/workflows"
        headers = {'Authorization': f"Bearer {os.environ['GH_TOKEN']}",
                   'Accept': 'application/vnd.github+json', 'Content-Type': 'application/json'}
        api = lambda path, payload=None: request(base + path, headers, payload)  # noqa: E731

    now = now or datetime.now(timezone.utc)
    failed = []
    for workflow, minutes in CADENCES.items():
        # One workflow's API failure must not stop the others from catching up.
        try:
            # Separate active-run queries cover runs older than the recent history page.
            active = []
            for status in sorted(ACTIVE):
                active.extend(api(f'/{workflow}/runs?branch=main&status={status}&per_page=1')['workflow_runs'])
            runs = api(f'/{workflow}/runs?branch=main&per_page=30')['workflow_runs']
            if due(active + runs, minutes, now):
                api(f'/{workflow}/dispatches', {'ref': 'main', 'inputs': INPUTS.get(workflow, {})})
                print(f'Dispatched overdue workflow: {workflow}')
            else:
                print(f'Active or recently attempted: {workflow}')
        except (HTTPError, URLError) as error:
            failed.append(workflow)
            print(f'::warning::Could not check or dispatch {workflow}: {error}')
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
