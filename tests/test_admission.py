"""Feedback-driven next-session candidate admission contracts.

Covers the operational story from the task: board A has one localized
awards-segment delay while its other segments stay stable; board B is clean
all event but runs older legacy firmware.  The admission must rule A out of
the awards segment only (and price the whole-event-ban alternative), keep B
as a legacy manual fallback, honour the deadline cutoff, issue each admission
number once with immutable read-back, and reject endpoints that miss cues,
exceed audio/frame timing or lack capacity.
"""
import json
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from service.application import Application
from service.domain import admission
from service.domain.workflow import ACTIONS, configure
from service.errors import ServiceError
from tests import FIXTURE_DIRECTORY

REPO_ROOT = Path(__file__).resolve().parents[1]
SCOPE = 'river-track'
ISSUE = admission.ISSUE_ACTION
READ = admission.READ_ACTION
HISTORY = admission.HISTORY_ACTION
PREVIEW = admission.PREVIEW_ACTION

SEGMENTS = [
    {'segment': 'opening', 'cue': 'open-cue', 'channel': 'track', 'reading_distance': 28,
     'entries': 5, 'requires_audio': True, 'min_nits': 1500, 'max_lag_ms': 250},
    {'segment': 'race', 'cue': 'race-cue', 'channel': 'track', 'reading_distance': 28,
     'entries': 5, 'requires_audio': True, 'min_nits': 1500, 'max_lag_ms': 250},
    {'segment': 'closing', 'cue': 'close-cue', 'channel': 'track', 'reading_distance': 28,
     'entries': 5, 'requires_audio': True, 'min_nits': 1500, 'max_lag_ms': 250},
    {'segment': 'awards', 'cue': 'awards-cue', 'channel': 'ceremony', 'reading_distance': 28,
     'entries': 5, 'requires_audio': True, 'min_nits': 1500, 'max_lag_ms': 250},
]
ALL_CUES = ['open-cue', 'race-cue', 'close-cue', 'awards-cue']

BOARD_A = {'key': 'board-a', 'label': 'A modern ceremony display',
           'channels': ['track', 'ceremony'], 'height': 90, 'caption_columns': 120,
           'audio': True, 'manual': False, 'static_brightness': 3000}
BOARD_B = {'key': 'board-b', 'label': 'B older legacy display',
           'channels': ['track', 'ceremony'], 'height': 70, 'caption_columns': 56,
           'audio': True, 'manual': True, 'static_brightness': 1700}

A_FRAME = {'scope': SCOPE, 'key': 'board-a', 'generation': 1, 'sequence': 1, 'at': 95,
           'schema': 2, 'payload': {'playable': True, 'measured_nits': 2600,
                                     'audio_sync_ms': 80, 'frame_age_ms': 120, 'cues': ALL_CUES}}
B_FRAME = {'scope': SCOPE, 'key': 'board-b', 'generation': 1, 'sequence': 1, 'at': 95,
           'schema': 1, 'payload': {'connected': True, 'nits': 1900}}


def roster(entries=None, ttl=1000, name='next-event-roster'):
    return {'name': name, 'baseline': 'board-b', 'ttl': ttl,
            'entries': [BOARD_A, BOARD_B, * (entries or [])]}


def core(doc):
    return {key: value for key, value in doc.items()
            if key not in ('reused', 'read_back', 'preview')}


