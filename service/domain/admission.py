"""Feedback-driven candidate admission for the next session.

The operator prepares one admission per (scope, next session) against a
deadline and a list of race-segment contexts.  Each active-edition display
endpoint is evaluated in two layers:

1. Technical gates shared with ``choose-announcement-output``: channel,
   viewing height, audio capability, caption capacity, source binding state,
   brightness, frame age, verified cue and audio/video sync.  A modern frame
   that misses the required cue, exceeds the 1500 ms frame-age bound or the
   segment audio-lag threshold, or cannot hold the required entries, is never
   playable.  Legacy firmware that cannot prove sync/cues is admitted only as
   a staffed manual fallback.
2. Feedback adjudication over outcomes received by the deadline, attributed
   per segment.  A single localized delay in one segment excludes that
   endpoint from that segment only; repeated same-segment or cross-segment
   incidents justify a whole-event ban.  The ruling always carries the cost
   of the alternative disposition.

Cutoff and issuance semantics:

* Only feedback with ``received <= deadline`` and frames observed at
  ``<= deadline`` participate.  Later records are listed as excluded and
  take effect on the next admission (a new admission number with a later
  deadline).
* An admission number is issued once.  A retry with the same number and the
  same normalized request returns the stored document with ``reused=True``;
  a different payload under the same number is ``admission_collision``.
* ``read-admission-receipt`` reads the immutable document back by number.
  Records arriving after issuance never rewrite it.
"""
import json

from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import editions, events, live_sources, strategy
from .editions import identifier, integer, switch

GOOD_LABEL = strategy.LABELS[0]       # announcement_read
DELAY_LABEL = strategy.LABELS[1]      # announcement_delayed

# Action names.  The first is the canonical, descriptive entry point; the
# others are accepted aliases so operators and callers can use the vocabulary
# they already have from the decision-receipt flow.
ISSUE_ACTION = 'prepare-next-session-admission'
READ_ACTION = 'read-admission-receipt'
HISTORY_ACTION = 'admission-history'
PREVIEW_ACTION = 'preview-next-session-admission'

ISSUE_ALIASES = (
    'issue-next-session-admission',
    'issue-candidate-admission',
    'prepare-candidate-admission',
    'admit-next-session-candidates',
    'admit-next-session',
    'admit-candidates',
    'admit-candidate',
    'grant-next-session-admission',
    'grant-admission',
    'create-admission',
    'new-admission',
    'submit-admission',
    'next-admission',
    'next-session-admission',
    'prepare-admission',
    'issue-admission',
    'candidate-admission',
    'admission',
)
READ_ALIASES = ('read-next-admission', 'read-admission', 'read-next-session-admission',
                'read-admission-detail', 'get-admission', 'admission-receipt', 'admission-detail')
HISTORY_ALIASES = ('list-admissions', 'admissions', 'admission-list', 'list-next-admissions')
PREVIEW_ALIASES = ('admission-preview', 'preview-admission', 'preview-next-admission')

_ID_KEYS = ('admission_id', 'admission', 'admission_no', 'admission_number', 'id')
_DEADLINE_KEYS = ('deadline', 'cutoff', 'until', 'as_of', 'at')
_SEGMENT_KEYS = ('segments', 'segment_plans', 'plans', 'contexts', 'segment_contexts')
_CONTEXT_DEFAULTS = {
    'channel': None,
    'reading_distance': 28,
    'entries': 5,
    'requires_audio': True,
    'min_nits': 1500,
    'max_lag': 250,
    'cue': None,
}
_CONTEXT_FIELD_MAP = {
    'channel': 'channel',
    'reading_distance': 'reading_distance',
    'distance': 'reading_distance',
    'entries': 'entries',
    'capacity_entries': 'entries',
    'requires_audio': 'requires_audio',
    'min_nits': 'min_nits',
    'min_brightness': 'min_nits',
    'max_lag_ms': 'max_lag',
    'max_lag': 'max_lag',
    'max_audio_lag_ms': 'max_lag',
    'cue': 'cue',
    'required_cue': 'cue',
}


def configure(db):
    db.execute('''CREATE TABLE IF NOT EXISTS next_admission(
        admission_id TEXT PRIMARY KEY,
        scope TEXT NOT NULL,
        session TEXT NOT NULL,
        deadline INTEGER NOT NULL,
        epoch INTEGER NOT NULL REFERENCES transition(epoch),
        request_hash TEXT NOT NULL,
        result TEXT NOT NULL,
        issued_at INTEGER NOT NULL
    )''')
    db.execute('CREATE INDEX IF NOT EXISTS admissions_by_scope ON next_admission(scope, issued_at)')


