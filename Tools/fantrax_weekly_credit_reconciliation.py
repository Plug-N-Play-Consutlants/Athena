"""Read-only, bounded seven-day JHLPAA scoring reconciliation.

All player/team identifiers and point values stay in memory. Only aggregate
coverage and reconciliation counts are returned. Neither this module nor the
calling CLI writes player-level ledger data or authenticated source payloads.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

from Tools.fantrax_period_probe import _dated_credit_snapshot, _daily_credit_shape, _explicit_date_markers



def _historical_roster_context(payloads: dict, roster: dict | None, *, period: int) -> dict:
    """Compare daily ACTIVE scorer/team IDs against a period roster snapshot.

    A period snapshot is not a dated lineup or a transaction-effective ledger.
    Even perfect correspondence cannot certify historical daily lineup credit.
    Export aggregate counts only, never private player or fantasy team IDs.
    """
    out = {'status': 'period_roster_unavailable', 'snapshot_scope': 'period_not_daily',
           'game_effective_eligibility_verified': False,
           'historical_lineup_verified': False, 'credit_eligible': False,
           'source': 'fantrax_getTeamRosters_period',
           'reason': 'no_validated_period_snapshot'}
    if not isinstance(roster, dict) or roster.get('verified') is not True or roster.get('status') != 'verified_period_rosters' or roster.get('period') != period:
        return out
    rows = roster.get('records')
    teams = roster.get('teams')
    if not isinstance(rows, list) or not isinstance(teams, list) or not rows or not teams:
        return dict(out, status='period_roster_invalid', reason='missing_roster_records')
    roster_teams = {str(t.get('team_id')) for t in teams if isinstance(t, dict)}
    if len(roster_teams) != len(teams) or not roster_teams:
        return dict(out, status='period_roster_invalid', reason='ambiguous_team_ids')
    by_player = {}
    for r in rows:
        if not isinstance(r, dict) or not r.get('player_id') or not r.get('owner_team_id') or type(r.get('active_for_period')) is not bool:
            return dict(out, status='period_roster_invalid', reason='invalid_player_record')
        player = str(r['player_id'])
        owner = str(r['owner_team_id'])
        if player in by_player or owner not in roster_teams:
            return dict(out, status='period_roster_invalid', reason='duplicate_player_or_unknown_team')
        by_player[player] = (owner, r['active_for_period'])
    observations = same_team_active = different_team = reserve_or_inactive = not_in_snapshot = 0
    daily_teams = set()
    for day, payload in sorted(payloads.items()):
        records, meta = _dated_credit_snapshot(payload)
        if not meta.get('usable') and records:
            return dict(out, status='daily_snapshot_invalid', reason='unusable_daily_scoring')
        for (team, player) in records:
            observations += 1
            daily_teams.add(str(team))
            record = by_player.get(str(player))
            if record is None:
                not_in_snapshot += 1
            elif record[0] != str(team):
                different_team += 1
            elif not record[1]:
                reserve_or_inactive += 1
            else:
                same_team_active += 1
    return {'status': 'period_snapshot_compared_context_only',
            'snapshot_scope':'period_not_daily', 'source':'fantrax_getTeamRosters_period',
            'roster_teams':len(roster_teams), 'roster_players':len(by_player),
            'daily_teams_seen':len(daily_teams), 'player_day_observations':observations,
            'same_team_active_in_snapshot':same_team_active,
            'different_owner_in_snapshot':different_team,
            'reserve_or_inactive_in_snapshot':reserve_or_inactive,
            'not_in_period_snapshot':not_in_snapshot,
            'historical_lineup_verified':False,
            'game_effective_eligibility_verified':False, 'credit_eligible':False,
            'interpretation':'Period roster observations do not establish lineups or transaction timing on individual game dates.'}


def _reconcile_weekly_payloads(payloads: dict, *, start_date: str, end_date: str,
                               cumulative_before: dict | None = None,
                               cumulative_after: dict | None = None,
                               nhl_crosschecks: dict | None = None,
                               period_roster: dict | None = None, period: int | None = None) -> dict:
    """Pure, deterministic aggregation. Archives must be independently validated.

    A complete daily response is NOT proof of historical lineup authorization.
    Score equality is observational, never sufficient for a ledger write.
    """
    days = [(date.fromisoformat(start_date) + timedelta(days=i)).isoformat() for i in range(7)]
    if days[-1] != end_date:
        raise ValueError('week must contain exactly seven inclusive calendar days')
    summary = {'schema': 'athena.fantrax_weekly_credit_reconciliation.v1',
               'start_date': start_date, 'end_date': end_date,
               'status': 'incomplete', 'verified_period_credit': False,
               'historical_lineup_verified': False, 'ledger_written': False,
               'credit_eligible': False, 'daily_evidence': [],
               'historical_lineup_evidence': {'status':'not_checked', 'historical_lineup_verified':False},
               'official_comparison': {
                   'status': 'not_checked', 'period_totals_reconciled': False}}
    totals = defaultdict(lambda: Decimal('0'))
    seen_days = Counter()
    valid_all = True
    for day in days:
        raw = payloads.get(day)
        if not isinstance(raw, dict):
            summary['daily_evidence'].append({'date':day,'status':'response_missing'})
            valid_all = False
            continue
        shape = _daily_credit_shape(raw)
        records, meta = _dated_credit_snapshot(raw)
        markers = _explicit_date_markers(raw, day)
        # An empty day can genuinely have zero NHL games; however, the provider
        # cannot be treated as complete if ACTIVE team coverage is absent.
        counts = shape.get('counts', {})
        complete_structure = (shape.get('status') == 'structure_only'
                              and (nhl_crosschecks is None or shape.get('scorer_map_present') is True)
                              and counts.get('teams_examined', 0) > 0
                              and counts.get('teams_with_active_map') == counts.get('teams_examined')
                              and counts.get('teams_without_active_map',0) == 0
                              and (nhl_crosschecks is None or counts.get('active_ids_absent_from_scorer_map',0) == 0)
                              and counts.get('active_ids_on_multiple_teams',0) == 0
                              and meta.get('duplicate_player_entries',0) == 0
                              and meta.get('entries_without_numeric_object1',0) == 0)
        # A zero-scoring day requires corroboration by an official empty NHL
        # schedule. No NHL check means no empty-day exception.
        zero_day = (not records and nhl_crosschecks is not None
                    and isinstance(nhl_crosschecks.get(day), dict)
                    and nhl_crosschecks[day].get('status') == 'verified_zero_game_day'
                    and nhl_crosschecks[day].get('nhl', {}).get('status') == 'complete'
                    and nhl_crosschecks[day].get('nhl', {}).get('scheduled_games') == 0)
        good = complete_structure and (meta.get('usable') or zero_day)
        valid_all &= good
        detail = {'date':day,'status':'inspected' if good else 'unusable',
                  'active_entries':len(records),
                  'teams_with_active_map':shape.get('counts',{}).get('teams_with_active_map',0),
                  'date_marker_matches':markers.get('exact_requested_date_matches',0)}
        if nhl_crosschecks is not None:
            check = nhl_crosschecks.get(day, {})
            comp = check.get('comparison',{}) if isinstance(check,dict) else {}
            comparison_pass = (check.get('status') == 'compared_unverified'
                               and check.get('nhl',{}).get('status') == 'complete'
                               and comp.get('active_entries') == len(records)
                               and comp.get('matched_exact_unique_names') == len(records)
                               and comp.get('equal_numeric_values') == len(records)
                               and comp.get('different_numeric_values') == 0
                               and comp.get('not_in_nhl_game_boxscores') == 0
                               and comp.get('ambiguous_nhl_names_for_active',0) == 0
                               and comp.get('fantrax_name_missing',0) == 0
                               and comp.get('ambiguous_active_names',0) == 0
                               and comp.get('conflicting_scorer_names',0) == 0)
            if zero_day and good:
                detail['nhl_ga_crosscheck'] = 'verified_zero_game_day'
                detail['nhl_scheduled_games'] = 0
                comparison_pass = True
            elif comparison_pass:
                detail['nhl_ga_crosscheck'] = 'matched'
                detail['nhl_scheduled_games'] = check.get('nhl', {}).get('scheduled_games')
            else:
                # Structured, bounded reason: never export provider text or
                # player identities. Separates source failure from mismatch.
                kind = check.get('status', 'missing_crosscheck') if isinstance(check,dict) else 'missing_crosscheck'
                if kind == 'compared_unverified':
                    if comp.get('different_numeric_values', 0):
                        kind = 'numeric_scoring_mismatch'
                    elif comp.get('ambiguous_nhl_names_for_active', 0):
                        kind = 'ambiguous_nhl_identity_for_active_player'
                    elif comp.get('not_in_nhl_game_boxscores', 0):
                        kind = 'nhl_player_absent'
                    elif comp.get('matched_exact_unique_names', 0) != len(records):
                        kind = 'incomplete_player_identity_join'
                    else:
                        kind = 'comparison_coverage_incomplete'
                detail['nhl_ga_crosscheck'] = kind
                if isinstance(check,dict):
                    nhl_info = check.get('nhl', {})
                    detail['nhl_status'] = nhl_info.get('status') if isinstance(nhl_info,dict) else None
                    if isinstance(nhl_info,dict) and nhl_info.get('failure_category'):
                        detail['nhl_failure_category'] = nhl_info['failure_category']
                    detail['nhl_scheduled_games'] = nhl_info.get('scheduled_games') if isinstance(nhl_info,dict) else None
                    detail['matched_players'] = comp.get('matched_exact_unique_names', 0)
                    detail['equal_values'] = comp.get('equal_numeric_values', 0)
                    detail['different_values'] = comp.get('different_numeric_values', 0)
                    detail['absent_from_nhl'] = comp.get('not_in_nhl_game_boxscores', 0)
                    detail['ambiguous_nhl_active'] = comp.get('ambiguous_nhl_names_for_active', 0)
                    if kind == 'ambiguous_nhl_identity_for_active_player' and isinstance(check.get('identity_collision_trace'),dict):
                        detail['identity_collision_trace'] = check['identity_collision_trace']
            valid_all &= comparison_pass
        summary['daily_evidence'].append(detail)
        if good:
            for (team, scorer), value in records.items():
                totals[team] += value
                seen_days[(team, scorer)] += 1
    summary['daily_responses_complete'] = valid_all
    summary['days_examined'] = len(days)
    summary['teams_with_candidate_daily_values'] = len(totals)
    summary['unique_active_player_team_pairs'] = len(seen_days)
    summary['total_active_player_days'] = sum(seen_days.values())
    if not valid_all:
        summary['status'] = 'daily_evidence_incomplete'
        return summary

    if not isinstance(cumulative_before, dict) or not isinstance(cumulative_after, dict):
        summary['status'] = 'archive_unavailable'
        summary['official_comparison']['status'] = 'validated_archives_required'
        return summary
    from Athena.Investigation.standings_archive import validate_snapshot
    try:
        before = validate_snapshot(cumulative_before)
        after = validate_snapshot(cumulative_after)
        if (before['period'] + 1 != after['period'] or before['league_id'] != after['league_id']
                or str(before['season']) != str(after['season'])
                or len(before['teams']) != len(after['teams'])):
            raise ValueError('archive period/season/league/team-count mismatch')
        b = {x['team_id']:Decimal(str(x['points'])) for x in before['teams']}
        a = {x['team_id']:Decimal(str(x['points'])) for x in after['teams']}
        if set(a) != set(b) or set(a) != set(totals):
            raise ValueError('archive/daily fantasy team identifiers differ')
        official = {team: a[team] - b[team] for team in a}
        if any(x < 0 for x in official.values()):
            raise ValueError('cumulative points decreased')
        matches = sum(totals[t] == official[t] for t in official)
        mismatches = len(official) - matches
        summary['official_comparison'] = {
            'status':'compared', 'teams_compared':len(official),
            'teams_equal':matches, 'teams_different':mismatches,
            'candidate_total_equals_official':matches == len(official),
            'period_totals_reconciled':matches == len(official),
            'source':'validated_cumulative_archive_delta',
            'source_period_before':before['period'], 'source_period_after':after['period'],
        }
        summary['status'] = 'aggregate_equal_unverified_lineups' if not mismatches else 'aggregate_mismatch'
        if period is not None:
            summary['historical_lineup_evidence'] = _historical_roster_context(payloads, period_roster, period=period)
    except (ValueError, TypeError, ArithmeticError):
        summary['status'] = 'archive_identity_or_contract_error'
        summary['official_comparison']['status'] = 'invalid_or_incompatible_archives'
    return summary


def _reconstruct_weekly_player_evidence(payloads, summary, *, league, season, period,
                                        archive_output, archives):
    """Reuse validated observations and local normalized archives in memory.

    This does not issue additional provider requests or export identifiers.
    The existing weekly diagnostic remains aggregate-only even when it can
    perform an exact player/date join against v67.60 official production.
    """
    from Athena.Investigation.historical_player_credit import (
        reconstruct_player_credit, summarize_player_credit,
    )
    import json
    from Athena.Investigation.historical_roster_attribution import roster_path, _valid_cached
    from Athena.Investigation.standings_archive import compare_archived
    empty = {"status": "nhl_production_unavailable", "records": [],
             "limitations": ["Run the historical scoring investigation for this reporting week first"]}
    if archive_output is None or not str(league).isalnum() or not str(season).isdigit():
        return summarize_player_credit(empty)
    target = Path(archive_output)
    try:
        nhl = json.loads((target / "PeriodPlayerProduction" / str(league) / str(season) /
                          f"period_{period:03d}.json").read_text(encoding="utf-8"))
        if (not isinstance(nhl, dict) or nhl.get("verified") is not True or
                nhl.get("league_id") != str(league) or nhl.get("season") != str(season) or
                nhl.get("period") != period or nhl.get("reporting_dates") !=
                [summary["start_date"], summary["end_date"]]):
            return summarize_player_credit({**empty, "status": "nhl_archive_scope_unverified"})
    except (OSError, ValueError, TypeError, KeyError):
        return summarize_player_credit(empty)
    roster = {}
    after = archives.get(period, {})
    expected = len(after["teams"]) if isinstance(after.get("teams"), list) else None
    try:
        candidate = json.loads(roster_path(target, str(league), season, period).read_text(encoding="utf-8"))
        if _valid_cached(candidate, str(league), season, period, expected):
            roster = candidate
            if expected is None:
                expected = roster.get("team_count")
    except (OSError, ValueError, TypeError, KeyError):
        pass
    try:
        comparison = compare_archived(target, str(league), season, period)
    except (OSError, ValueError, TypeError, KeyError):
        comparison = {}
    records, covered = [], []
    # Compare independently structurally inspected days even if aggregate or
    # name-based NHL crosschecks fail. Preserve those failures in the parent
    # diagnostic. Never translate such observations into credited points.
    for item in summary.get("daily_evidence", []):
        if item.get("status") != "inspected":
            continue
        day = item["date"]
        rows, meta = _dated_credit_snapshot(payloads.get(day))
        if not meta.get("usable") and not (not rows and item.get("nhl_ga_crosscheck") == "verified_zero_game_day"):
            continue
        if len(rows) != item.get("active_entries"):
            continue
        if expected is None or item.get("teams_with_active_map") != expected:
            continue
        covered.append(day)
        records.extend({"date": day, "team_id": str(t), "player_id": str(p),
                        "observed_points": str(value),
                        "date_marker_observed": item.get("date_marker_matches", 0) > 0}
                       for (t, p), value in rows.items())
    observation = {"league_id": str(league), "season": str(season), "period": period,
                   "reporting_dates": [summary["start_date"], summary["end_date"]],
                   "source": "fantrax_getLiveScoringStats_candidate_ACTIVE_object1",
                   "covered_dates": covered, "records": records}
    return summarize_player_credit(reconstruct_player_credit(roster, nhl, comparison,
                                                              observations=observation))


def probe_weekly_credit(*, league: str, season: str, period: int,
                        week_ending: str, client_factory=None,
                        archive_output: Path | None = None, nhl_crosscheck=True) -> dict:
    """Acquire seven daily responses and compare against *validated* archived standings.

    Caller supplies week-ending date and scoring period explicitly. Never infer
    league period boundaries from the NHL calendar. Safe failure on any missing
    day, NHL evidence, or official archive. No ledger write path is exposed.
    """
    if not league or type(period) is not int or period < 2 or not str(season).isdigit():
        raise ValueError('Configured league, season and period >= 2 are required')
    try:
        last = date.fromisoformat(week_ending)
        if last.isoformat() != week_ending:
            raise ValueError('noncanonical date')
    except (ValueError, TypeError) as e:
        raise ValueError('Week ending must be YYYY-MM-DD') from e
    first = last - timedelta(days=6)
    base = {'schema':'athena.fantrax_weekly_credit_reconciliation.v1',
            'start_date':first.isoformat(), 'end_date':week_ending,
            'requested_season':str(season), 'requested_period':period,
            'status':'not_attempted', 'credit_eligible':False,
            'verified_period_credit':False, 'historical_lineup_verified':False,
            'ledger_written':False}
    if client_factory is None:
        from Providers.Fantrax.fantrax_client import FantraxClient
        client_factory = FantraxClient
    try:
        client = client_factory(league_id=league, season=season)
        if not client.has_cookie_auth():
            return dict(base, status='authentication_unavailable')
        payloads, checks, errors = {}, {}, []
        for i in range(7):
            day = (first + timedelta(days=i)).isoformat()
            try:
                payload = client.get_live_scoring_stats(day)
                if client.is_error_payload(payload):
                    errors.append({'date':day,'error':'provider_error'})
                    continue
                payloads[day] = payload
                if nhl_crosscheck:
                    from Tools.fantrax_nhl_crosscheck import crosscheck
                    checks[day] = crosscheck(payload, day)
            except Exception as exc:
                errors.append({'date':day,'error':type(exc).__name__})
        archives = {}
        archive_errors = []
        if archive_output is not None:
            from Athena.Investigation.standings_archive import load_snapshot
            for p in (period-1, period):
                try:
                    archives[p] = load_snapshot(archive_output, str(league), season, p)
                except (OSError, ValueError, TypeError) as exc:
                    archive_errors.append({'period':p,'error':type(exc).__name__})
        result = _reconcile_weekly_payloads(payloads, start_date=first.isoformat(),end_date=week_ending,
                                             cumulative_before=archives.get(period-1),
                                             cumulative_after=archives.get(period),
                                             nhl_crosschecks=checks if nhl_crosscheck else None)
        # Read the authoritative roster calendar before passing any period
        # number to getTeamRosters. A scoring period is not a roster period.
        if result.get('status') == 'aggregate_equal_unverified_lineups':
            try:
                from Tools.fantrax_lineup_period_schedule import inspect_lineup_period_schedule
                if not hasattr(client, 'get_league_period_schedule'):
                    result['lineup_period_configuration'] = {
                        'status':'acquisition_unavailable', 'reason':'client_method_missing',
                        'historical_lineup_verified':False, 'credit_eligible':False}
                else:
                    calendar = client.get_league_period_schedule()
                    if client.is_error_payload(calendar):
                        raise ValueError('provider_calendar_error')
                    result['lineup_period_configuration'] = inspect_lineup_period_schedule(
                        calendar, start_date=first.isoformat(), end_date=week_ending,
                        expected_scoring_period=period)
            except Exception as exc:
                result['lineup_period_configuration'] = {
                    'status':'acquisition_unavailable', 'reason':type(exc).__name__,
                    'historical_lineup_verified':False, 'credit_eligible':False}

            lineup_calendar = result['lineup_period_configuration']
            from Tools.fantrax_lineup_lock_evidence import inspect_lineup_lock_evidence
            result['lineup_lock_rule_evidence'] = inspect_lineup_lock_evidence(
                calendar if 'calendar' in locals() and isinstance(calendar, dict) else None,
                lineup_calendar, {})
            # Official scheduled puck drop is an interval locator only.  It
            # cannot certify Fantrax lock timing or player eligibility.
            if (lineup_calendar.get('status') == 'calendar_mapped_not_lineup_certified'
                    and lineup_calendar.get('roster_schedule',{}).get('split_boundary_days',0)):
                try:
                    from Tools.fantrax_game_effective_roster_timeline import acquire_split_date_scoreboards
                    result['game_start_roster_timeline'] = acquire_split_date_scoreboards(lineup_calendar)
                except Exception as exc:
                    result['game_start_roster_timeline'] = {
                        'status':'acquisition_unavailable','reason':type(exc).__name__,
                        'historical_lineup_verified':False,
                        'game_effective_eligibility_verified':False,
                        'credit_eligible':False,'ledger_written':False}
            # Fetch both historical period snapshots on a split day only as
            # contextual comparisons. A player-day cannot be assigned to a
            # game or a lock solely from the scheduled puck drop.
            timeline = result.get('game_start_roster_timeline', {})
            result['lineup_lock_rule_evidence'] = inspect_lineup_lock_evidence(
                calendar if 'calendar' in locals() and isinstance(calendar, dict) else None,
                lineup_calendar, timeline)
            if timeline.get('status') == 'scheduled_starts_mapped_not_lock_certified':
                from Athena.Investigation.historical_roster_attribution import normalize_period_rosters
                split_dates = [r['date'] for r in lineup_calendar.get('roster_schedule',{}).get('date_periods',[])
                               if r.get('split_boundary_day')]
                periods = sorted(set(row['number'] for row in
                    lineup_calendar.get('roster_schedule',{}).get('intersecting_periods',[])))
                contexts = []
                if len(periods) <= 3 and len(split_dates) <= 2:
                    for roster_number in periods:
                        try:
                            raw_roster = client.get_team_rosters(roster_number)
                            normalized = normalize_period_rosters(raw_roster, league_id=league,
                                season=season, period=roster_number,
                                expected_teams=result['teams_with_candidate_daily_values'])
                            comparison = _historical_roster_context(
                                {d:payloads[d] for d in split_dates if d in payloads},
                                normalized, period=roster_number)
                            contexts.append({'roster_period':roster_number, 'comparison':comparison})
                        except Exception as exc:
                            contexts.append({'roster_period':roster_number,
                                'comparison':{'status':'period_roster_acquisition_unverified',
                                              'reason':type(exc).__name__,
                                              'historical_lineup_verified':False,
                                              'credit_eligible':False}})
                result['split_day_roster_snapshot_context'] = {
                    'status':'period_snapshots_context_only',
                    'days':split_dates,'snapshots':contexts,
                    'historical_lineup_verified':False,
                    'game_effective_eligibility_verified':False,
                    'credit_eligible':False,'ledger_written':False,
                    'interpretation':'Comparisons against both period snapshots cannot identify the actual game-lock or transaction-effective lineup.'}
            rows = lineup_calendar.get('roster_schedule',{}).get('date_periods',[])
            roster_periods = {row['period'] for row in rows if row.get('period') is not None}
            has_split_days = any(row.get('split_boundary_day') for row in rows)
            legacy_client = not hasattr(client, 'get_league_period_schedule')
            if ((lineup_calendar.get('status') == 'calendar_mapped_not_lineup_certified'
                    and len(roster_periods) == 1 and not has_split_days) or legacy_client):
                # The source mapping, not the scoring period, chooses which
                # roster snapshot to fetch. It remains period-only context.
                roster_period = next(iter(roster_periods)) if not legacy_client else period
                try:
                    from Athena.Investigation.historical_roster_attribution import normalize_period_rosters
                    raw_roster = client.get_team_rosters(roster_period)
                    roster = normalize_period_rosters(raw_roster, league_id=league, season=season,
                        period=roster_period, expected_teams=result['teams_with_candidate_daily_values'])
                    result['historical_lineup_evidence'] = _historical_roster_context(
                        payloads, roster, period=roster_period)
                    if legacy_client:
                        result['historical_lineup_evidence']['calendar_identity_unverified'] = True
                except Exception as exc:
                    result['historical_lineup_evidence'] = {
                        'status':'period_roster_acquisition_unverified',
                        'reason':type(exc).__name__, 'historical_lineup_verified':False,
                        'game_effective_eligibility_verified':False, 'credit_eligible':False}
            else:
                result['historical_lineup_evidence'] = {
                    'status':'period_snapshot_not_date_mapped',
                    'reason':('split_boundary_requires_game_effective_time' if has_split_days
                              else 'single_roster_period_not_source_verified'),
                    'historical_lineup_verified':False,
                    'game_effective_eligibility_verified':False, 'credit_eligible':False}
        result.update(requested_season=str(season), requested_period=period,
                      acquisition_errors=errors, archive_errors=archive_errors)
        result['nhl_all_days_crosschecked'] = bool(nhl_crosscheck and
                  all(d.get('nhl_ga_crosscheck') in ('matched', 'verified_zero_game_day') for d in result['daily_evidence']))
        try:
            result['historical_player_credit_reconstruction'] = _reconstruct_weekly_player_evidence(
                payloads, result, league=league, season=season, period=period,
                archive_output=archive_output, archives=archives)
        except Exception as exc:
            # A new optional evidence projection must never suppress the
            # established aggregate weekly diagnostic or leak provider data.
            result['historical_player_credit_reconstruction'] = {
                'status':'reconstruction_unavailable', 'reason':type(exc).__name__,
                'verified_period_credit':False, 'credit_eligible':False,
                'historical_lineup_verified':False, 'ledger_written':False}
        return result
    except Exception as exc:
        return dict(base, status='probe_failed',exception_type=type(exc).__name__)