class AdmissionWorld:
    """Builds the A/B feedback world inside a real Application/SQLite stack."""

    def __init__(self, testcase):
        self.testcase = testcase
        directory = TemporaryDirectory()
        testcase.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'admission.sqlite3'
        self.app = Application(self.path, configure, ACTIONS)

    def invoke(self, action, data):
        return self.app.dispatch(action, data)[0]

    def build(self):
        self.invoke('stage-scoreboard-program', roster())
        self.invoke('activate-scoreboard-program', {'edition': 1, 'epoch': 0, 'at': 80})
        self.invoke('bind-display-controller', {'scope': SCOPE, 'key': 'board-a',
                                                 'expected_generation': 0, 'at': 90})
        self.invoke('bind-display-controller', {'scope': SCOPE, 'key': 'board-b',
                                                 'expected_generation': 0, 'at': 90})
        self.invoke('ingest-scoreboard-frame', A_FRAME)
        self.invoke('ingest-scoreboard-frame', B_FRAME)
        # A is the verified winner in every segment; one awards report is late/delayed.
        a_reports = [
            ('opening', 'exp-a-opening', 'announcement_read', 100),
            ('race', 'exp-a-race', 'announcement_read', 105),
            ('closing', 'exp-a-closing', 'announcement_read', 110),
            ('awards', 'exp-a-awards', 'announcement_delayed', 115),
        ]
        for segment, receipt, label, at in a_reports:
            plan = next(item for item in SEGMENTS if item['segment'] == segment)
            decision = {'scope': SCOPE, 'at': at, 'receipt': receipt, 'discipline': segment,
                        'channel': plan['channel'], 'reading_distance': plan['reading_distance'],
                        'entries': plan['entries'], 'requires_audio': plan['requires_audio'],
                        'min_nits': plan['min_nits'], 'max_lag_ms': plan['max_lag_ms'],
                        'cue': plan['cue']}
            selected = self.invoke('choose-announcement-output', decision)
            self.testcase.assertEqual(selected['selected'], 'board-a')
            self.invoke('record-announcement-result',
                        {'receipt': receipt, 'event': f'ev-{receipt}', 'at': at + 2,
                         'received': at + 4, 'label': label})
        # B is never the live winner (legacy), so its clean exposures are
        # registered directly as receipts and then attributed through the
        # same feedback action the operator uses.
        with self.app.storage.connection() as db:
            for index, segment in enumerate(['opening', 'race', 'closing', 'awards']):
                receipt = f'exp-b-{segment}'
                at = 120 + index * 5
                db.execute('''INSERT INTO dispatch_receipt
                    (receipt,scope,segment,epoch,at,item,request_hash,result)
                    VALUES(?,?,?,?,?,?,?,?)''',
                           (receipt, SCOPE, segment, 1, at, 'board-b', 'request-hash',
                            json.dumps({'selected': 'board-b'})))
                self.invoke('record-announcement-result',
                            {'receipt': receipt, 'event': f'ev-b-{segment}', 'at': at + 2,
                             'received': at + 4, 'label': 'announcement_read'})
        return self

    def add_late_delay(self):
        """A second A delay in race whose feedback arrives after a 180 cutoff."""
        with self.app.storage.connection() as db:
            db.execute('''INSERT INTO dispatch_receipt
                (receipt,scope,segment,epoch,at,item,request_hash,result)
                VALUES(?,?,?,?,?,?,?,?)''',
                       ('exp-a-race-late', SCOPE, 'race', 1, 160, 'board-a', 'request-hash',
                        json.dumps({'selected': 'board-a'})))
        self.invoke('record-announcement-result',
                    {'receipt': 'exp-a-race-late', 'event': 'ev-late-race', 'at': 162,
                     'received': 220, 'label': 'announcement_delayed'})

    def request(self, admission_id='adm-next-1', deadline=180, segments=None):
        return {'admission_id': admission_id, 'scope': SCOPE, 'session': 'next-meet',
                'deadline': deadline, 'segments': segments if segments is not None else SEGMENTS}

    def issue(self, admission_id='adm-next-1', deadline=180, **overrides):
        return self.invoke(ISSUE, self.request(admission_id, deadline, **overrides))

    def ruling(self, doc, key):
        return next(row for row in doc['rulings'] if row['key'] == key)

    def segment(self, doc, name):
        return next(row for row in doc['segments'] if row['segment'] == name)