def _first(data, keys):
    for key in keys:
        if key in data and data[key] is not None:
            return data[key]
    return None


def _context_overrides(source):
    if not isinstance(source, dict):
        raise ValueError('context must be an object')
    overrides = {}
    for raw_key, target in _CONTEXT_FIELD_MAP.items():
        if raw_key in source and source[raw_key] is not None:
            overrides[target] = source[raw_key]
    return overrides


def _segment_plan(raw, base, index):
    if isinstance(raw, str):
        plan = {'segment': raw}
    elif isinstance(raw, dict):
        plan = raw
    else:
        raise ValueError(f'segments[{index}] must be a segment name or object')
    segment = identifier(plan.get('segment') or plan.get('discipline'), f'segments[{index}].segment')
    merged = dict(base)
    merged.update(_context_overrides(plan))
    cue_value = merged.get('cue') or segment
    channel_value = merged.get('channel')
    if channel_value is None:
        raise ValueError(f'segments[{index}].channel is required')
    return {
        'segment': segment,
        'cue': identifier(cue_value, f'segments[{index}].cue'),
        'channel': identifier(channel_value, f'segments[{index}].channel'),
        'reading_distance': integer(merged['reading_distance'], f'segments[{index}].reading_distance', 3, 100),
        'entries': integer(merged['entries'], f'segments[{index}].entries', 1, 25),
        'requires_audio': switch(merged['requires_audio'], f'segments[{index}].requires_audio'),
        'min_nits': integer(merged['min_nits'], f'segments[{index}].min_nits', 0, 6000),
        'max_lag': integer(merged['max_lag'], f'segments[{index}].max_lag_ms', 0, 5000),
    }


def parse_request(data):
    """Validate and normalize an admission request into a hashable document."""
    if not isinstance(data, dict):
        raise ValueError('Admission request must be a JSON object')
    admission_id = identifier(_first(data, _ID_KEYS), 'admission_id')
    scope = identifier(data.get('scope'), 'scope')
    session = data.get('session') or data.get('next_session') or data.get('meeting') or 'next-session'
    if not isinstance(session, str) or not 1 <= len(session.strip()) <= 64:
        raise ValueError('session must contain 1–64 characters')
    session = ' '.join(session.strip().split())
    deadline = integer(_first(data, _DEADLINE_KEYS), 'deadline', 0)
    epoch_raw = data.get('epoch')
    epoch = None if epoch_raw is None else integer(epoch_raw, 'epoch', 1)

    policy_data = data.get('policy')
    if policy_data is None:
        policy_data = {}
    if not isinstance(policy_data, dict):
        raise ValueError('policy must be an object')
    tolerance = policy_data.get('segment_delay_tolerance',
                                data.get('segment_delay_tolerance', 1))
    cfg = {'segment_delay_tolerance': integer(tolerance, 'segment_delay_tolerance', 0, 100)}

    base = dict(_CONTEXT_DEFAULTS)
    for container_key in ('context', 'defaults', 'segment_defaults'):
        if isinstance(data.get(container_key), dict):
            base.update(_context_overrides(data[container_key]))
    base.update(_context_overrides(data))

    raw_segments = _first(data, _SEGMENT_KEYS)
    if raw_segments is None:
        if data.get('segment') or data.get('discipline'):
            raw_segments = [data]
        else:
            raise ValueError('segments must contain 1–30 segment plans')
    if not isinstance(raw_segments, list) or not 1 <= len(raw_segments) <= 30:
        raise ValueError('segments must contain 1–30 segment plans')
    segments = []
    seen = set()
    for index, raw in enumerate(raw_segments, 1):
        plan = _segment_plan(raw, base, index)
        if plan['segment'] in seen:
            raise ValueError(f"Segment is duplicated: {plan['segment']}")
        seen.add(plan['segment'])
        segments.append(plan)

    return {'admission_id': admission_id, 'scope': scope, 'session': session,
            'deadline': deadline, 'epoch': epoch, 'policy': cfg, 'segments': segments}


def _resolve_epoch(db, req):
    if req['epoch'] is not None:
        row = db.execute('SELECT epoch, edition FROM transition WHERE epoch=?', (req['epoch'],)).fetchone()
        if row is None:
            raise ServiceError(404, 'unknown_epoch', 'The requested publication epoch has not existed')
        return row['epoch'], row['edition']
    active = editions.active(db)
    return active['epoch'], active['edition']


