"""Calendar evidence never certifies historical player credit."""
from Tools.fantrax_lineup_period_schedule import inspect_lineup_period_schedule


def sample(roster_rows, scoring_rows=None):
    data={'rosterPeriods':roster_rows}
    if scoring_rows is not None:
        data['scoringPeriods']=scoring_rows
    return data


def row(n,a,b):
    return {'number':n,'startDate':a,'endDate':b}


def inspect(data):
    return inspect_lineup_period_schedule(data,start_date='2026-11-16',end_date='2026-11-22',expected_scoring_period=8)


def test_weekly_roster_calendar_separate_from_scoring():
    r=inspect(sample([row(8,'2026-11-16','2026-11-22')], [row(8,'2026-11-16','2026-11-22')]))
    assert r['status']=='calendar_mapped_not_lineup_certified'
    assert r['roster_period_granularity']=='single_period'
    assert r['roster_schedule']['distinct_periods']==1
    assert not r['historical_lineup_verified'] and not r['credit_eligible']


def test_daily_roster_periods_only_certify_calendar():
    r=inspect(sample([row(i+20,f'2026-11-{i+16}',f'2026-11-{i+16}') for i in range(7)],
                     [row(8,'2026-11-16','2026-11-22')]))
    assert r['roster_period_granularity']=='date_distinct'
    assert r['roster_schedule']['date_periods'][1]['period']==21
    assert not r['historical_lineup_verified']


def test_absent_scoring_calendar_does_not_map_scoring_from_roster():
    r=inspect(sample([row(105,'2026-11-16','2026-11-22')]))
    assert r['status']=='calendar_mapped_not_lineup_certified'
    assert r['scoring_schedule']['status']=='schedule_missing_or_invalid'


def test_mismatch_scoring_period_blocks_period_claim():
    r=inspect(sample([row(7,'2026-11-16','2026-11-22')], [row(9,'2026-11-16','2026-11-22')]))
    assert r['status']=='scoring_period_mismatch' and not r['credit_eligible']


def test_bad_schema_overlap_gap_and_duplicate_period_fail_closed():
    assert inspect({})['status']=='league_info_schema_unverified'
    assert inspect(sample([row(1,'2026-11-16','2026-11-18'),row(2,'2026-11-18','2026-11-22')]))['status']=='roster_schedule_unverified'
    assert inspect(sample([row(1,'2026-11-16','2026-11-18')]))['status']=='roster_schedule_unverified'
    assert inspect(sample([row(1,'2026-11-16','2026-11-18'),row(1,'2026-11-19','2026-11-22')]))['status']=='roster_schedule_unverified'


def test_raw_player_metadata_not_leaked():
    x=sample([row(8,'2026-11-16','2026-11-22')])
    x['playerInfo']={'secret':'PRIVATE_PLAYER_123'}
    assert 'PRIVATE_PLAYER_123' not in str(inspect(x))


def test_authenticated_week_collects_period_calendar_only_after_reconciliation(monkeypatch,tmp_path):
    from Athena.Investigation import standings_archive
    from Tools import fantrax_nhl_crosscheck
    from Tools.fantrax_weekly_credit_reconciliation import probe_weekly_credit
    from Tests.test_fantrax_historical_lineup_gate_07106748 import payload
    from Tests.test_fantrax_weekly_credit_reconciliation_07106742 import snapshots
    b,a=snapshots([(1,10),(2,0)],[(1,17),(2,0)])
    monkeypatch.setattr(standings_archive,'load_snapshot',lambda out,league,season,p: b if p==7 else a)
    monkeypatch.setattr(fantrax_nhl_crosscheck,'crosscheck',lambda pl, d:{
        'status':'compared_unverified','nhl':{'status':'complete','scheduled_games':2},
        'comparison':{'active_entries':2,'matched_exact_unique_names':2,'equal_numeric_values':2,
                      'different_numeric_values':0,'not_in_nhl_game_boxscores':0}})
    calls=[]
    class Client:
        def __init__(self,**kwargs):pass
        def has_cookie_auth(self):return True
        def get_live_scoring_stats(self, day):return payload()
        def is_error_payload(self,p):return False
        def get_team_rosters(self,p):
            return {'period':p,'rosters':{
                '1':{'teamName':'A','rosterItems':[{'id':'p1','status':'ACTIVE','position':'C'}]},
                '2':{'teamName':'B','rosterItems':[{'id':'p2','status':'ACTIVE','position':'D'}]}}}
        def get_league_period_schedule(self):
            calls.append('calendar')
            return sample([row(8,'2026-11-16','2026-11-22')], [row(8,'2026-11-16','2026-11-22')])
    result=probe_weekly_credit(league='league1',season='2026',period=8,week_ending='2026-11-22',
                               client_factory=Client,archive_output=tmp_path)
    assert calls==['calendar']
    assert result['lineup_period_configuration']['roster_period_granularity']=='single_period'
    assert result['status']=='aggregate_equal_unverified_lineups'
    assert not result['historical_lineup_verified'] and not result['ledger_written']
