"""Bounded read-only rules/history discovery; no canonical writes or raw exports."""
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from html.parser import HTMLParser
import re
from urllib.parse import urlparse, parse_qs

from Core.version import ATHENA_VERSION
from Providers.Fantrax.auth.auth_validator import FantraxAuthValidator
from Providers.Fantrax.build.transaction_master import _records, _date_from_row
from Tools.fantrax_lineup_period_schedule import inspect_lineup_period_schedule, _boundary
from Tools.fantrax_lineup_lock_evidence import inspect_lineup_lock_evidence
from Athena.Investigation.historical_roster_attribution import normalize_period_rosters

RULES = {
    'lineup_change_system': r'Lineup Change System:\s*(Managers enter lineup changes|Commissioner enters lineup changes|Lineup changes are not allowed)',
    'lineup_execution': r'Lineup changes are executed:\s*(Daily|Weekly every (?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday)|Weekly)',
    'trade_system': r'Trade System:\s*(Managers propose their own trades|Commissioner enters trades)',
    'trade_voting': r'Trade Voting System:\s*(Managers|Commissioner|None)',
    'trade_vote_days': r'Days to Vote:\s*(\d{1,3})\b',
    'waiver_enabled': r'Use Waiver Wire process:\s*(Yes|No)',
    'waiver_processing': r'Waiver Wire players are processed:\s*(After a selected # of Days|Daily|Weekly)',
    'waiver_days': r'# of days players remain on waivers for:\s*(\d{1,3})\b',
    'max_active': r'Maximum Active Players:\s*(\d{1,3})\b',
    'max_reserve': r'Maximum Reserve Players:\s*(\d{1,3})\b',
    'max_injured_reserve': r'Maximum Injury Reserve Players:\s*(\d{1,3}|Not Used)\b',
    'correction_window_days': r'Official corrections will be applied to your league if they come in within (\d{1,3}) days',
    'lock_offset': r'Lineups will become locked\s*(\d{1,2}:[0-5]\d)\s*\(hours:minutes\) before scheduled start-time of game',
}

class _VisibleText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True); self.parts=[]; self.hidden=0
    def handle_starttag(self, tag, attrs):
        if tag in ('script','style','template'): self.hidden+=1
        if tag in ('li','p','div','br','h1','h2','h3','h4','h5','h6'): self.parts.append('\n')
    def handle_endtag(self, tag):
        if tag in ('script','style','template'): self.hidden=max(0,self.hidden-1)
        if tag in ('li','p','div'): self.parts.append('\n')
    def handle_data(self, data):
        if not self.hidden: self.parts.append(data)


def inspect_rules_html(html, *, expected_league=None):
    result={'status':'rules_content_unavailable','fields':{},'rule_policy_verified':False}
    if not isinstance(html,str) or len(html)>2_000_000: return result
    parser=_VisibleText(); parser.feed(html)
    visible=' '.join(''.join(parser.parts).split())
    if 'League Rules Summary' not in visible:
        if 'Please enable JavaScript' in visible: result['status']='javascript_shell_only'
        return result
    ids=set(re.findall(r'League ID:\s*([A-Za-z0-9]+)',visible))
    if expected_league is not None and ids and ids!={str(expected_league)}:
        return dict(result,status='league_identity_mismatch')
    result['body_league_identity_confirmed']=bool(expected_league is not None and ids=={str(expected_league)})
    for key, pattern in RULES.items():
        matches=set(re.findall(pattern,visible,re.I))
        result['fields'][key]={'status':'observed_current_rule_candidate' if len(matches)==1 else 'ambiguous' if matches else 'not_exposed',
                               'value':next(iter(matches)) if len(matches)==1 else None}
    result['status']='current_rules_candidates_observed' if any(x['value'] for x in result['fields'].values()) else 'rules_heading_only'
    return result


def _validate(payload):
    FantraxAuthValidator().raise_for_auth_failure(payload)
    if isinstance(payload,dict) and (payload.get('error') or payload.get('pageError')): raise ValueError('provider_error')
    if not isinstance(payload,(dict,list)): raise ValueError('unexpected_payload')
    return payload


def _time_kind(value):
    if not value: return 'missing'
    parsed=_boundary(value)
    if parsed: return parsed[1]
    # Existing transaction display dates may be US formatted; do not assign a zone.
    if re.fullmatch(r'\d{1,2}/\d{1,2}/\d{2,4}', str(value)): return 'date_only'
    return 'unclassified_display_value'


def inspect_transactions(payload):
    _validate(payload)
    rows=_records(payload)
    fields=('timestamp','date','createdDate','transactionDate','submittedDate','acceptedDate','approvedDate','processedDate','effectiveDate','effectiveTime','effectiveTimestamp','period','week')
    counts={field:sum(field in row for row in rows) for field in fields}
    return {'status':'rows_observed' if rows else 'empty_or_unrecognized_rows','row_count':len(rows),
            'candidate_field_counts':counts,'display_date_granularity':dict(Counter(_time_kind(_date_from_row(row)) for row in rows)),
            'coverage':'unverified_single_page','effective_time_verified':False}


