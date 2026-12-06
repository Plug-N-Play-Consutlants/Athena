"""Historical player-credit evidence regression; all provider data is synthetic."""
from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
import json
from zoneinfo import ZoneInfo

import pytest

from Athena.Investigation.historical_player_credit import reconstruct_player_credit, summarize_player_credit
from Athena.Investigation.historical_roster_attribution import normalize_period_rosters, reconcile_period_points, roster_path
from Athena.Investigation.nhl_period_production import acquire_nhl_period_production, normalize_nhl_period_production
from Athena.Investigation.period_timeline import PeriodWindow, TradeTiming, league_reporting_calendar
from Athena.Investigation.standings_archive import compare_archived, save_snapshot
from Tools.fantrax_weekly_credit_reconciliation import _reconcile_weekly_payloads, _reconstruct_weekly_player_evidence

LEAGUE = 'testleague'
SEASON = '2026'
EASTERN = ZoneInfo('America/Toronto')


def days(period=8):
    first = date(2026, 11, 16) + timedelta(weeks=period - 8)
    return [(first + timedelta(days=i)).isoformat() for i in range(7)]


def bounds(period=8):
    ds = days(period)
    return {'status':'verified_boundary','boundary_kind':'points_based_roster_period',
            'league_id': LEAGUE, 'season': SEASON, 'period': period,
            'start':ds[0], 'end':ds[-1],
            'start_at':ds[0]+'T19:30:00-05:00',
            'end_at':(date.fromisoformat(ds[-1])+timedelta(days=1)).isoformat()+'T18:59:59-05:00',
            'league_reporting_policy':'JHLPAA_Monday_Sunday',
            'reporting_date_source':'commissioner_policy_and_provider_period_sequence'}


def fixtures(period=8, *, first_game=0):
    ds = days(period)
    schedule = {'gameWeek': [{'date':d, 'games':[]} for d in ds]}
    for index in (first_game, 6):
        # Games at 19:30 Eastern and 22:00 Eastern, both cross midnight UTC.
        gid = 100 + index
        stamp = datetime.fromisoformat(ds[index] + ('T19:30:00-05:00' if index == first_game else 'T22:00:00-05:00'))
        schedule['gameWeek'][index]['games'].append({'id':gid,'startTimeUTC':stamp.astimezone(timezone.utc).isoformat(),
                                                    'gameState':'OFF', 'gameType':2})
    rows = [{'gameId':100+first_game,'playerId':9001,'gameDate':ds[first_game],'goals':1,'assists':1,'points':2},
            {'gameId':106,'playerId':9001,'gameDate':ds[-1],'goals':0,'assists':1,'points':1},
            {'gameId':106,'playerId':9002,'gameDate':ds[-1],'goals':2,'assists':1,'points':3}]
    identity = [{'fantrax_player_id':f'player{i}','nhl_player_id':9000+i,'resolution_status':'resolved','canonical_player_name':f'Test Skater {i}'} for i in (1,2,3)]
    roster = normalize_period_rosters({'period':period,'rosters':{
        'team1':{'teamName':'Team One','rosterItems':[
            {'id':'player1' if period==8 else 'player2','status':'ACTIVE','position':'C'}]},
        'team2':{'teamName':'Team Two','rosterItems':[
            {'id':'player2' if period==8 else 'player1','status':'RESERVE' if period==8 else 'ACTIVE','position':'D'},
            {'id':'player3','status':'RESERVE','position':'D'}]}}},
        league_id=LEAGUE, season=SEASON, period=period, expected_teams=2)
    return {'total':len(rows),'data':rows}, schedule, identity, roster


def normalize(period=8, *, first_game=0, mutate=None):
    payload, schedule, identity, roster = fixtures(period, first_game=first_game)
    if mutate:
        mutate(payload, schedule, identity, roster)
    b=bounds(period)
    nhl = normalize_nhl_period_production(payload,[schedule],league_id=LEAGUE,season=SEASON,period=period,
             start_at=b['start_at'],end_at=b['end_at'],identity_rows=identity,roster_rows=roster['records'],
             reporting_dates=(b['start'],b['end']),historical_roster_verified=True)
    return roster,nhl


