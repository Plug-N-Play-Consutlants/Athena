"""Bounded, read-only evidence inventory for JHLPAA lineup-lock rules.

The documented public getLeagueInfo calendar supplies roster periods, not an
independently certified lineup-lock policy or transaction effective-time rule.
Never convert calendar boundaries or NHL scheduled starts into those rules.
"""
from __future__ import annotations

from datetime import datetime, timezone
from Tools.fantrax_lineup_period_schedule import _boundary

# These are *field candidates* to inventory, not asserted provider contracts.
RULE_FIELDS = frozenset({
    'lineupLockTime', 'lineupLockType', 'lineupChangeSystem',
    'lineupChangesExecuted', 'lineupLockMinutes', 'lineupLockOffset',
    'lineupLock', 'transactionEffectiveTime', 'transactionEffectiveType',
    'transactionsEffective', 'rosterLockType', 'rosterLockTime',
})


def inspect_lineup_lock_evidence(league_info, roster_calendar, timeline):
    """Report limited observable rule-field presence and exact start/boundary ties.

    Unknown fields and their values are never exported. Even candidate fields
    are not accepted as certified policy without a separately reviewed schema.
    """
    result = {
        'schema': 'athena.fantrax_lineup_lock_evidence.v1',
        'status': 'league_lock_policy_not_source_verified',
        'source': 'fantrax_getLeagueInfo_and_NHL_scheduled_start',
        'source_contract': 'calendar_documented_lock_rule_not_verified',
        'candidate_rule_field_names_present': [],
        'candidate_rule_field_values_exported': False,
        'game_start_exact_roster_boundary_count': 0,
        'games_at_exact_roster_boundary': [],
        'game_start_not_lock_proof': True,
        'transaction_effective_rule_verified': False,
        'lineup_lock_rule_verified': False,
        'historical_lineup_verified': False,
        'credit_eligible': False,
        'ledger_written': False,
        'next_evidence_required': 'JHLPAA-specific Fantrax league rules and transaction/lineup effective-time source',
    }
    if isinstance(league_info, dict):
        # Presence-only and bounded. Do not infer nested schemas or export
        # possible private league settings values from arbitrary payloads.
        result['candidate_rule_field_names_present'] = sorted(RULE_FIELDS.intersection(league_info))
    if not isinstance(roster_calendar, dict) or not isinstance(timeline, dict):
        return result
    rows = roster_calendar.get('roster_schedule', {}).get('intersecting_periods', [])
    if not isinstance(rows, list):
        return result
    starts = set()
    for item in rows:
        if not isinstance(item, dict):
            continue
        boundary = _boundary(item.get('startDate'))
        if boundary and boundary[1] == 'timestamp':
            starts.add(boundary[0].astimezone(timezone.utc))
    for day in timeline.get('days', []) if isinstance(timeline.get('days'), list) else []:
        if not isinstance(day, dict):
            continue
        for game in day.get('games', []) if isinstance(day.get('games'), list) else []:
            if not isinstance(game, dict) or game.get('status') != 'scheduled_start_mapped':
                continue
            stamp = _boundary(game.get('scheduled_start_utc'))
            if not stamp or stamp[1] != 'timestamp':
                continue
            if stamp[0].astimezone(timezone.utc) in starts:
                result['game_start_exact_roster_boundary_count'] += 1
                if len(result['games_at_exact_roster_boundary']) < 10 and type(game.get('game_id')) is int:
                    result['games_at_exact_roster_boundary'].append(game['game_id'])
    return result