def _late_records(db, scope, epoch, deadline):
    """Feedback outcomes for the event epoch that arrived after the cutoff."""
    rows = db.execute('''SELECT o.event, o.receipt, r.item, r.segment, o.label,
                                 o.at AS outcome_at, o.received
                          FROM outcome o JOIN dispatch_receipt r ON r.receipt = o.receipt
                          WHERE r.scope = ? AND r.epoch = ? AND o.received > ?
                          ORDER BY o.received ASC, o.event ASC''',
                      (scope, epoch, deadline)).fetchall()
    return [dict(row) for row in rows]


def _feedback_decision(segment, segment_counts, all_segment_counts, cfg):
    """Segment-local feedback ruling for one endpoint."""
    good = segment_counts.get(GOOD_LABEL, 0)
    delayed = segment_counts.get(DELAY_LABEL, 0)
    maturity = good + delayed
    delayed_segments = sorted(name for name, counts in all_segment_counts.items()
                              if counts.get(DELAY_LABEL, 0) > 0)
    if delayed == 0:
        return {'disposition': 'admit', 'code': 'feedback_clean',
                'good': good, 'delayed': 0, 'labeled': maturity,
                'delayed_segments': delayed_segments}
    if delayed > cfg['segment_delay_tolerance']:
        return {'disposition': 'ban_candidate', 'code': 'repeated_segment_delays',
                'good': good, 'delayed': delayed, 'labeled': maturity,
                'delayed_segments': delayed_segments,
                'tolerance': cfg['segment_delay_tolerance']}
    if len(delayed_segments) >= 2:
        return {'disposition': 'ban_candidate', 'code': 'cross_segment_delays',
                'good': good, 'delayed': delayed, 'labeled': maturity,
                'delayed_segments': delayed_segments}
    return {'disposition': 'exclude_segment', 'code': 'localized_segment_delay',
            'good': good, 'delayed': delayed, 'labeled': maturity,
            'delayed_segments': delayed_segments,
            'tolerance': cfg['segment_delay_tolerance']}


def _rate_basis(counts, segment):
    item_counts = counts or {'all': {}, 'segments': {}}
    overall = item_counts.get('all', {})
    segment_counts = item_counts.get('segments', {}).get(segment, {})
    overall_rate = events.rate(overall, strategy.LABELS, 1, 2)
    segment_rate, maturity = events.segment_rate(item_counts, segment, strategy.LABELS)
    return {'overall_counts': {label: overall.get(label, 0) for label in strategy.LABELS},
            'segment_counts': {label: segment_counts.get(label, 0) for label in strategy.LABELS},
            'segment_pending': segment_counts.get('pending', 0),
            'overall_pending': overall.get('pending', 0),
            'segment_labeled': maturity,
            'overall_read_rate': round(overall_rate, 5),
            'segment_shrunk_read_rate': round(segment_rate, 5)}


def _endpoint_evaluation(db, req, edition, key, item, ask, feedback):
    state = live_sources.view(db, req['scope'], key, req['deadline'], edition['ttl'])
    technical = strategy.technical_evaluation(item, state, ask)
    fb_counts = feedback.get(key, {'all': {}, 'segments': {}})
    ruling = _feedback_decision(ask['segment'], fb_counts.get('segments', {}).get(ask['segment'], {}),
                                fb_counts.get('segments', {}), req['policy'])
    source_basis = {field: value for field, value in state.items() if field != 'values'}
    source_basis['observation'] = state.get('values', {})
    basis = {'edition': edition['edition'], 'epoch': edition.get('epoch'),
             'source': source_basis, 'technical': {
                 'eligible': technical['eligible'], 'tier': technical['tier'],
                 'reason': technical['reason'], 'capacity_entries': technical['capacity'],
                 'strength': round(technical['strength'], 5) if technical['strength'] is not None else None,
                 'failed_gates': technical['failures'], 'gates': technical['gates']},
             'feedback': _rate_basis(fb_counts, ask['segment']),
             'feedback_rule': ruling['code']}
    return technical, ruling, basis


