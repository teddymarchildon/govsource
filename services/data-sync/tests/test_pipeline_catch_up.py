from datetime import datetime, timezone

import pytest
from catch_up_pipelines import due, ACTIVE

NOW = datetime(2026, 10, 19, 12, tzinfo=timezone.utc)


def run(stamp='2026-10-19T10:00:00Z', status='completed'):
    return {'created_at': stamp, 'status': status}


def test_overdue_and_empty():
    assert due([], 30, NOW)
    assert due([run()], 60, NOW)


@pytest.mark.parametrize('status', sorted(ACTIVE))
def test_active_run_prevents_duplicate_even_when_old(status):
    assert not due([run(status=status)], 30, NOW)


def test_recent_attempt_cools_down_even_after_failure():
    assert not due([run('2026-10-19T11:45:00Z')], 30, NOW)


def test_uses_latest_attempt_not_list_order():
    assert not due([run(), run('2026-10-19T11:59:00Z')], 30, NOW)


def test_exact_cadence_is_due():
    assert due([run('2026-10-19T11:30:00Z')], 30, NOW)


def test_fec_recovery_is_daily_and_does_not_repeat_reference_sync():
    from catch_up_pipelines import CADENCES, INPUTS
    assert CADENCES['data-sync-weekly.yml'] == 1440
    assert CADENCES['fec-individuals.yml'] == 1440
    assert INPUTS['data-sync-weekly.yml'] == {'fec_only': 'true'}


def test_transient_server_errors_are_retried():
    from io import BytesIO
    from urllib.error import HTTPError
    from catch_up_pipelines import request
    calls = []

    class Response(BytesIO):
        def __enter__(self): return self
        def __exit__(self, *args): pass

    def opener(req, timeout):
        calls.append(req.full_url)
        if len(calls) < 3:
            raise HTTPError(req.full_url, 500, 'Internal Server Error', {}, None)
        return Response(b'{"ok": true}')

    assert request('https://x/y', {}, opener=opener, sleep=lambda s: None) == {'ok': True}
    assert len(calls) == 3


def test_client_errors_are_not_retried():
    from urllib.error import HTTPError
    from catch_up_pipelines import request
    calls = []

    def opener(req, timeout):
        calls.append(1)
        raise HTTPError(req.full_url, 404, 'Not Found', {}, None)

    with pytest.raises(HTTPError):
        request('https://x/y', {}, opener=opener, sleep=lambda s: None)
    assert len(calls) == 1


def test_one_failing_workflow_does_not_block_others():
    from urllib.error import HTTPError
    from catch_up_pipelines import main, CADENCES
    dispatched = []

    def api(path, payload=None):
        if path.endswith('/dispatches'):
            if path.startswith('/sync-federal-register.yml'):
                raise HTTPError(path, 500, 'Internal Server Error', {}, None)
            dispatched.append(path.split('/')[1])
            return None
        return {'workflow_runs': []}

    assert main(api, NOW) == 1
    assert dispatched == [w for w in CADENCES if w != 'sync-federal-register.yml']