def standings(period=8, amounts=(3,0)):
    return {'league_id':LEAGUE,'season':SEASON,'period':period,'baseline_period':period-1,
            'comparison_kind':'period_delta','comparison_scope_verified':True,'status':'compared',
            'teams':[{'team_id':f'team{i}', 'period_points':p} for i,p in enumerate(amounts,1)]}


def lookup(result, pid):
    return next(row for row in result['records'] if row['player_id']==pid)


def observations(period=8, *, covered=None, rows=None):
    ds=days(period)
    if rows is None:
        rows=[{'date':ds[0], 'team_id':'team1','player_id':'player1','observed_points':'2','date_marker_observed':True},
              {'date':ds[-1], 'team_id':'team1','player_id':'player1','observed_points':'1'},
              {'date':ds[-1], 'team_id':'team2','player_id':'player3','observed_points':'0'}]
    return {'league_id':LEAGUE,'season':SEASON,'period':period,
            'reporting_dates':[ds[0],ds[-1]],'source':'fantrax_getLiveScoringStats_candidate_ACTIVE_object1',
            'covered_dates':ds if covered is None else covered,'records':rows}


def test_period8_lock_and_reporting_window_do_not_include_provider_end_monday():
    roster, nhl = normalize()
    assert nhl['reporting_dates']==['2026-11-16','2026-11-22']
    assert nhl['end_at'].startswith('2026-11-23')
    assert datetime.fromisoformat(nhl['lineup_activation']['lock_at']).astimezone(EASTERN).isoformat()=='2026-11-16T19:25:00-05:00'
    assert nhl['game_count']==2 and nhl['schedule_coverage']=='complete_reporting_week'
    assert nhl['records'][0]['game_records'][-1]['game_date']=='2026-11-22'
    assert nhl['records'][0]['game_records'][-1]['scheduled_start_at'].startswith('2026-11-23')
    assert not nhl['lineup_activation']['historical_lineup_verified']


def test_week_with_monday_off_uses_first_scheduled_game():
    _, nhl=normalize(first_game=1)
    assert datetime.fromisoformat(nhl['lineup_activation']['lock_at']).astimezone(EASTERN).isoformat()=='2026-11-17T19:25:00-05:00'


@pytest.mark.parametrize('mutation',[
    lambda p,s,i,r:s['gameWeek'].pop(4),
    lambda p,s,i,r:s['gameWeek'][0]['games'][0].update(gameState='FUT'),
    lambda p,s,i,r:s['gameWeek'][0]['games'].append(deepcopy(s['gameWeek'][0]['games'][0])),
    lambda p,s,i,r:p['data'][0].update(gameDate='2026-11-23'),
    lambda p,s,i,r:p.update(data=p['data'][1:],total=2),
    lambda p,s,i,r:i.append({'fantrax_player_id':'player1','nhl_player_id':9999,'resolution_status':'resolved'}),
    lambda p,s,i,r:p.update(total=999),
])
def test_incomplete_schedule_wrong_day_missing_game_and_ambiguous_identity_fail_closed(mutation):
    with pytest.raises(ValueError): normalize(mutate=mutation)


def test_equal_team_totals_do_not_certify_player_credit_and_reserve_is_candidate_only():
    roster,nhl=normalize()
    result=reconstruct_player_credit(roster,nhl,standings(),observations=observations())
    active=lookup(result,'player1'); reserve=lookup(result,'player2')
    assert active['official_nhl_points']==3 and active['snapshot_eligible_nhl_points_candidate']==3
    assert reserve['official_nhl_points']==3 and reserve['snapshot_eligible_nhl_points_candidate']==0
    assert active['calculated_eligible_points'] is None and active['actual_fantrax_credited_points'] is None
    assert not result['verified_period_credit'] and not result['ledger_written']
    assert result['team_reconciliation']['daily_candidate_equal_teams']==2
    summary=summarize_player_credit(result)
    assert summary['matching_nhl_date_values']==2
    assert summary['unmatched_nhl_date_observations']==1
    assert 'player1' not in json.dumps(summary) and 'team1' not in json.dumps(summary)
    legacy_audit=reconcile_period_points(roster,nhl,standings())
    assert legacy_audit['numeric_matched_teams']==2
    assert not legacy_audit['historical_player_credit_reconstruction']['verified_period_credit']


