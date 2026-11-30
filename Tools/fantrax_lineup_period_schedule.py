"""Read-only Fantrax roster/scoring period calendar inspection.

Fantrax documents getLeagueInfo.rosterPeriods and scoringPeriods as separate
calendars. A period schedule maps calendar dates to period numbers; it does
NOT certify historical roster locks, transaction timing, or player credit.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import re


def _date(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = date.fromisoformat(value)
        return parsed if parsed.isoformat() == value else None
    except ValueError:
        return None


def _boundary(value):
    """Return (instant, kind) without discarding offsets or times.

    Supports observed Fantrax ISO timestamps (`.0-0400`) and legacy date-only
    rows. Naive datetimes are rejected; they cannot establish an instant.
    """
    if not isinstance(value, str):
        return None
    if _date(value) is not None:
        return (_date(value), 'date')
    if not re.fullmatch(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:[+-]\d{2}:?\d{2}|Z)', value):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if parsed.utcoffset() is None:
            return None
        return (parsed, 'timestamp')
    except ValueError:
        return None


def _schedule(raw, start, end, name):
    """Map exact source boundaries; never assign split local dates one period."""
    invalid = lambda reason: {'status':'schedule_missing_or_invalid', 'reason':name + '_' + reason, 'date_periods':[]}
    if not isinstance(raw, list) or not raw:
        return invalid('missing')
    parsed, numbers, kind = [], set(), None
    for item in raw:
        if not isinstance(item, dict):
            return invalid('malformed_row')
        number = item.get('number')
        begin, finish = _boundary(item.get('startDate')), _boundary(item.get('endDate'))
        if type(number) is not int or number < 1 or begin is None or finish is None or number in numbers:
            return invalid('invalid_boundary_or_number')
        if begin[1] != finish[1] or (kind is not None and begin[1] != kind):
            return invalid('mixed_boundary_types')
        kind = begin[1]
        a, b = begin[0], finish[0]
        if kind == 'timestamp':
            if a.astimezone(timezone.utc) > b.astimezone(timezone.utc):
                return invalid('invalid_boundary_or_number')
        elif a > b:
            return invalid('invalid_boundary_or_number')
        numbers.add(number)
        parsed.append((a,b,number,item['startDate'],item['endDate']))
    parsed.sort(key=lambda row: row[0].astimezone(timezone.utc) if kind == 'timestamp' else row[0])
    for previous, current in zip(parsed, parsed[1:]):
        previous_end, current_start = previous[1], current[0]
        if kind == 'timestamp':
            delta = (current_start.astimezone(timezone.utc)-previous_end.astimezone(timezone.utc)).total_seconds()
            if delta <= 0:
                return invalid('timestamp_overlap')
            # Fantrax uses inclusive 18:59:59.0 then next 19:00:00.0.
            # Larger discontinuities are real missing time, not day boundaries.
            if delta > 1:
                return invalid('timestamp_gap')
        else:
            delta = (current_start-previous_end).days
            if delta <= 0:
                return invalid('date_overlap')
            if delta != 1:
                return invalid('date_gap')
    days, touching = [], []
    for offset in range((end-start).days+1):
        day = start + timedelta(days=offset)
        if kind == 'timestamp':
            matches = [row for row in parsed if row[0].date() <= day <= row[1].date()]
        else:
            matches = [row for row in parsed if row[0] <= day <= row[1]]
        if not matches:
            return invalid('date_gap')
        if kind == 'date' and len(matches) != 1:
            return invalid('date_overlap')
        numbers_on_day = [row[2] for row in matches]
        days.append({'date':day.isoformat(), 'period':numbers_on_day[0] if len(numbers_on_day)==1 else None,
                     **({'periods':numbers_on_day, 'split_boundary_day':True} if len(numbers_on_day)>1 else {})})
        for row in matches:
            if row[2] not in [seen[2] for seen in touching]:
                touching.append(row)
    # When a timestamp boundary changes during a requested day, report both
    # periods and preserve the source instants. A daily lineup cannot be
    # certified by selecting either one based solely on the calendar date.
    return {'status':'mapped', 'boundary_kind':kind, 'date_periods':days,
            'distinct_periods':len({row[2] for row in touching}),
            'split_boundary_days':sum(bool(row.get('split_boundary_day')) for row in days),
            'intersecting_periods':[{'number':row[2], 'startDate':row[3], 'endDate':row[4]} for row in touching]}


def _source_value(value):
    """Bounded observation of documented period scalars, never arbitrary payloads."""
    kind = type(value).__name__
    if value is None or type(value) in (str, int, float, bool):
        rendered = str(value) if value is not None else None
        return {'type':kind, 'value':rendered[:64] if rendered is not None else None,
                'truncated':bool(rendered and len(rendered)>64)}
    return {'type':kind, 'value':None, 'non_scalar':True}


def _record_trace(raw, schedule_name):
    """Whitelisted period-boundary source inspection (not player metadata)."""
    present = raw is not None
    result = {'field':schedule_name, 'present':present, 'container_type':type(raw).__name__,
              'record_count':len(raw) if type(raw) is list else None, 'sample_limit':3, 'records':[]}
    if type(raw) is not list:
        return result
    for index, item in enumerate(raw[:3]):
        entry = {'index':index, 'row_type':type(item).__name__}
        if isinstance(item, dict):
            entry['fields'] = {key:{'present':key in item, **_source_value(item.get(key))}
                               for key in ('number','startDate','endDate')}
            entry['validation'] = _row_validation(item)
        else:
            entry['validation'] = 'malformed_row'
        result['records'].append(entry)
    return result


def _row_validation(item):
    if not isinstance(item, dict):
        return 'malformed_row'
    number = item.get('number')
    if type(number) is not int or number < 1:
        return 'invalid_period_number'
    begin, finish = _boundary(item.get('startDate')), _boundary(item.get('endDate'))
    if not begin:
        return 'invalid_start_boundary'
    if not finish:
        return 'invalid_end_boundary'
    if begin[1] != finish[1]:
        return 'mixed_boundary_types'
    a, b = begin[0], finish[0]
    if (a.astimezone(timezone.utc) > b.astimezone(timezone.utc)) if begin[1] == 'timestamp' else (a > b):
        return 'reversed_boundaries'
    return 'valid_row'


def league_period_source_trace(payload):
    """Expose only documented calendar fields and their primitive types."""
    top = isinstance(payload, dict)
    return {'schema':'athena.fantrax_league_period_source_trace.v1',
            'source':'fantrax_getLeagueInfo', 'payload_type':type(payload).__name__,
            'sample_limit_per_schedule':3,
            'rosterPeriods':_record_trace(payload.get('rosterPeriods') if top else None, 'rosterPeriods'),
            'scoringPeriods':_record_trace(payload.get('scoringPeriods') if top else None, 'scoringPeriods'),
            'warning':'Read-only whitelisted calendar field observations; no player, league or authentication data.'}


def inspect_lineup_period_schedule(payload, *, start_date: str, end_date: str, expected_scoring_period: int):
    """Summarize actual league schedule without exporting league identity."""
    start, end = _date(start_date), _date(end_date)
    if not start or not end or start > end or type(expected_scoring_period) is not int:
        raise ValueError('valid date window and scoring period required')
    out = {'schema':'athena.fantrax_lineup_period_schedule.v1',
           'status':'not_verified','source':'fantrax_getLeagueInfo',
           'start_date':start_date,'end_date':end_date,
           'historical_lineup_verified':False,'game_effective_eligibility_verified':False,
           'credit_eligible':False}
    # Public fxea general API is a top-level dictionary. Do not search arbitrary
    # nested keys for apparent schedules; that could accept unrelated objects.
    if not isinstance(payload, dict) or not isinstance(payload.get('rosterPeriods'), list):
        return dict(out, status='league_info_schema_unverified', reason='rosterPeriods_missing',
                    league_period_source_trace=league_period_source_trace(payload))
    roster = _schedule(payload.get('rosterPeriods'), start, end, 'roster')
    scoring = _schedule(payload.get('scoringPeriods'), start, end, 'scoring')
    out['roster_schedule'] = roster
    out['scoring_schedule'] = scoring
    out['league_period_source_trace'] = league_period_source_trace(payload)
    if roster['status'] != 'mapped':
        return dict(out, status='roster_schedule_unverified')
    # In points-based non-H2H leagues scoringPeriods may be absent. The user
    # supplies the scoring period; do not infer it from rosterPeriods.
    if scoring['status'] == 'mapped' and any(row['period'] != expected_scoring_period for row in scoring['date_periods']):
        return dict(out, status='scoring_period_mismatch', reason='requested_period_not_supported_by_calendar')
    distinct = roster['distinct_periods']
    out['roster_period_granularity'] = ('split_boundary_days' if roster.get('split_boundary_days') else
                                        'date_distinct' if distinct == (end-start).days+1 else
                                        'single_period' if distinct == 1 else 'multi_day_mixed')
    out['status'] = 'calendar_mapped_not_lineup_certified'
    out['interpretation'] = ('Lineup period boundaries are source-mapped; no period roster by itself proves '
                             'transaction-effective or game-lock eligibility.')
    return out