class AdmissionAdjudicationTests(unittest.TestCase):
    def setUp(self):
        self.world = AdmissionWorld(self).build()

    def test_a_is_segment_excluded_only_for_awards_and_b_stays_legacy_fallback(self):
        doc = self.world.issue()
        self.assertFalse(doc['reused'])
        self.assertEqual(doc['admission_id'], 'adm-next-1')
        self.assertEqual((doc['epoch'], doc['edition']), (1, 1))
        self.assertEqual(doc['summary']['segments'], 4)
        self.assertEqual(doc['summary']['segment_excluded_candidates'], 1)
        self.assertEqual(doc['summary']['whole_event_banned_candidates'], 0)

        for segment in ('opening', 'race', 'closing'):
            plan = self.world.segment(doc, segment)
            self.assertEqual(plan['playable_keys'][0], 'board-a')
            top = plan['playable'][0]
            self.assertEqual(top['tier'], 'verified')
            self.assertEqual(top['basis']['feedback']['segment_counts']['announcement_read'], 1)
            cue_gate = next(g for g in top['basis']['technical']['gates'] if g['gate'] == 'cue')
            self.assertTrue(cue_gate['passed'])
            self.assertEqual(cue_gate['detail']['required_cue'], plan['cue'])
            b_row = next(row for row in plan['playable'] if row['key'] == 'board-b')
            self.assertEqual(b_row['tier'], 'legacy_manual')
            self.assertEqual(b_row['decision'], 'manual_fallback')

        awards = self.world.segment(doc, 'awards')
        self.assertNotIn('board-a', awards['playable_keys'])
        self.assertEqual(awards['playable_keys'], ['board-b'])
        a_excluded = next(row for row in awards['excluded'] if row['key'] == 'board-a')
        self.assertEqual(a_excluded['stage'], 'feedback')
        self.assertEqual(a_excluded['reasons'], ['localized_segment_delay'])
        self.assertEqual(a_excluded['basis']['feedback']['segment_counts']
                         ['announcement_delayed'], 1)
        b_awards = awards['playable'][0]
        self.assertEqual(b_awards['key'], 'board-b')
        self.assertEqual(b_awards['basis']['feedback']['segment_counts']
                         ['announcement_read'], 1)

        a = self.world.ruling(doc, 'board-a')
        self.assertEqual(a['disposition'], 'segment_exclusion')
        self.assertEqual(a['ban_scope'], 'segment')
        self.assertEqual(a['excluded_segments'], ['awards'])
        self.assertEqual(a['admitted_segments'], ['opening', 'race', 'closing'])
        self.assertEqual(a['segment_rules']['awards'], 'localized_segment_delay')
        self.assertEqual(a['segment_rules']['race'], 'feedback_clean')

        b = self.world.ruling(doc, 'board-b')
        self.assertEqual(b['disposition'], 'admitted')
        self.assertIsNone(b['ban_scope'])
        self.assertEqual(b['admitted_segments'], ['opening', 'race', 'closing', 'awards'])

    def test_tradeoff_prices_the_whole_event_ban_alternative(self):
        doc = self.world.issue()
        a = self.world.ruling(doc, 'board-a')
        tradeoff = a['tradeoff']
        self.assertEqual([option['choice'] for option in tradeoff['options']],
                         ['segment_scoped_exclusion', 'whole_event_ban'])
        self.assertTrue(tradeoff['chosen']['selected'])
        self.assertFalse(tradeoff['alternative']['selected'])
        alternative = tradeoff['alternative']
        self.assertEqual(alternative['choice'], 'whole_event_ban')
        self.assertEqual(alternative['cost']['removed_segments'],
                         ['awards', 'closing', 'opening', 'race'])
        self.assertEqual(alternative['cost']['lost_playable_segments'], 4)
        # A's capacity is 120 // max(6, 28 // 4 = 7) = 17 per segment.
        self.assertEqual(alternative['cost']['lost_capacity_headroom'], 68)
        self.assertEqual(alternative['cost']['fallback_reliance_segments'],
                         ['awards', 'closing', 'opening', 'race'])
        self.assertEqual(alternative['cost']['uncovered_segments'], [])
        self.assertIn('全场停用', alternative['cost_summary'])
        self.assertIn('容量', alternative['cost_summary'])
        # The chosen segment-only path keeps A in three stable segments and
        # prices the awards replacement as legacy-manual-only.
        chosen = tradeoff['chosen']
        self.assertEqual(chosen['cost']['excluded_segments'], ['awards'])
        self.assertEqual(chosen['cost']['fallback_reliance_segments'], ['awards'])
        self.assertIn('仅退出 awards', chosen['cost_summary'])
        self.assertEqual(a['alternative_cost'], alternative['cost_summary'])
        self.assertEqual(a['alternative'], alternative)

    def test_retry_reuses_number_and_readback_returns_original_basis(self):
        request = self.world.request('adm-1', 180)
        first = self.world.invoke(ISSUE, request)
        self.assertFalse(first['reused'])

        # A late cross-segment delay arrives after the cutoff and after issue.
        self.world.add_late_delay()

        retry = self.world.invoke(ISSUE, request)
        self.assertTrue(retry['reused'])
        self.assertEqual(core(retry), core(first))
        self.assertEqual(self.world.ruling(retry, 'board-a')['disposition'], 'segment_exclusion')
        self.assertEqual(self.world.ruling(retry, 'board-a')['excluded_segments'], ['awards'])

        read_back = self.world.invoke(READ, {'admission_id': 'adm-1'})
        self.assertTrue(read_back['read_back'])
        self.assertEqual(core(read_back), core(first))
        self.assertEqual(self.world.ruling(read_back, 'board-a')['disposition'], 'segment_exclusion')

        with self.world.app.storage.connection() as db:
            stored = db.execute('SELECT result FROM next_admission WHERE admission_id=?',
                                ('adm-1',)).fetchone()['result']
        self.assertNotIn('ev-late-race', stored)
        self.assertIn('localized_segment_delay', stored)

    def test_same_number_different_input_is_a_conflict(self):
        self.world.issue('adm-1', 180)
        with self.assertRaises(ServiceError) as raised:
            self.world.invoke(ISSUE, self.world.request('adm-1', 181))
        self.assertEqual(raised.exception.status, 409)
        self.assertEqual(raised.exception.code, 'admission_collision')
        # The original document is still the only stored one.
        rows = self.world.invoke(HISTORY, {'scope': SCOPE})['admissions']
        self.assertEqual([row['admission_id'] for row in rows], ['adm-1'])

    def test_records_after_cutoff_are_excluded_and_take_effect_next_round(self):
        self.world.add_late_delay()  # received 220, cutoff 180

        first = self.world.issue('adm-cut', 180)
        a = self.world.ruling(first, 'board-a')
        self.assertEqual(a['disposition'], 'segment_exclusion')
        self.assertEqual(a['excluded_segments'], ['awards'])
        late = first['cutoff_evidence']['late_records_excluded']
        self.assertEqual([record['event'] for record in late], ['ev-late-race'])
        race_basis = a['basis']['race']['feedback']
        self.assertEqual(race_basis['segment_counts']['announcement_delayed'], 0)
        self.assertEqual(race_basis['segment_counts']['announcement_read'], 1)

        # A later deadline (next admission number) admits the late record and
        # the cross-segment pattern escalates A to a whole-event ban.
        second = self.world.issue('adm-next', 300)
        a2 = self.world.ruling(second, 'board-a')
        self.assertEqual(a2['disposition'], 'whole_event_ban')
        self.assertEqual(a2['ban_scope'], 'event')
        self.assertEqual(set(a2['banned_segments']), {'race', 'awards'})
        self.assertEqual(second['cutoff_evidence']['late_record_count'], 0)
        race_basis2 = a2['basis']['race']['feedback']
        self.assertEqual(race_basis2['segment_counts']['announcement_delayed'], 1)

        # The first issuance remains untouched by the later round.
        original = self.world.invoke(READ, {'admission_id': 'adm-cut'})
        self.assertEqual(self.world.ruling(original, 'board-a')['disposition'], 'segment_exclusion')

    def test_preview_computes_without_issuing_and_history_reads_back(self):
        preview = self.world.invoke(PREVIEW, self.world.request('adm-preview', 180))
        self.assertTrue(preview['preview'])
        self.assertEqual(self.world.invoke(HISTORY, {'scope': SCOPE})['admissions'], [])

        issued = self.world.issue('adm-1', 180)
        self.assertFalse(issued['reused'])
        history = self.world.invoke(HISTORY, {'scope': SCOPE})['admissions']
        self.assertEqual([row['admission_id'] for row in history], ['adm-1'])
        self.assertEqual(history[0]['deadline'], 180)

        read = self.world.invoke('read-admission', {'admission': 'adm-1'})
        self.assertEqual(core(read), core(issued))

        with self.assertRaises(ServiceError) as raised:
            self.world.invoke(READ, {'admission_id': 'missing-adm'})
        self.assertEqual(raised.exception.status, 404)
        self.assertEqual(raised.exception.code, 'unknown_admission')

    def test_action_aliases_all_reach_the_same_issuance(self):
        first = self.world.invoke('issue-next-session-admission',
                                  self.world.request('adm-alias', 180))
        self.assertFalse(first['reused'])
        retry = self.world.invoke('prepare-candidate-admission',
                                  self.world.request('adm-alias', 180))
        self.assertTrue(retry['reused'])
        read = self.world.invoke('read-next-admission', {'admission_id': 'adm-alias'})
        self.assertEqual(read['admission_id'], 'adm-alias')
        names = [row['admission_id'] for row in
                 self.world.invoke('list-admissions', {})['admissions']]
        self.assertIn('adm-alias', names)

    def test_cli_can_issue_and_read_admission(self):
        self.world.issue('adm-cli', 180)
        completed = subprocess.run(
            [sys.executable, '-m', 'service', '--db', str(self.world.path),
             READ, '--json', json.dumps({'admission_id': 'adm-cli'})],
            cwd=REPO_ROOT, check=False, capture_output=True, text=True,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        payload = json.loads(completed.stdout)
        self.assertFalse(payload['replayed'])
        self.assertEqual(payload['result']['admission_id'], 'adm-cli')
        self.assertEqual(self.world.ruling(payload['result'], 'board-a')['disposition'],
                         'segment_exclusion')


class AdmissionGateTests(unittest.TestCase):
    def setUp(self):
        self.world = AdmissionWorld(self)

    def stage_and_publish(self, entries, baseline, name, ttl=1000):
        self.world.invoke('stage-scoreboard-program',
                          {'name': name, 'baseline': baseline, 'ttl': ttl, 'entries': entries})
        self.world.invoke('activate-scoreboard-program', {'edition': 1, 'epoch': 0, 'at': 80})

    def bind_and_feed(self, key, payload, schema=2):
        self.world.invoke('bind-display-controller',
                          {'scope': SCOPE, 'key': key, 'expected_generation': 0, 'at': 90})
        self.world.invoke('ingest-scoreboard-frame',
                          {'scope': SCOPE, 'key': key, 'generation': 1, 'sequence': 1,
                           'at': 95, 'schema': schema, 'payload': payload})

    def test_missing_cue_audio_overtime_age_and_capacity_are_rejected(self):
        gate_boards = [
            {'key': 'cue-missing', 'label': 'cue-missing', 'channels': ['ceremony'], 'height': 90,
             'caption_columns': 120, 'audio': True, 'manual': False, 'static_brightness': 3000},
            {'key': 'lag-bad', 'label': 'lag-bad', 'channels': ['ceremony'], 'height': 90,
             'caption_columns': 120, 'audio': True, 'manual': False, 'static_brightness': 3000},
            {'key': 'age-bad', 'label': 'age-bad', 'channels': ['ceremony'], 'height': 90,
             'caption_columns': 120, 'audio': True, 'manual': False, 'static_brightness': 3000},
            {'key': 'capacity-short', 'label': 'capacity-short', 'channels': ['ceremony'],
             'height': 90, 'caption_columns': 20, 'audio': True, 'manual': False,
             'static_brightness': 3000},
            {'key': 'healthy-c', 'label': 'healthy-c', 'channels': ['ceremony'], 'height': 90,
             'caption_columns': 120, 'audio': True, 'manual': False, 'static_brightness': 3000},
            {'key': 'legacy-b', 'label': 'legacy-b', 'channels': ['ceremony'], 'height': 70,
             'caption_columns': 56, 'audio': True, 'manual': True, 'static_brightness': 1700},
        ]
        self.stage_and_publish(gate_boards, 'healthy-c', 'gate-roster')
        frames = {
            'cue-missing': (2, {'playable': True, 'measured_nits': 2600, 'audio_sync_ms': 80,
                                'frame_age_ms': 120, 'cues': ['other-cue']}),
            'lag-bad': (2, {'playable': True, 'measured_nits': 2600, 'audio_sync_ms': 9000,
                            'frame_age_ms': 120, 'cues': ALL_CUES}),
            'age-bad': (2, {'playable': True, 'measured_nits': 2600, 'audio_sync_ms': 80,
                            'frame_age_ms': 2000, 'cues': ALL_CUES}),
            'capacity-short': (2, {'playable': True, 'measured_nits': 2600, 'audio_sync_ms': 80,
                                   'frame_age_ms': 120, 'cues': ALL_CUES}),
            'healthy-c': (2, {'playable': True, 'measured_nits': 2600, 'audio_sync_ms': 80,
                              'frame_age_ms': 120, 'cues': ALL_CUES}),
            'legacy-b': (1, {'connected': True, 'nits': 1900}),
        }
        for key, (schema, payload) in frames.items():
            self.bind_and_feed(key, payload, schema=schema)

        awards_only = [next(plan for plan in SEGMENTS if plan['segment'] == 'awards')]
        doc = self.world.invoke(ISSUE, self.world.request('adm-gates', 180, segments=awards_only))
        awards = doc['segments'][0]
        self.assertEqual(awards['playable_keys'], ['healthy-c', 'legacy-b'])
        reasons = {row['key']: row['reasons'] for row in awards['excluded']}
        self.assertEqual(reasons['cue-missing'], ['cue'])
        self.assertEqual(reasons['lag-bad'], ['audio_sync'])
        self.assertEqual(reasons['age-bad'], ['frame_age'])
        self.assertEqual(reasons['capacity-short'], ['capacity'])
        # The legacy endpoint is still playable as the sanctioned manual fallback
        # even though its schema-1 frame cannot prove the awards cue.
        legacy = next(row for row in awards['playable'] if row['key'] == 'legacy-b')
        self.assertEqual(legacy['tier'], 'legacy_manual')

    def test_legacy_endpoint_without_manual_staffing_is_rejected(self):
        legacy_no_manual = {'key': 'legacy-no-manual', 'label': 'legacy-no-manual',
                            'channels': ['ceremony'], 'height': 90, 'caption_columns': 120,
                            'audio': True, 'manual': False, 'static_brightness': 3000}
        healthy = {'key': 'healthy-c', 'label': 'healthy-c', 'channels': ['ceremony'],
                   'height': 90, 'caption_columns': 120, 'audio': True, 'manual': False,
                   'static_brightness': 3000}
        self.stage_and_publish([legacy_no_manual, healthy], 'healthy-c', 'legacy-roster')
        self.bind_and_feed('legacy-no-manual',
                           {'connected': True, 'nits': 2000}, schema=1)
        self.bind_and_feed('healthy-c',
                           {'playable': True, 'measured_nits': 2600, 'audio_sync_ms': 80,
                            'frame_age_ms': 120, 'cues': ALL_CUES})
        awards_only = [next(plan for plan in SEGMENTS if plan['segment'] == 'awards')]
        doc = self.world.invoke(ISSUE, self.world.request('adm-legacy', 180, segments=awards_only))
        awards = doc['segments'][0]
        self.assertEqual(awards['playable_keys'], ['healthy-c'])
        excluded = next(row for row in awards['excluded'] if row['key'] == 'legacy-no-manual')
        self.assertEqual(excluded['reasons'], ['legacy_without_manual'])


class AdmissionRequestParsingTests(unittest.TestCase):
    def test_deadline_aliases_and_shorthand_segments(self):
        req = admission.parse_request({
            'admission': 'adm-x', 'scope': 'river-track', 'cutoff': 120,
            'context': {'channel': 'lap', 'reading_distance': 20, 'entries': 3,
                        'min_nits': 1000, 'max_lag_ms': 200},
            'segments': ['awards']})
        self.assertEqual(req['admission_id'], 'adm-x')
        self.assertEqual(req['deadline'], 120)
        self.assertEqual(req['segments'][0]['segment'], 'awards')
        self.assertEqual(req['segments'][0]['cue'], 'awards')
        self.assertEqual(req['segments'][0]['channel'], 'lap')
        self.assertEqual(req['segments'][0]['max_lag'], 200)

    def test_invalid_requests_raise_value_error(self):
        with self.assertRaises(ValueError):
            admission.parse_request({'scope': 's', 'deadline': 1, 'segments': []})
        with self.assertRaises(ValueError):
            admission.parse_request({'admission_id': 'BAD ID', 'scope': 's',
                                    'deadline': 1, 'segments': SEGMENTS})
        with self.assertRaises(ValueError):
            admission.parse_request({'admission_id': 'a', 'scope': 's', 'deadline': -1,
                                    'segments': SEGMENTS})


class AdmissionFixtureScenarioTests(unittest.TestCase):
    def test_action_only_fixture_plays_and_rules_on_a_b_story(self):
        from service.scenario import load_steps, play
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / 'fixture.sqlite3'
        app = Application(path, configure, ACTIONS)
        steps = load_steps(FIXTURE_DIRECTORY / 'admission-demo.json')
        result = play(app, steps)
        self.assertEqual(result['passed'], len(steps))
        issue_entry = next(entry for entry in result['steps']
                           if entry['action'] == ISSUE and entry['result'].get('reused') is False)
        doc = issue_entry['result']
        a = next(r for r in doc['rulings'] if r['key'] == 'board-a')
        self.assertEqual(a['disposition'], 'segment_exclusion')
        self.assertEqual(a['excluded_segments'], ['awards'])
        b = next(r for r in doc['rulings'] if r['key'] == 'board-b')
        self.assertEqual(b['disposition'], 'admitted')

    def test_fixture_runs_through_cli_demo(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / 'cli-fixture.sqlite3'
        completed = subprocess.run(
            [sys.executable, '-m', 'service', '--db', str(path), 'demo',
             '--scenario', str(FIXTURE_DIRECTORY / 'admission-demo.json')],
            cwd=REPO_ROOT, check=False, capture_output=True, text=True, timeout=120,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        payload = json.loads(completed.stdout)
        self.assertGreaterEqual(payload['passed'], 20)


if __name__ == '__main__':
    unittest.main()
