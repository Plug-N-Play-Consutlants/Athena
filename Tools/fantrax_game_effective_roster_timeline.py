"""Read-only scheduled NHL game -> Fantrax roster-period timeline.

This maps *scheduled* starts, not the actual lineup-lock instant.  It must
never set a historical-lineup/credit verification or ledger flag.
"""
from __future__ import annotations

from datetime import datetime, timezone

from Tools.fantrax_lineup_period_schedule import _boundary


def _utc_start(value):
    if not isinstance(value, str):
        return None
    parsed = _boundary(value)
    if not parsed or parsed[1] != 'timestamp':
        return None
    return parsed[0].astimezone(timezone.utc)


def inspect_game_start_roster_periods(calendar, scoreboards, *, split_dates):
    """Map NHL game scheduled starts to source-verified roster intervals.

    Returns bounded game-level observations; missing or repeated identities,
    timestamps, or roster intervals fail closed. No inferred scoring/lock rule.
    """
    out = {'schema':'athena.fantrax_game_start_roster_timeline.v1',
           'status':'not_verified', 'source':'NHL_score.games.startTimeUTC_and_Fantrax_rosterPeriods',
           'time_semantics':'scheduled_start_not_lineup_lock',
           'historical_lineup_verified':False,'game_effective_eligibility_verified':False,
           'credit_eligible':False,'ledger_written':False,'days':[],
           'games_mapped':0,'games_unmapped':0,'periods_observed':[]}
    roster = calendar.get('roster_schedule') if isinstance(calendar, dict) else None
    if not isinstance(roster,dict) or roster.get('status')!='mapped' or roster.get('boundary_kind')!='timestamp':
        return dict(out, status='roster_calendar_unavailable')
    intervals=[]
    for row in roster.get('intersecting_periods',[]):
        if not isinstance(row,dict) or type(row.get('number')) is not int:
            return dict(out,status='roster_boundary_invalid')
        a,b=_utc_start(row.get('startDate')),_utc_start(row.get('endDate'))
        if a is None or b is None or a>b:
            return dict(out,status='roster_boundary_invalid')
        intervals.append((a,b,row['number']))
    if not intervals:
        return dict(out,status='roster_boundary_invalid')
    if not isinstance(split_dates,(tuple,list)) or any(not isinstance(d,str) for d in split_dates):
        return dict(out,status='requested_dates_invalid')
    if not isinstance(scoreboards,dict):
        return dict(out,status='scoreboard_unavailable')
    seen_games=set()
    observed=set()
    failures=0
    for day in sorted(set(split_dates)):
        scoreboard=scoreboards.get(day)
        games=scoreboard.get('games') if isinstance(scoreboard,dict) else None
        if not isinstance(games,list) or len(games)>18:
            out['days'].append({'date':day,'status':'scoreboard_unavailable'})
            failures+=1
            continue
        day_games=[]
        for game in games:
            if not isinstance(game,dict) or type(game.get('id')) is not int or game.get('gameDate')!=day or game['id'] in seen_games:
                day_games.append({'status':'invalid_game_identity'})
                failures+=1
                continue
            game_id=game['id']
            seen_games.add(game_id)
            start=_utc_start(game.get('startTimeUTC'))
            if start is None:
                day_games.append({'game_id':game_id,'status':'start_time_unavailable'})
                failures+=1
                continue
            candidates=[num for a,b,num in intervals if a<=start<=b]
            if len(candidates)!=1:
                day_games.append({'game_id':game_id,'scheduled_start_utc':start.isoformat(),
                                  'status':'period_unresolved' if not candidates else 'period_ambiguous'})
                failures+=1
            else:
                observed.add(candidates[0])
                day_games.append({'game_id':game_id,'scheduled_start_utc':start.isoformat(),
                                  'roster_period_at_scheduled_start':candidates[0],
                                  'status':'scheduled_start_mapped'})
                out['games_mapped']+=1
        out['days'].append({'date':day,'status':'mapped' if all(g['status']=='scheduled_start_mapped' for g in day_games) else 'incomplete',
                            'scheduled_games':len(games),'games':day_games})
    out['games_unmapped']=failures
    out['periods_observed']=sorted(observed)
    out['status']='scheduled_starts_mapped_not_lock_certified' if not failures else 'scheduled_start_mapping_incomplete'
    return out


def acquire_split_date_scoreboards(calendar, *, get=None):
    """Fetch only split-date official NHL scoreboards. No authenticated data."""
    from Tools.fantrax_nhl_crosscheck import _get_json
    if get is None:
        import requests
        get=requests.get
    rows=calendar.get('roster_schedule',{}).get('date_periods',[]) if isinstance(calendar,dict) else []
    split_dates=[r['date'] for r in rows if isinstance(r,dict) and r.get('split_boundary_day') and isinstance(r.get('date'),str)]
    if not split_dates:
        return inspect_game_start_roster_periods(calendar,{},split_dates=[])
    fetched={}
    for day in split_dates:
        try:
            fetched[day]=_get_json(f'https://api-web.nhle.com/v1/score/{day}',get)
        except Exception:
            fetched[day]=None
    return inspect_game_start_roster_periods(calendar,fetched,split_dates=split_dates)
