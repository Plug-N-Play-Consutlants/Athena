"""Weekly scoring evidence: zero-game dates and diagnostic failure separation."""
from datetime import date, timedelta
from Tools import fantrax_nhl_crosscheck as nhl
from Tools.fantrax_weekly_credit_reconciliation import _reconcile_weekly_payloads


def daily_payload(positive=False):
    stats = {'player-a': {'object1': 2}} if positive else {}
    return {'data': {'scorerMap': ({'x': {'a': {'b': [{'scorer': {'scorerId': 'player-a', 'name': 'Example Player'}}]}}} if positive else {}), 'statsPerTeam': {'allTeamsStats': {
        str(i): {'ACTIVE': {'statsMap': stats if i == 1 else {}}} for i in range(1, 15)
    }}}}


def date_range():
    return [(date(2026, 11, 16)+timedelta(days=i)).isoformat() for i in range(7)]


def good_check(n=1):
    return {'status': 'compared_unverified', 'nhl': {'status': 'complete', 'scheduled_games': 2},
            'comparison': {'active_entries': n, 'matched_exact_unique_names': n,
                           'equal_numeric_values': n, 'different_numeric_values':0,
                           'not_in_nhl_game_boxscores': 0}}


def test_offday_standalone_requires_empty_nhl_schedule_and_complete_fantrax(monkeypatch):
    monkeypatch.setattr(nhl, '_nhl_date_points', lambda date, get: ({}, {'status': 'complete',
            'scheduled_games': 0, 'final_games': 0, 'nhl_skaters': 0}))
    report = nhl.crosscheck(daily_payload(), '2026-11-20', get=lambda *a,**k: None)
    assert report['status'] == 'verified_zero_game_day'
    assert report['comparison']['active_entries'] == 0
    assert report['ledger_written'] is False and report['credit_eligible'] is False
    report = nhl.crosscheck(daily_payload(positive=True), '2026-11-20', get=lambda *a,**k: None)
    assert report['status'] == 'zero_game_fantrax_conflict'


def test_week_accepts_zero_day_only_with_nhl_corroboration():
    days = date_range()
    payloads = {day: daily_payload(positive=day != '2026-11-20') for day in days}
    checks = {day:good_check() for day in days}
    checks['2026-11-20'] = {'status': 'verified_zero_game_day',
                           'nhl': {'status':'complete', 'scheduled_games':0},
                           'comparison': {'active_entries':0}}
    r = _reconcile_weekly_payloads(payloads, start_date=days[0], end_date=days[-1],
                                   nhl_crosschecks=checks)
    assert r['status'] == 'archive_unavailable'
    assert r['daily_responses_complete'] is True
    assert r['daily_evidence'][4]['nhl_ga_crosscheck'] == 'verified_zero_game_day'
    assert r['total_active_player_days'] == 6
    assert not r['ledger_written']
    checks.pop('2026-11-20')
    r = _reconcile_weekly_payloads(payloads, start_date=days[0], end_date=days[-1],
                                   nhl_crosschecks=checks)
    assert r['status'] == 'daily_evidence_incomplete'


def test_week_explains_incomplete_nhl_acquisition_and_score_disagreement():
    days = date_range()
    payloads = {day: daily_payload(positive=True) for day in days}
    checks = {day:good_check() for day in days}
    checks[days[0]] = {'status':'nhl_incomplete',
                       'nhl': {'status':'roster_identity_unavailable',
                               'failure_category':'roster_spots_missing'}}
    checks[days[1]] = {'status':'compared_unverified', 'nhl': {'status':'complete'},
                       'comparison': {'active_entries':1,'matched_exact_unique_names':1,
                                      'equal_numeric_values':0,'different_numeric_values':1}}
    r = _reconcile_weekly_payloads(payloads, start_date=days[0], end_date=days[-1],
                                   nhl_crosschecks=checks)
    assert r['status'] == 'daily_evidence_incomplete'
    assert r['daily_evidence'][0]['nhl_status'] == 'roster_identity_unavailable'
    assert r['daily_evidence'][0]['nhl_failure_category'] == 'roster_spots_missing'
    assert r['daily_evidence'][1]['different_values'] == 1
    assert r['daily_evidence'][1]['nhl_ga_crosscheck'] == 'numeric_scoring_mismatch'
    assert not r['credit_eligible']


def test_week_rejects_nhl_name_ambiguity_affecting_active_player():
    days = date_range()
    payloads = {day: daily_payload(positive=True) for day in days}
    checks = {day:good_check() for day in days}
    checks[days[0]] = {'status':'compared_unverified',
                      'nhl': {'status':'complete','scheduled_games':2,'ambiguous_nhl_names':1},
                      'comparison': {'active_entries':1,'matched_exact_unique_names':0,
                                     'equal_numeric_values':0,'different_numeric_values':0,
                                     'not_in_nhl_game_boxscores':0,
                                     'ambiguous_nhl_names_for_active':1}}
    r = _reconcile_weekly_payloads(payloads,start_date=days[0],end_date=days[-1],nhl_crosschecks=checks)
    assert r['status'] == 'daily_evidence_incomplete'
    assert r['daily_evidence'][0]['nhl_ga_crosscheck'] == 'ambiguous_nhl_identity_for_active_player'
    assert r['daily_evidence'][0]['ambiguous_nhl_active'] == 1
    assert r['ledger_written'] is False


def test_week_forwards_bounded_identity_collision_source_trace():
    days = date_range()
    payloads = {day: daily_payload(positive=True) for day in days}
    checks = {day:good_check() for day in days}
    trace = {'status':'source_identity_unresolved','entries_shown':1,'unresolved_active_entries':1,
             'cases':[{'fantrax_scorer_id':'one','fantrax_name':'jack hughes',
                       'fantrax_nhl_team':None,'nhl_candidates':[{'nhl_player_id':10,'nhl_team':'LAK'},
                                                                {'nhl_player_id':20,'nhl_team':'NJD'}],
                       'rejection_reason':'fantrax_team_missing_or_conflicting'}]}
    checks[days[0]] = {'status':'compared_unverified','nhl':{'status':'complete','scheduled_games':2},
                       'comparison':{'active_entries':1,'matched_exact_unique_names':0,
                                     'ambiguous_nhl_names_for_active':1},'identity_collision_trace':trace}
    r = _reconcile_weekly_payloads(payloads, start_date=days[0], end_date=days[-1], nhl_crosschecks=checks)
    assert r['daily_evidence'][0]['identity_collision_trace'] == trace
    assert r['daily_evidence'][1]['nhl_ga_crosscheck']=='matched'
    assert r['ledger_written'] is False