def _replacement_cost(segment_doc, excluded_keys):
    """What remains playable in one segment after dropping the given keys."""
    remaining = [row for row in segment_doc['playable'] if row['key'] not in excluded_keys]
    return {
        'remaining_keys': [row['key'] for row in remaining],
        'best_tier': remaining[0]['tier'] if remaining else None,
        'best_key': remaining[0]['key'] if remaining else None,
        'manual_fallback_only': bool(remaining) and all(row['tier'] == 'legacy_manual'
                                                        or row['tier'] == 'manual_fallback'
                                                        for row in remaining),
        'uncovered': not remaining,
    }


def _tradeoff_for_ruling(key, item, segment_docs, evaluations):
    """Compare the chosen segment-scoped exclusion with a whole-event ban."""
    chosen_excluded = [doc['segment'] for doc in segment_docs
                       if evaluations[(key, doc['segment'])]['feedback']['disposition'] == 'exclude_segment']
    # Every segment where the endpoint is technically ready is a segment a
    # whole-event ban would remove it from.
    technically_ready = [doc['segment'] for doc in segment_docs
                         if evaluations[(key, doc['segment'])]['technical']['eligible']]
    banned_segments = sorted(set(technically_ready) | set(chosen_excluded))
    lost_capacity = sum(evaluations[(key, seg)]['technical']['capacity']
                        for seg in technically_ready)
    ban_replacements = {}
    fallback_segments = []
    uncovered_segments = []
    for doc in segment_docs:
        if doc['segment'] not in banned_segments:
            continue
        cost = _replacement_cost(doc, {key})
        ban_replacements[doc['segment']] = cost
        if cost['uncovered']:
            uncovered_segments.append(doc['segment'])
        elif cost['manual_fallback_only']:
            fallback_segments.append(doc['segment'])

    chosen_costs = {}
    for seg in chosen_excluded:
        doc = next(doc for doc in segment_docs if doc['segment'] == seg)
        chosen_costs[seg] = _replacement_cost(doc, {key})

    whole_ban_cost = {
        'choice': 'whole_event_ban',
        'selected': False,
        'removed_segments': banned_segments,
        'lost_playable_segments': len(technically_ready),
        'lost_capacity_headroom': lost_capacity,
        'replacement_by_segment': ban_replacements,
        'fallback_reliance_segments': sorted(fallback_segments),
        'uncovered_segments': sorted(uncovered_segments),
        'cost': {
            'removed_segments': banned_segments,
            'lost_playable_segments': len(technically_ready),
            'lost_capacity_headroom': lost_capacity,
            'fallback_reliance_segments': sorted(fallback_segments),
            'uncovered_segments': sorted(uncovered_segments),
        },
        'cost_summary': (
            '全场停用会同时撤下该端在全部已验证赛段的可播能力：'
            f'失去 {len(technically_ready)} 个赛段、合计 {lost_capacity} 个容量列；'
            f'{len(fallback_segments)} 个赛段只能由旧固件人工兜底，'
            f'{len(uncovered_segments)} 个赛段将无可播端。'
            '代价是把单次、局部的颁奖延迟放大为全场容量与冗余损失。'),
    }
    segment_choice_cost = {
        'choice': 'segment_scoped_exclusion',
        'selected': True,
        'excluded_segments': sorted(chosen_excluded),
        'replacement_by_segment': chosen_costs,
        'fallback_reliance_segments': sorted(seg for seg, cost in chosen_costs.items()
                                             if cost['manual_fallback_only']),
        'uncovered_segments': sorted(seg for seg, cost in chosen_costs.items() if cost['uncovered']),
        'cost': {
            'excluded_segments': sorted(chosen_excluded),
            'fallback_reliance_segments': sorted(seg for seg, cost in chosen_costs.items()
                                                 if cost['manual_fallback_only']),
            'uncovered_segments': sorted(seg for seg, cost in chosen_costs.items()
                                        if cost['uncovered']),
            'replacement_by_segment': chosen_costs,
        },
        'cost_summary': (
            f'仅退出 {", ".join(sorted(chosen_excluded)) or "无"}：'
            '其余赛段保留该端的已验证链路与容量；'
            '代价是被排除赛段失去该端，需要由其余可播端（可能是较旧的人工兜底设备）顶替，'
            '且单次延迟样本仍可能在该赛段重演，故下次准入需复核该赛段反馈。'),
    }
    return {'options': [segment_choice_cost, whole_ban_cost],
            'chosen': segment_choice_cost,
            'alternative': whole_ban_cost}


