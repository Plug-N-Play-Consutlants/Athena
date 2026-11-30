"""Fantrax timestamped roster calendar is an interval schedule, not a date-only schedule."""
from Tools.fantrax_lineup_period_schedule import inspect_lineup_period_schedule


def check(rows):
    return inspect_lineup_period_schedule({'rosterPeriods':rows},start_date='2026-11-16',end_date='2026-11-22',expected_scoring_period=8)


def row(n,a,b):
    return {'number':n, 'startDate':a, 'endDate':b}


def test_fantrax_observed_timestamp_and_split_start_day():
    data=[row(7,'2026-11-09T19:00:00.0-0500','2026-11-16T18:59:59.0-0500'),
          row(8,'2026-11-16T19:00:00.0-0500','2026-11-23T18:59:59.0-0500'),
          row(9,'2026-11-23T19:00:00.0-0500','2026-11-30T18:59:59.0-0500')]
    result=check(data)
    assert result['status']=='calendar_mapped_not_lineup_certified'
    schedule=result['roster_schedule']
    assert schedule['boundary_kind']=='timestamp'
    assert schedule['split_boundary_days']==1
    assert schedule['date_periods'][0]['period'] is None
    assert schedule['date_periods'][0]['periods']==[7,8]
    assert schedule['date_periods'][1]['period']==8
    assert schedule['intersecting_periods'][0]['endDate']=='2026-11-16T18:59:59.0-0500'
    assert result['roster_period_granularity']=='split_boundary_days'
    assert not result['historical_lineup_verified']


def test_actual_fantrax_sample_validates_row_boundaries():
    from Tools.fantrax_lineup_period_schedule import _row_validation
    assert _row_validation(row(1,'2026-09-29T17:00:00.0-0400','2026-10-05T18:59:59.0-0400'))=='valid_row'


def test_timezone_equivalent_continuity_and_dst():
    rows=[row(7,'2026-11-10T00:00:00.0-0400','2026-11-16T18:59:59.0-0500'),
          row(8,'2026-11-16T19:00:00.0-0500','2026-11-23T19:00:00.0-0500')]
    assert check(rows)['roster_schedule']['status']=='mapped'


def test_gap_or_overlapping_instant_blocks():
    good_start='2026-11-10T00:00:00.0-0500'
    for next_start,why in [('2026-11-16T19:00:02.0-0500','timestamp_gap'),
                           ('2026-11-16T18:59:59.0-0500','timestamp_overlap')]:
        rows=[row(7,good_start,'2026-11-16T18:59:59.0-0500'),
              row(8,next_start,'2026-11-23T18:59:59.0-0500')]
        result=check(rows)
        assert result['roster_schedule']['reason']=='roster_'+why
        assert result['status']=='roster_schedule_unverified'


def test_naive_timestamps_blocked():
    result=check([row(8,'2026-11-16T19:00:00','2026-11-23T18:59:59')])
    assert result['roster_schedule']['status']=='schedule_missing_or_invalid'


def test_date_only_contract_preserved():
    result=check([row(8,'2026-11-16','2026-11-22')])
    assert result['roster_period_granularity']=='single_period'
    assert result['roster_schedule']['date_periods'][0]['period']==8


def test_weekly_probe_does_not_choose_a_roster_for_split_day(monkeypatch, tmp_path):
    from Athena.Investigation import standings_archive
    from Tools import fantrax_nhl_crosscheck
    from Tools.fantrax_weekly_credit_reconciliation import probe_weekly_credit
    from Tests.test_fantrax_historical_lineup_gate_07106748 import payload
    from Tests.test_fantrax_weekly_credit_reconciliation_07106742 import snapshots
    before,after=snapshots([(1,10),(2,0)],[(1,17),(2,0)])
    monkeypatch.setattr(standings_archive,'load_snapshot',
                        lambda out,league,season,period: before if period==7 else after)
    monkeypatch.setattr(fantrax_nhl_crosscheck,'crosscheck',lambda pl,d:{
        'status':'compared_unverified','nhl':{'status':'complete','scheduled_games':2},
        'comparison':{'active_entries':2,'matched_exact_unique_names':2,
                      'equal_numeric_values':2,'different_numeric_values':0,
                      'not_in_nhl_game_boxscores':0}})
    calls=[]
    class Client:
        def __init__(self,**kwargs): pass
        def has_cookie_auth(self): return True
        def get_live_scoring_stats(self,day):return payload()
        def is_error_payload(self,pl):return False
        def get_team_rosters(self,period):
            calls.append(period)
            raise AssertionError('no single roster period can be assumed')
        def get_league_period_schedule(self):
            return {'rosterPeriods':[
                row(7,'2026-11-09T19:00:00.0-0500','2026-11-16T18:59:59.0-0500'),
                row(8,'2026-11-16T19:00:00.0-0500','2026-11-23T18:59:59.0-0500')]}
    result=probe_weekly_credit(league='league1',season='2026',period=8,
                                week_ending='2026-11-22',client_factory=Client,
                                archive_output=tmp_path)
    assert result['status']=='aggregate_equal_unverified_lineups'
    assert result['lineup_period_configuration']['roster_schedule']['split_boundary_days']==1
    assert result['historical_lineup_evidence']['reason']=='split_boundary_requires_game_effective_time'
    assert calls==[]
    assert not result['ledger_written']