def test_missing_roster_keeps_independent_official_nhl_production():
    _,nhl=normalize()
    result=reconstruct_player_credit({},nhl,standings())
    assert result['status']=='partial_reconstruction'
    player=lookup(result,'player1')
    assert player['official_nhl_points']==3 and player['snapshot_owner_team_id'] is None
    assert player['snapshot_eligible_nhl_points_candidate'] is None


def test_period9_trade_activation_distinct_from_period8_approval():
    roster8,nhl8=normalize(8);roster9,nhl9=normalize(9)
    window8=PeriodWindow('8',datetime.fromisoformat(nhl8['lineup_activation']['first_scheduled_start']))
    window9=PeriodWindow('9',datetime.fromisoformat(nhl9['lineup_activation']['first_scheduled_start']))
    trade=TradeTiming(datetime.fromisoformat('2026-11-18T15:00:00-05:00'),'team1','team2',window8,window9).resolve()
    assert trade['scoring_team']=='team1' and trade['eligible_from']=='9'
    assert lookup(reconstruct_player_credit(roster8,nhl8,standings(8)),'player1')['snapshot_owner_team_id']=='team1'
    assert lookup(reconstruct_player_credit(roster9,nhl9,standings(9,(3,3))),'player1')['snapshot_owner_team_id']=='team2'
    assert not reconstruct_player_credit(roster9,nhl9,standings(9,(3,3)))['verified_period_credit']
    assert reconstruct_player_credit(roster8,nhl9,standings(9,(3,3)))['historical_roster_status']=='unverified'


def test_mismatch_owner_and_value_are_distinct_exceptions():
    roster,nhl=normalize()
    observed=observations(rows=[{'date':days()[0],'player_id':'player1','team_id':'team2','observed_points':9}])
    player=lookup(reconstruct_player_credit(roster,nhl,standings(),observations=observed),'player1')
    assert set(player['reconciliation_exceptions'])=={'observed_owner_differs_from_period_snapshot','observed_value_differs_from_nhl_game_date'}
    assert player['actual_fantrax_credited_points'] is None


@pytest.mark.parametrize('mutation',[
    lambda o:o.update(period=9),
    lambda o:o['records'].append(deepcopy(o['records'][0])),
    lambda o:o['records'][0].update(observed_points='NaN'),
    lambda o:o['records'][0].update(date='2026-11-23'),
])
def test_wrong_period_duplicate_or_invalid_daily_candidate_is_not_accepted(mutation):
    roster,nhl=normalize(); o=observations();mutation(o)
    r=reconstruct_player_credit(roster,nhl,standings(),observations=o)
    assert r['observation_status'] in ('unverified_observation_scope','invalid_or_conflicting_observations')
    assert not any(x['fantrax_active_observations'] for x in r['records'])


def test_corrupted_nhl_game_aggregate_is_not_used():
    roster,nhl=normalize();nhl['records'][0]['game_records'][0]['points']=100
    result=reconstruct_player_credit(roster,nhl,standings())
    assert result['status']=='invalid_nhl_evidence' and not result['records']


def test_missing_date_is_partial_and_not_zero():
    roster,nhl=normalize();o=observations(covered=days()[:-1],rows=[observations()['records'][0]])
    r=reconstruct_player_credit(roster,nhl,standings(),observations=o)
    assert r['observation_status']=='partial_dates_observed_not_credit_verified'
    assert r['team_reconciliation']['daily_candidate_teams_compared']==0
    assert lookup(r,'player1')['actual_fantrax_credited_points'] is None


def test_wrong_scope_standings_not_comparable():
    roster,nhl=normalize();c=standings();c['season']='2025'
    assert reconstruct_player_credit(roster,nhl,c)['team_credit_status']=='unavailable_or_incomplete'