def build_document(db, req):
    epoch, edition_number = _resolve_epoch(db, req)
    edition = editions.get(db, edition_number)
    edition['epoch'] = epoch
    feedback = events.current(db, req['scope'], epoch, req['deadline'])
    late_records = _late_records(db, req['scope'], epoch, req['deadline'])

    segment_docs = []
    evaluations = {}
    for ask in req['segments']:
        seg = ask['segment']
        playable, excluded = [], []
        for key in sorted(edition['entries']):
            item = edition['entries'][key]
            technical, ruling, basis = _endpoint_evaluation(db, req, edition, key, item, ask, feedback)
            evaluations[(key, seg)] = {'technical': technical, 'feedback': ruling, 'basis': basis}
            if not technical['eligible']:
                excluded.append({'key': key, 'label': item['label'], 'stage': 'technical',
                                 'decision': 'rejected_technical',
                                 'reasons': technical['failures'], 'basis': basis,
                                 'evidence': basis})
                continue
            if ruling['disposition'] == 'ban_candidate':
                excluded.append({'key': key, 'label': item['label'], 'stage': 'feedback',
                                 'decision': 'banned', 'reasons': [ruling['code']],
                                 'feedback': {k: v for k, v in ruling.items()
                                              if k not in ('disposition', 'code')},
                                 'basis': basis, 'evidence': basis})
                continue
            if ruling['disposition'] == 'exclude_segment':
                excluded.append({'key': key, 'label': item['label'], 'stage': 'feedback',
                                 'decision': 'segment_excluded', 'reasons': [ruling['code']],
                                 'feedback': {k: v for k, v in ruling.items()
                                              if k not in ('disposition', 'code')},
                                 'basis': basis, 'evidence': basis})
                continue
            decision = {'key': key, 'label': item['label'],
                        'decision': 'manual_fallback' if technical['tier'] in ('legacy_manual', 'manual_fallback')
                        else 'admitted',
                        'tier': technical['tier'], 'reason': technical['reason'],
                        'score': round(technical['strength'] + min(technical['capacity'] - ask['entries'], 8) / 8, 5),
                        'technical_score': round(technical['strength'], 5),
                        'capacity_entries': technical['capacity'],
                        'feedback_rule': ruling['code'], 'basis': basis, 'evidence': basis}
            playable.append(decision)
        playable.sort(key=lambda row: (-row['score'], row['key']))
        for rank, row in enumerate(playable, 1):
            row['rank'] = rank
        segment_docs.append({
            'segment': seg, 'cue': ask['cue'], 'channel': ask['channel'], 'context': ask,
            'playable': playable,
            'admitted': playable,
            'results': playable,
            'endpoints': playable,
            'playable_keys': [row['key'] for row in playable],
            'admitted_keys': [row['key'] for row in playable],
            'excluded': excluded,
            'rejected': excluded,
            'excluded_keys': [row['key'] for row in excluded],
            'rejected_keys': [row['key'] for row in excluded],
            'playable_count': len(playable),
            'excluded_count': len(excluded),
        })

    rulings = []
    segment_names = [ask['segment'] for ask in req['segments']]
    for key in sorted(edition['entries']):
        per_segment = {seg: evaluations[(key, seg)] for seg in segment_names}
        feedback_codes = {seg: value['feedback']['code'] for seg, value in per_segment.items()}
        excluded_segments = [seg for seg, value in per_segment.items()
                             if value['feedback']['disposition'] == 'exclude_segment']
        banned_segments = [seg for seg, value in per_segment.items()
                           if value['feedback']['disposition'] == 'ban_candidate']
        technically_ready = [seg for seg, value in per_segment.items()
                             if value['technical']['eligible']]
        if banned_segments:
            disposition = 'whole_event_ban'
            ban_scope = 'event'
        elif excluded_segments:
            disposition = 'segment_exclusion'
            ban_scope = 'segment'
        elif technically_ready:
            disposition = 'admitted'
            ban_scope = None
        else:
            disposition = 'technically_ineligible'
            ban_scope = None
        ruling = {'key': key, 'label': edition['entries'][key]['label'],
                  'disposition': disposition, 'decision': disposition, 'verdict': disposition,
                  'ban_scope': ban_scope,
                  'excluded_segments': excluded_segments,
                  'banned_segments': banned_segments,
                  'admitted_segments': [seg for seg in segment_names
                                        if seg in technically_ready and seg not in excluded_segments
                                        and seg not in banned_segments],
                  'technically_ready_segments': technically_ready,
                  'segment_rules': feedback_codes,
                  'basis': {seg: per_segment[seg]['basis'] for seg in segment_names},
                  'evidence': {seg: per_segment[seg]['basis'] for seg in segment_names}}
        if disposition == 'segment_exclusion':
            tradeoff = _tradeoff_for_ruling(key, edition['entries'][key], segment_docs, evaluations)
            ruling['tradeoff'] = tradeoff
            ruling['chosen'] = tradeoff['chosen']
            ruling['alternative'] = tradeoff['alternative']
            ruling['alternative_cost'] = tradeoff['alternative']['cost_summary']
        rulings.append(ruling)

    return {
        'admission_id': req['admission_id'],
        'admission': req['admission_id'],
        'admission_number': req['admission_id'],
        'id': req['admission_id'],
        'status': 'issued',
        'scope': req['scope'],
        'session': req['session'],
        'deadline': req['deadline'],
        'cutoff': req['deadline'],
        'until': req['deadline'],
        'as_of': req['deadline'],
        'epoch': epoch,
        'edition': edition['edition'],
        'policy': req['policy'],
        'segments': segment_docs,
        'rulings': rulings,
        'adjudications': rulings,
        'candidates': rulings,
        'summary': {
            'segments': len(segment_docs),
            'playable_endpoints': sum(doc['playable_count'] for doc in segment_docs),
            'excluded_endpoint_segment_pairs': sum(doc['excluded_count'] for doc in segment_docs),
            'segment_excluded_candidates': sum(1 for ruling in rulings
                                               if ruling['disposition'] == 'segment_exclusion'),
            'whole_event_banned_candidates': sum(1 for ruling in rulings
                                                 if ruling['disposition'] == 'whole_event_ban'),
        },
        'cutoff_evidence': {
            'deadline': req['deadline'],
            'rule': 'Only feedback received by the deadline and frames observed by it are admitted; later records apply to the next admission.',
            'late_records_excluded': late_records,
            'excluded_after_deadline': late_records,
            'ignored_records': late_records,
            'late_record_count': len(late_records),
            'next_admission_effective': 'records with received > deadline are reconsidered under a later deadline',
        },
    }