def discover(*, league, season, period, week_ending, client_factory=None, scoreboard_fetch=None):
    end=date.fromisoformat(week_ending); start=end-timedelta(days=6)
    if not re.fullmatch(r'[A-Za-z0-9]+',str(league or '')) or not re.fullmatch(r'\d{4}',str(season)) or type(period) is not int or not 1<=period<=99: raise ValueError('invalid_context')
    report={'schema':'athena.fantrax_rules_history_discovery.v1','build':ATHENA_VERSION,'acquired_at':datetime.now(timezone.utc).isoformat(),
            'requested_season':str(season),'requested_period':period,'start_date':start.isoformat(),'end_date':end.isoformat(),
            'status':'discovery_complete_unverified','stages':{},'historical_lineup_verified':False,'verified_period_credit':False,'credit_eligible':False,'ledger_written':False}
    stages=report['stages']
    if client_factory is None:
        from Providers.Fantrax.fantrax_client import FantraxClient
        client_factory=FantraxClient
    def run(name, fn):
        try: stages[name]=fn()
        except Exception as exc: stages[name]={'status':'acquisition_failed','exception_type':type(exc).__name__}
        return stages[name]
    try:
        client=client_factory(league_id=league,season=season)
        if not client.has_cookie_auth(): raise PermissionError()
    except Exception as exc:
        report.update(status='authentication_or_configuration_unavailable',exception_type=type(exc).__name__); return report
    def rules():
        attempts=[]
        for route in ('modern','legacy'):
            try:
                if route=='modern':
                    path=f'/fantasy/league/{league}/rules'
                    response=client.get_response('https://www.fantrax.com'+path,include_league_id=False)
                else:
                    path='/newui/fantasy/leagueRulesSummary.go'
                    response=client.get_response('https://www.fantrax.com'+path,params={'leagueId':league},include_league_id=False)
                u=urlparse(response.url)
                modern_match=u.path.rstrip('/')==f'/fantasy/league/{league}/rules'
                legacy_match=u.path==path and route=='legacy' and parse_qs(u.query).get('leagueId')==[str(league)]
                if u.scheme!='https' or u.hostname!='www.fantrax.com' or not (modern_match or legacy_match):
                    candidate={'status':'unexpected_redirect'}
                else:
                    candidate=inspect_rules_html(response.text,expected_league=league)
                attempts.append({'route':route,'status':candidate['status']})
                if candidate['status']=='current_rules_candidates_observed':
                    return dict(candidate,source_route=route,attempts=attempts)
            except Exception as exc:
                attempts.append({'route':route,'status':'acquisition_failed','exception_type':type(exc).__name__})
        return {'status':'rules_content_unavailable','attempts':attempts,'rule_policy_verified':False}
    run('rules_page',rules)
    raw=None
    def calendar():
        nonlocal raw
        raw=_validate(client.get_league_period_schedule())
        return inspect_lineup_period_schedule(raw,start_date=start.isoformat(),end_date=end.isoformat(),expected_scoring_period=period)
    cal=run('calendar',calendar)
    for view in ('CLAIM_DROP','TRADE'):
        run('transactions_'+view.lower(),lambda view=view:inspect_transactions(client.get_transactions(view=view)))
    # Lineup-history UI is documented; no verified fxpa selector or request contract.
    stages['lineup_change_history']={'status':'request_contract_unverified','required':'Capture read-only Transaction History > Lineup Change request and response schema; no speculative call sent.'}
    stages['team_roster_info_candidate']={'status':'request_contract_unverified','required':'Independent method/parameter evidence; existing getTeamRosters used instead.'}
    snapshots={}
    if cal.get('status')=='calendar_mapped_not_lineup_certified':
        periods=sorted({r['number'] for r in cal['roster_schedule']['intersecting_periods']})
        def snapshot(n):
            p=_validate(client.get_team_rosters(n))
            norm=normalize_period_rosters(p,league_id=league,season=season,period=n)
            snapshots[n]={r['player_id']:(r['owner_team_id'],r['roster_status'],r['position']) for r in norm['records']}
            return {'status':'period_snapshot_observed','requested_period':n,'team_count':norm['team_count'],'player_count':norm['player_count'],'active_count':norm['active_count'],'team_coverage_verified':False}
        for n in periods[:8]: run('roster_'+str(n),lambda n=n:snapshot(n))
        comparisons=[]
        for a,b in zip(periods,periods[1:]):
            if a not in snapshots or b not in snapshots: continue
            x,y=snapshots[a],snapshots[b]; common=x.keys() & y.keys()
            comparisons.append({'from_period':a,'to_period':b,'ownership_changes':sum(x[k][0]!=y[k][0] for k in common),'assignment_changes':sum(x[k][1:]!=y[k][1:] for k in common),'added':len(y.keys()-x.keys()),'removed':len(x.keys()-y.keys()),'identical':x==y})
        stages['roster_comparison']={'status':'context_only','comparisons':comparisons,'request_cap':8,'omitted_period_count':max(0,len(periods)-8)}
        from Tools.fantrax_game_effective_roster_timeline import acquire_split_date_scoreboards
        timeline=run('boundary_timeline',lambda: (scoreboard_fetch or acquire_split_date_scoreboards)(cal))
        stages['lock_boundary']=inspect_lineup_lock_evidence(raw,cal,timeline)
    else:
        stages['roster_comparison']={'status':'calendar_unavailable'}
        stages['boundary_timeline']={'status':'calendar_unavailable'}
    report['capabilities']={
        'current_rule_candidates':{'source':'rules_page','status':stages['rules_page']['status'],'historical_coverage':'not_verified'},
        'scoring_and_roster_calendar':{'source':'calendar','status':cal['status']},
        'transaction_display_dates':{'source':'transactions_claim_drop / transactions_trade','status':'inspect_stage_counts','coverage':'unverified'},
        'transaction_effective_time':{'status':'unverified'},'league_timezone':{'status':'unverified'},
        'historical_ownership_and_assignment':{'source':'getTeamRosters','status':'period_context_only' if snapshots else 'unavailable'},
        'historical_game_lock_eligibility':{'status':'unverified'},'individual_credited_points':{'status':'not_certified'},
        'aggregate_credited_points':{'source':'existing weekly reconciliation','status':'not_retested_by_discovery'}}
    if any(x.get('status')=='acquisition_failed' for x in stages.values()): report['status']='partial_discovery_unverified'
    return report
