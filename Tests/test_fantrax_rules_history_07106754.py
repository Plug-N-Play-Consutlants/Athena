from types import SimpleNamespace
from pathlib import Path
import sys
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path: sys.path.insert(0, str(ROOT))
from Tools.fantrax_rules_history_discovery import discover, inspect_rules_html, inspect_transactions
from Tools.fantrax_game_effective_roster_timeline import inspect_game_start_roster_periods

def games(*starts):
    return {"games":[{"id":2026020331+i,"gameDate":"2026-11-16","startTimeUTC":stamp} for i,stamp in enumerate(starts)]}

HTML='<h2>League Rules Summary</h2><li>Lineup Change System: Managers enter lineup changes</li><li>Lineup changes are executed: Daily</li><li>Lineups will become locked 0:05 (hours:minutes) before scheduled start-time of game</li>'

def test_rules_current_only_and_no_raw_export():
    r=inspect_rules_html(HTML+'<script>secret token</script><li>private name</li>')
    assert r['fields']['lock_offset']['value']=='0:05'
    assert r['fields']['lineup_execution']['value']=='Daily'
    assert not r['rule_policy_verified'] and 'secret' not in repr(r) and 'private name' not in repr(r)
    assert inspect_rules_html('<script>'+HTML+'</script>')['status']=='rules_content_unavailable'
    assert inspect_rules_html(HTML+'<li>Lineup changes are executed: Weekly every Monday</li>')['fields']['lineup_execution']['status']=='ambiguous'


def test_dates_are_not_effective_times():
    r=inspect_transactions({'table':{'rows':[{'date':'2026-11-16','private':'secret'},{'date':'2026-11-16T19:30:00-05:00','effectiveDate':'2026-11-17'}]}})
    assert r['display_date_granularity']=={'date':1,'timestamp':1}
    assert r['candidate_field_counts']['effectiveDate']==1
    assert not r['effective_time_verified'] and 'secret' not in repr(r)
    try:
        inspect_transactions({'pageError':{'code':'NOT_LOGGED_IN'}})
    except PermissionError:
        pass
    else:
        raise AssertionError('Authentication failure accepted')

class Client:
    def __init__(self,**kwargs): pass
    def has_cookie_auth(self): return True
    def get_response(self,url,include_league_id): return SimpleNamespace(url=url,text=HTML)
    def get_league_period_schedule(self): return {'rosterPeriods':[
        {'number':7,'startDate':'2026-11-09T20:00:00-0500','endDate':'2026-11-16T19:29:59-0500'},
        {'number':8,'startDate':'2026-11-16T19:30:00-0500','endDate':'2026-11-23T18:59:59-0500'}]}
    def get_transactions(self,view):
        if view=='TRADE': raise RuntimeError('secret cookie')
        return {'table':{'rows':[{'date':'2026-11-16'}]}}
    def get_team_rosters(self,n):
        return {'period':n,'rosters':{'team1':{'teamName':'private team','rosterItems':[{'id':'player1','status':'ACTIVE' if n==7 else 'RESERVE','position':'C'}]}}}


def run(factory=Client):
    return discover(league='league1',season='2026',period=8,week_ending='2026-11-22',client_factory=factory,scoreboard_fetch=lambda c:inspect_game_start_roster_periods(c,{'2026-11-16':games('2026-11-17T00:30:00Z')},split_dates=['2026-11-16']))


def test_partial_failure_continues_and_never_certifies():
    r=run(); s=r['stages']
    assert r['status']=='partial_discovery_unverified'
    assert s['roster_comparison']['comparisons'][0]['assignment_changes']==1
    assert s['lock_boundary']['game_start_exact_roster_boundary_count']==1
    assert s['lineup_change_history']['status']=='request_contract_unverified'
    assert s['transactions_trade']['exception_type']=='RuntimeError'
    assert not any(r[k] for k in ('ledger_written','credit_eligible','verified_period_credit','historical_lineup_verified'))
    assert not any(k in repr(r) for k in ('secret cookie','private team','player1'))


def test_wrong_returned_period_rejected():
    class Wrong(Client):
        def get_team_rosters(self,n): return super().get_team_rosters(8)
    r=run(Wrong)
    assert r['stages']['roster_7']['status']=='acquisition_failed'
    assert not r['stages']['roster_comparison']['comparisons']


def test_auth_failure_blocks_requests():
    class NoAuth(Client):
        def has_cookie_auth(self): return False
    r=run(NoAuth)
    assert r['status']=='authentication_or_configuration_unavailable' and not r['stages']


def test_legacy_rules_route_fallback_and_league_identity():
    class Legacy(Client):
        def get_response(self,url,include_league_id,params=None):
            if params is None: return SimpleNamespace(url=url,text='Please enable JavaScript to continue using Fantrax.')
            assert params=={'leagueId':'league1'}
            return SimpleNamespace(url=url+'?leagueId=league1',text=HTML+'<li>League ID: league1</li>')
    rules=run(Legacy)['stages']['rules_page']
    assert rules['source_route']=='legacy' and rules['body_league_identity_confirmed']
    assert rules['attempts'][0]['status']=='javascript_shell_only'
    assert inspect_rules_html(HTML+'<li>League ID: different</li>',expected_league='league1')['status']=='league_identity_mismatch'


if __name__ == "__main__":
    checks = [fn for name,fn in list(globals().items()) if name.startswith("test_") and callable(fn)]
    for check in checks:
        check()
        print("[PASS]", check.__name__)
    print(f"PASS: {len(checks)} discovery checks")
