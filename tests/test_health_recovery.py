"""Regression cases for overlapping PAPER producers and the independent watchdog."""
import datetime as dt
import json
from pathlib import Path
import tempfile
import unittest

from scripts.check_v3_health import audit_published
from sports_intelligence.runtime_freshness import recover_and_wait, request_recovery


class HealthRecoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.base = dt.datetime(2026, 12, 26, 5, 57, tzinfo=dt.timezone.utc)
        self.seconds = 0
        self.actions = []
        self.states = []
        self.accounts = {str(i): {'bankroll_eur': 1000} for i in range(12)}
        self.write('data/strategy_accounts_v3.json', accounts=self.accounts)
        self.write('data/global_discovery_cache_v3.json')
        self.scanner()
        self.lab()

    def now(self):
        return self.base + dt.timedelta(seconds=self.seconds)

    def write(self, name, **data):
        path = self.root / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps(data), encoding='utf8')

    def scanner(self, age=0):
        stamp = (self.now() - dt.timedelta(minutes=age)).isoformat()
        self.write('reports/latest.json', generated_at_utc=stamp)
        self.write('reports/global_discovery_latest.json', asof_utc=stamp,
                   sources=[{'queries': [{'status': 'OK'}]}])
        self.write('data/global_events_v3.json', asof_utc=stamp)

    def lab(self, age=0):
        self.write('reports/strategy_lab_latest.json',
                   asof_utc=(self.now() - dt.timedelta(minutes=age)).isoformat(),
                   accounts=self.accounts, ledger_audit={'overdue_count': 0},
                   aggregate_risk={'source_freshness_allows_new_entries': True})

    def wait(self, publish=lambda t: None, outcome='REQUESTED'):
        def sleep(seconds):
            self.assertEqual(seconds, 30)
            self.seconds += seconds

        def recover(status, repo, token, now):
            target = 'scanner.yml' if status['needs_scanner'] else 'strategy-lab.yml'
            self.actions.append(target)
            return {'status': outcome, 'workflow': target}

        recover_and_wait(self.root, 'owner/repo', 'fake', clock=lambda: self.seconds,
                         sleep=sleep, utcnow=self.now, pull=lambda *_: publish(self.seconds),
                         recover=recover, log=lambda state, **_: self.states.append(state))

    def errors(self, **kw):
        return audit_published(self.root, self.now(), **kw)[1]

    def test_fresh_no_wait_or_dispatch(self):
        self.wait()
        self.assertEqual((self.seconds, self.actions, self.errors()), (0, [], []))

    def test_pending_lab_publishes_after_46_seconds(self):
        self.lab(249)
        self.assertTrue(any('limit 4h' in e for e in self.errors()))
        self.wait(lambda t: self.lab() if t >= 46 else None, 'ALREADY_PENDING')
        self.assertEqual(self.seconds, 60)
        self.assertEqual(self.states, ['DEGRADED', 'RECOVERING', 'FRESH'])
        self.assertFalse(self.errors())

    def test_scanner_then_lab_single_dispatch_each(self):
        self.scanner(142)
        self.lab(188)
        def publish(t):
            if t == 60:
                self.scanner()
            if t == 120:
                self.lab()
        self.wait(publish)
        self.assertEqual(self.actions, ['scanner.yml', 'strategy-lab.yml'])
        self.assertFalse(self.errors())

    def test_timeout_keeps_90_minute_guard_below_four_hours(self):
        self.lab(91)
        self.wait()
        self.assertEqual(self.actions, ['strategy-lab.yml'])
        self.assertEqual(self.seconds, 600)
        self.assertTrue(any('laboratory: STALE' in e for e in self.errors()))

    def test_final_pull_can_observe_deadline_publication(self):
        self.scanner(91)
        self.wait(outcome='COOLDOWN')
        self.assertEqual(self.seconds, 600)
        self.assertTrue(self.errors())
        self.scanner()
        self.assertFalse(self.errors())

    def test_unavailable_calendar_never_passes_on_dispatch_only(self):
        (self.root / 'reports/global_discovery_latest.json').unlink()
        self.wait()
        self.assertEqual(self.actions, ['scanner.yml'])
        self.assertTrue(any('calendar: UNAVAILABLE' in e for e in self.errors()))

    def test_recovery_failure_is_not_silently_accepted(self):
        self.lab(100)
        with self.assertRaises(SystemExit):
            self.wait(outcome='GITHUB_REQUEST_FAILED')
        self.assertEqual(self.seconds, 0)
        self.assertTrue(self.errors(recovery_outcome='failure'))

    def test_fresh_timestamps_cannot_hide_failed_job_or_inconsistent_wallets(self):
        self.assertTrue(self.errors(lab_conclusion='failure'))
        self.assertTrue(self.errors(recovery_outcome='failure'))
        self.write('data/strategy_accounts_v3.json', accounts={})
        self.assertTrue(any('Account summary' in e for e in self.errors()))

    def test_active_lab_suppresses_duplicate_scanner(self):
        def api(method, path, token, payload=None):
            self.assertEqual(method, 'GET')
            pending = [{'status': 'in_progress'}] if 'strategy-lab.yml' in path else []
            return {'workflow_runs': pending}
        result = request_recovery({'needs_scanner': True, 'needs_laboratory': True},
                                  'owner/repo', 'fake', self.now(), api)
        self.assertEqual(result, {'status': 'ALREADY_PENDING', 'workflow': 'strategy-lab.yml'})

    def test_malformed_history_blocks_dispatch(self):
        def api(method, *args):
            self.assertEqual(method, 'GET')
            return {}
        result = request_recovery({'needs_scanner': False, 'needs_laboratory': True},
                                  'owner/repo', 'fake', self.now(), api)
        self.assertEqual(result['status'], 'GITHUB_REQUEST_FAILED')
