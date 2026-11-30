from Tools.fantrax_game_effective_roster_timeline import inspect_game_start_roster_periods, acquire_split_date_scoreboards
from Tools.fantrax_lineup_period_schedule import inspect_lineup_period_schedule


def calendar():
    return inspect_lineup_period_schedule({'rosterPeriods':[
        {'number':7,'startDate':'2026-11-09T20:00:00.0-0500','endDate':'2026-11-16T19:29:59.0-0500'},
        {'number':8,'startDate':'2026-11-16T19:30:00.0-0500','endDate':'2026-11-23T18:59:59.0-0500'}]},
        start_date='2026-11-16',end_date='2026-11-22',expected_scoring_period=8)


def games(*starts):
    return {'games':[{'id':2026020001+i,'gameDate':'2026-11-16','startTimeUTC':s} for i,s in enumerate(starts)]}


def test_source_game_starts_bracket_1930_est_boundary():
    report=inspect_game_start_roster_periods(calendar(),{'2026-11-16':games('2026-11-17T00:00:00Z','2026-11-17T01:00:00Z')},split_dates=['2026-11-16'])
    assert report['status']=='scheduled_starts_mapped_not_lock_certified'
    assert [r['roster_period_at_scheduled_start'] for r in report['days'][0]['games']]==[7,8]
    assert report['periods_observed']==[7,8]
    assert report['games_mapped']==2
    assert report['historical_lineup_verified'] is False
    assert report['credit_eligible'] is False
    assert report['ledger_written'] is False


def test_bad_or_missing_start_blocks_without_period_guess():
    for value in (None,'2026-11-16T19:30:00','nonsense'):
        report=inspect_game_start_roster_periods(calendar(),{'2026-11-16':games(value)},split_dates=['2026-11-16'])
        assert report['status']=='scheduled_start_mapping_incomplete'
        assert report['games_unmapped']==1
        assert 'roster_period_at_scheduled_start' not in report['days'][0]['games'][0]


def test_out_of_calendar_start_blocks():
    report=inspect_game_start_roster_periods(calendar(),{'2026-11-16':games('2026-11-24T01:00:00Z')},split_dates=['2026-11-16'])
    assert report['days'][0]['games'][0]['status']=='period_unresolved'


def test_duplicated_game_ids_block():
    pl=games('2026-11-17T00:00:00Z','2026-11-17T01:00:00Z')
    pl['games'][1]['id']=pl['games'][0]['id']
    r=inspect_game_start_roster_periods(calendar(),{'2026-11-16':pl},split_dates=['2026-11-16'])
    assert r['games_unmapped']==1
    assert r['days'][0]['games'][1]['status']=='invalid_game_identity'


def test_real_fetch_route_injected_and_bounded():
    seen=[]
    class Response:
        def raise_for_status(self): pass
        def json(self):return games('2026-11-17T00:00:00Z')
    def get(url,timeout):
        seen.append((url,timeout))
        return Response()
    result=acquire_split_date_scoreboards(calendar(),get=get)
    assert len(seen)==1
    assert seen[0][0]=='https://api-web.nhle.com/v1/score/2026-11-16'
    assert result['games_mapped']==1
    assert result['historical_lineup_verified'] is False


def test_empty_offday_maps_without_lineup_certification():
    r=inspect_game_start_roster_periods(calendar(),{'2026-11-16':{'games':[]}},split_dates=['2026-11-16'])
    assert r['status']=='scheduled_starts_mapped_not_lock_certified'
    assert r['games_mapped']==0
    assert not r['historical_lineup_verified']


def test_malformed_schedule_does_not_claim_coverage():
    r=inspect_game_start_roster_periods({'roster_schedule':{'status':'schedule_missing_or_invalid'}},{},split_dates=['2026-11-16'])
    assert r['status']=='roster_calendar_unavailable'


def test_weekly_split_day_fetches_two_roster_snapshots_without_certification(monkeypatch,tmp_path):
    from Athena.Investigation import standings_archive
    from Tools import fantrax_nhl_crosscheck
    from Tools import fantrax_game_effective_roster_timeline as timeline
    from Tools.fantrax_weekly_credit_reconciliation import probe_weekly_credit
    from Tests.test_fantrax_historical_lineup_gate_07106748 import payload
    from Tests.test_fantrax_weekly_credit_reconciliation_07106742 import snapshots
    before,after=snapshots([(1,10),(2,0)],[(1,17),(2,0)])
    monkeypatch.setattr(standings_archive,'load_snapshot',lambda out,league,season,p: before if p==7 else after)
    monkeypatch.setattr(fantrax_nhl_crosscheck,'crosscheck',lambda pl,d:{
        'status':'compared_unverified','nhl':{'status':'complete','scheduled_games':2},
        'comparison':{'active_entries':2,'matched_exact_unique_names':2,'equal_numeric_values':2,
                      'different_numeric_values':0,'not_in_nhl_game_boxscores':0}})
    monkeypatch.setattr(timeline,'acquire_split_date_scoreboards',lambda c:
        inspect_game_start_roster_periods(c,{'2026-11-16':games('2026-11-17T00:00:00Z','2026-11-17T01:00:00Z')},split_dates=['2026-11-16']))
    roster_calls=[]
    class Client:
        def __init__(self,**kwargs):pass
        def has_cookie_auth(self):return True
        def get_live_scoring_stats(self,day):return payload()
        def is_error_payload(self,pl):return False
        def get_team_rosters(self,period):
            roster_calls.append(period)
            return {'period':period,'rosters':{
                '1':{'teamName':'A','rosterItems':[{'id':'p1','status':'ACTIVE','position':'C'}]},
                '2':{'teamName':'B','rosterItems':[{'id':'p2','status':'ACTIVE','position':'D'}]}}}
        def get_league_period_schedule(self):
            return {'rosterPeriods':[
                {'number':7,'startDate':'2026-11-09T20:00:00.0-0500','endDate':'2026-11-16T19:29:59.0-0500'},
                {'number':8,'startDate':'2026-11-16T19:30:00.0-0500','endDate':'2026-11-23T18:59:59.0-0500'}]}
    report=probe_weekly_credit(league='league1',season='2026',period=8,
        week_ending='2026-11-22',client_factory=Client,archive_output=tmp_path)
    assert report['official_comparison']['teams_equal']==2
    assert roster_calls==[7,8]
    assert report['game_start_roster_timeline']['periods_observed']==[7,8]
    ctx=report['split_day_roster_snapshot_context']
    assert [x['roster_period'] for x in ctx['snapshots']]==[7,8]
    assert all(x['comparison']['same_team_active_in_snapshot']==2 for x in ctx['snapshots'])
    assert report['historical_lineup_evidence']['reason']=='split_boundary_requires_game_effective_time'
    assert not report['historical_lineup_verified'] and not ctx['credit_eligible']
    assert not report['ledger_written']