def test_nhl_acquisition_exact_monday_sunday_and_cache_revision(tmp_path):
    payload,schedule,identity,roster=fixtures();(tmp_path/'player_identity_map.json').write_text(json.dumps(identity))
    class Client:
        queries=[]; schedules=[]
        def get_stats(self,endpoint,params):
            self.queries.append(params);return payload
        def get_web(self,endpoint):
            self.schedules.append(endpoint);return schedule
    args=dict(league_id=LEAGUE,season=SEASON,period=8,boundary=bounds(),period_rosters=roster,
              client_factory=Client,output_dir=tmp_path,clock=datetime(2026,11,25,tzinfo=timezone.utc))
    result=acquire_nhl_period_production(**args)
    assert result['verified'],result
    assert 'gameDate>="2026-11-16"' in Client.queries[0]['cayenneExp']
    assert 'gameDate<="2026-11-22"' in Client.queries[0]['cayenneExp']
    assert Client.schedules==['schedule/2026-11-16']
    assert acquire_nhl_period_production(**args)['cached']
    path=tmp_path/'PeriodPlayerProduction'/LEAGUE/SEASON/'period_008.json'
    old=json.loads(path.read_text());old.pop('game_evidence_contract');path.write_text(json.dumps(old))
    assert acquire_nhl_period_production(**args)['verified'] and len(Client.queries)==2


def test_archive_comparison_scope_and_weekly_probe_do_not_expose_private_rows(tmp_path):
    roster,nhl=normalize();ds=days()
    def archive(p,points):
        return {'league_id':LEAGUE,'season':SEASON,'period':p,'source':'fixture','complete':True,
                'timeframe':'FROM_SEASON_START','teams':[{'team_id':'team1','rank':1,'points':points},
                                                        {'team_id':'team2','rank':2,'points':0}]}
    before,after=archive(7,0),archive(8,3)
    save_snapshot(tmp_path,before);save_snapshot(tmp_path,after)
    comparison=compare_archived(tmp_path,LEAGUE,SEASON,8)
    assert comparison['comparison_scope_verified'] and comparison['comparison_kind']=='period_delta'
    p=roster_path(tmp_path,LEAGUE,SEASON,8);p.parent.mkdir(parents=True);p.write_text(json.dumps(roster))
    p=tmp_path/'PeriodPlayerProduction'/LEAGUE/SEASON/'period_008.json';p.parent.mkdir(parents=True);p.write_text(json.dumps(nhl))
    payloads={}; checks={}
    for i,day in enumerate(ds):
        is_game=i in (0,6)
        a={'player1':{'object1':2 if i==0 else 1}} if is_game else {}
        b={'player3':{'object1':0}} if is_game else {}
        payloads[day]={'data':{'date':day,'scorerMap':{'a':{'scorer':{'scorerId':'player1'}},'b':{'scorer':{'scorerId':'player3'}}},
                            'statsPerTeam':{'allTeamsStats':{'team1':{'ACTIVE':{'statsMap':a}},'team2':{'ACTIVE':{'statsMap':b}}}}}}
        checks[day]=({'status':'compared_unverified','nhl':{'status':'complete','scheduled_games':1},
                      'comparison':{'active_entries':2,'matched_exact_unique_names':2,'equal_numeric_values':2,
                                    'different_numeric_values':0,'not_in_nhl_game_boxscores':0}}
                     if is_game else {'status':'verified_zero_game_day','nhl':{'status':'complete','scheduled_games':0}})
    report=_reconcile_weekly_payloads(payloads,start_date=ds[0],end_date=ds[-1],cumulative_before=before,cumulative_after=after,nhl_crosschecks=checks)
    assert report['status']=='aggregate_equal_unverified_lineups'
    diagnostic=_reconstruct_weekly_player_evidence(payloads,report,league=LEAGUE,season=SEASON,period=8,
                                                   archive_output=tmp_path,archives={7:before,8:after})
    assert diagnostic['observed_dates']==7 and diagnostic['date_observations']==4
    assert diagnostic['team_reconciliation']['daily_candidate_equal_teams']==2
    assert not diagnostic['credit_eligible'] and not diagnostic['ledger_written']
    assert 'player1' not in json.dumps(diagnostic) and 'team1' not in json.dumps(diagnostic)
    assert report['daily_evidence'][4]['nhl_ga_crosscheck']=='verified_zero_game_day'


def test_metadata_aligned():
    from Core.version import ATHENA_VERSION, ATHENA_BUILD, SCOUT_VERSION, RELEASE_NAME, RELEASE_HOTFIX
    assert ATHENA_VERSION==ATHENA_BUILD=='0.7.10.67.60'
    assert SCOUT_VERSION=='v'+ATHENA_VERSION and RELEASE_HOTFIX=='60'
    assert RELEASE_NAME=='Historical Player-Credit Reconstruction'