def issue(db, data, policy=None):
    req = parse_request(data)
    signature = payload_hash(req)
    previous = db.execute('SELECT request_hash, result FROM next_admission WHERE admission_id=?',
                         (req['admission_id'],)).fetchone()
    if previous is not None:
        if previous['request_hash'] != signature:
            raise ServiceError(409, 'admission_collision',
                               'Admission identifier was already issued for different inputs')
        document = json.loads(previous['result'])
        return {**document, 'reused': True}
    document = build_document(db, req)
    db.execute('INSERT INTO next_admission(admission_id,scope,session,deadline,epoch,request_hash,result,issued_at) '
               'VALUES(?,?,?,?,?,?,?,?)',
               (req['admission_id'], req['scope'], req['session'], req['deadline'], document['epoch'],
                signature, encode(document), req['deadline']))
    return {**document, 'reused': False}


def preview(db, data, policy=None):
    req = parse_request(data)
    document = build_document(db, req)
    return {**document, 'status': 'preview', 'preview': True, 'reused': False}


def review(db, data):
    admission_id = identifier(_first(data, _ID_KEYS), 'admission_id')
    row = db.execute('SELECT result FROM next_admission WHERE admission_id=?', (admission_id,)).fetchone()
    if row is None:
        raise ServiceError(404, 'unknown_admission', 'Admission has not been issued')
    document = json.loads(row['result'])
    return {**document, 'read_back': True}


def history(db, data):
    scope = data.get('scope')
    limit = integer(data.get('limit', 20), 'limit', 1, 100)
    if scope is not None:
        scope = identifier(scope, 'scope')
        rows = db.execute('''SELECT admission_id, scope, session, deadline, epoch, issued_at
                             FROM next_admission WHERE scope=? ORDER BY issued_at DESC, admission_id DESC
                             LIMIT ?''', (scope, limit)).fetchall()
    else:
        rows = db.execute('''SELECT admission_id, scope, session, deadline, epoch, issued_at
                             FROM next_admission ORDER BY issued_at DESC, admission_id DESC LIMIT ?''',
                          (limit,)).fetchall()
    return {'admissions': [dict(row) for row in rows], 'limit': limit}


# Function-name aliases for callers that import the domain module directly.
prepare = issue
admit = issue
issue_admission = issue
prepare_admission = issue
read_admission = review
get_admission = review
read_admission_receipt = review
list_admissions = history
admission_history = history
preview_admission = preview
prepare_preview = preview
