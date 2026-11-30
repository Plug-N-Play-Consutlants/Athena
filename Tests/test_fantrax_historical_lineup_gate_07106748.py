"""Period-roster context must never be mistaken for dated fantasy credit."""
from datetime import date, timedelta
from Tools.fantrax_weekly_credit_reconciliation import _historical_roster_context, _reconcile_weekly_payloads, probe_weekly_credit


def payload(points=1):
    return {'data': {'scorerMap': {'players':[{'scorer':{'scorerId':'p1','name':'Player One'}},{'scorer':{'scorerId':'p2','name':'Player Two'}}]}, 'statsPerTeam': {'allTeamsStats': {
        '1': {'ACTIVE': {'statsMap': {'p1': {'object1': points}}}},
        '2': {'ACTIVE': {'statsMap': {'p2': {'object1': 0}}}},
    }}}}


def roster(player_team='1', active=True):
    return {'verified':True,'status':'verified_period_rosters', 'period':8,
            'teams':[{'team_id':'1'}, {'team_id':'2'}],
            'records':[{'player_id':'p1','owner_team_id':player_team,'active_for_period':active},
                       {'player_id':'p2','owner_team_id':'2','active_for_period':True}]}


def week():
    return {(date(2026,11,16)+timedelta(days=i)).isoformat():payload() for i in range(7)}


def test_period_roster_agreement_does_not_certify_daily_lineup():
    r=_historical_roster_context(week(), roster(), period=8)
    assert r['status']=='period_snapshot_compared_context_only'
    assert r['same_team_active_in_snapshot']==14
    assert r['different_owner_in_snapshot']==0
    assert r['player_day_observations']==14
    assert not r['historical_lineup_verified'] and not r['credit_eligible']
    assert 'p1' not in str(r) and 'p2' not in str(r)


def test_roster_move_is_context_discrepancy_not_failed_week_score():
    r=_historical_roster_context(week(), roster(player_team='2'), period=8)
    assert r['different_owner_in_snapshot']==7
    assert not r['historical_lineup_verified']


def test_reserve_and_missing_player_not_assumed_active():
    r=_historical_roster_context(week(), roster(active=False), period=8)
    assert r['reserve_or_inactive_in_snapshot']==7
    snap=roster()
    snap['records']=snap['records'][1:]
    r=_historical_roster_context(week(),snap,period=8)
    assert r['not_in_period_snapshot']==7


def test_missing_wrong_period_duplicate_or_malformed_roster_fails_closed():
    for bad in (None, {'verified':False}, {**roster(), 'period':7},
                {**roster(), 'records':roster()['records']*2}):
        r=_historical_roster_context(week(),bad,period=8)
        assert r['status']!='period_snapshot_compared_context_only'
        assert not r['historical_lineup_verified']


def test_default_weekly_result_retains_no_authority_without_rosters():
    # Full-week aggregate can be demonstrated without roster evidence.
    from Tests.test_fantrax_weekly_credit_reconciliation_07106742 import snapshots
    b,a=snapshots([(1,10),(2,0)],[(1,17),(2,0)])
    days=week()
    result=_reconcile_weekly_payloads(days,start_date=min(days),end_date=max(days),
          cumulative_before=b,cumulative_after=a,period=8)
    assert result['status']=='aggregate_equal_unverified_lineups'
    assert result['historical_lineup_evidence']['status']=='period_roster_unavailable'
    assert not result['verified_period_credit'] and not result['ledger_written']


def test_authenticated_week_uses_validated_roster_without_promoting_credit(monkeypatch, tmp_path):
    from Athena.Investigation import standings_archive
    from Tools import fantrax_nhl_crosscheck
    from Tests.test_fantrax_weekly_credit_reconciliation_07106742 import snapshots
    b,a=snapshots([(1,10),(2,0)],[(1,17),(2,0)])
    monkeypatch.setattr(standings_archive, 'load_snapshot', lambda out, league, season, period: b if period==7 else a)
    monkeypatch.setattr(fantrax_nhl_crosscheck, 'crosscheck',lambda payload, date: {
        'status':'compared_unverified','nhl':{'status':'complete','scheduled_games':2},
        'comparison':{'active_entries':2,'matched_exact_unique_names':2,
                      'equal_numeric_values':2,'different_numeric_values':0,'not_in_nhl_game_boxscores':0}})
    calls=[]
    class Client:
        def __init__(self, **kwargs): pass
        def has_cookie_auth(self): return True
        def get_live_scoring_stats(self, day): return payload()
        def is_error_payload(self, data): return False
        def get_team_rosters(self, period):
            calls.append(period)
            return {'period':period,'rosters':{
                '1': {'teamName':'Alpha','rosterItems':[{'id':'p1','status':'ACTIVE','position':'C'}]},
                '2': {'teamName':'Beta','rosterItems':[{'id':'p2','status':'ACTIVE','position':'D'}]}}}
    report=probe_weekly_credit(league='league1',season='2026',period=8,
        week_ending='2026-11-22',client_factory=Client,archive_output=tmp_path)
    assert report['status']=='aggregate_equal_unverified_lineups'
    assert calls==[8]
    assert report['historical_lineup_evidence']['same_team_active_in_snapshot']==14
    assert not report['historical_lineup_verified'] and not report['ledger_written']


def test_failed_roster_acquisition_retains_verified_aggregate(monkeypatch,tmp_path):
    from Athena.Investigation import standings_archive
    from Tools import fantrax_nhl_crosscheck
    from Tests.test_fantrax_weekly_credit_reconciliation_07106742 import snapshots
    b,a=snapshots([(1,10),(2,0)],[(1,17),(2,0)])
    monkeypatch.setattr(standings_archive,'load_snapshot',lambda out,league,season,period: b if period==7 else a)
    monkeypatch.setattr(fantrax_nhl_crosscheck,'crosscheck',lambda payload,date:{
        'status':'compared_unverified','nhl':{'status':'complete','scheduled_games':2},
        'comparison':{'active_entries':2,'matched_exact_unique_names':2,
                      'equal_numeric_values':2,'different_numeric_values':0,'not_in_nhl_game_boxscores':0}})
    class Client:
        def __init__(self,**kwargs):pass
        def has_cookie_auth(self):return True
        def get_live_scoring_stats(self,day):return payload()
        def is_error_payload(self,data):return False
        def get_team_rosters(self,period):raise RuntimeError('no roster history')
    report=probe_weekly_credit(league='league1',season='2026',period=8,
        week_ending='2026-11-22',client_factory=Client,archive_output=tmp_path)
    assert report['status']=='aggregate_equal_unverified_lineups'
    assert report['historical_lineup_evidence']['status']=='period_roster_acquisition_unverified'
    assert not report['historical_lineup_verified'] and not report['ledger_written']
