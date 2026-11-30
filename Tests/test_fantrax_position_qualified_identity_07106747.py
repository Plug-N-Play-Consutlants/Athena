"""v67.47: same-name/same-team positions, without inferred scorer IDs."""
from Tools.fantrax_nhl_crosscheck import crosscheck, _position_group, _fantrax_position_groups

DAY='2026-11-16'

def fantrax(position, points, *, sid='048x9'):
    scorer={'scorerId':sid,'name':'Elias Pettersson','teamShortName':'VAN','team':False}
    if position is not None:
        scorer['posShortNames']=position
    return {'scorerMap':{'a':{'b':[{'scorer':scorer}]}},
            'statsPerTeam':{'allTeamsStats':{'private_team':{'ACTIVE':{'statsMap':{sid:{'object1':str(points)}}}}}}}

def nhl(url, timeout):
    class R:
        def raise_for_status(self):pass
        def json(self):
            if '/score/' in url:
                return {'games':[{'id':2026020099,'gameDate':DAY,'gameState':'FINAL'}]}
            if '/play-by-play' in url:
                return {'id':2026020099,'gameDate':DAY,
                        'awayTeam':{'id':23,'abbrev':'VAN'},'homeTeam':{'id':3,'abbrev':'NYR'},
                        'rosterSpots':[
                            {'playerId':8480012,'firstName':{'default':'Elias'},'lastName':{'default':'Pettersson'},'teamId':23,'positionCode':'C'},
                            {'playerId':8483678,'firstName':{'default':'Elias'},'lastName':{'default':'Pettersson'},'teamId':23,'positionCode':'D'}]}
            p=lambda pid,g,a:dict(playerId=pid,name={'default':'E. Pettersson'},goals=g,assists=a,points=g+a)
            return {'id':2026020099,'gameDate':DAY,
                    'playerByGameStats':{'awayTeam':{'forwards':[p(8480012,1,1)],'defense':[p(8483678,0,0)]},
                                         'homeTeam':{'forwards':[],'defense':[]}}}
    return R()

def test_forward_pettersson_resolves_by_independent_positions():
    r=crosscheck(fantrax('<b>C</b>',2), DAY, get=nhl)
    assert r['comparison']['matched_exact_unique_names']==1
    assert r['comparison']['position_qualified_ambiguous_matches']==1
    assert r['comparison']['equal_numeric_values']==1
    assert r['comparison']['ambiguous_nhl_names_for_active']==0
    assert r['credit_eligible'] is False and r['ledger_written'] is False
    assert '048x9' not in str(r)

def test_defenceman_pettersson_resolves_by_independent_positions():
    r=crosscheck(fantrax('D',0), DAY, get=nhl)
    assert r['comparison']['position_qualified_ambiguous_matches']==1
    assert r['comparison']['equal_numeric_values']==1

def test_wrong_score_is_not_used_to_select_an_identity():
    r=crosscheck(fantrax('D',2), DAY, get=nhl)
    assert r['comparison']['position_qualified_ambiguous_matches']==1
    assert r['comparison']['different_numeric_values']==1
    assert r['comparison']['equal_numeric_values']==0

def test_missing_position_fails_closed_with_source_reason():
    r=crosscheck(fantrax(None,2), DAY, get=nhl)
    assert r['comparison']['position_qualified_ambiguous_matches']==0
    assert r['comparison']['ambiguous_nhl_names_for_active']==1
    assert r['identity_collision_trace']['cases'][0]['rejection_reason']=='fantrax_position_missing_or_ambiguous'

def test_mixed_position_fails_closed():
    r=crosscheck(fantrax('C, D',2), DAY, get=nhl)
    assert r['comparison']['ambiguous_nhl_names_for_active']==1

def test_both_nhl_candidates_same_position_fail_closed():
    def bad(url, timeout):
        resp=nhl(url,timeout)
        old=resp.json
        def changed():
            data=old()
            if '/play-by-play' in url:
                data['rosterSpots'][1]['positionCode']='C'
            return data
        resp.json=changed
        return resp
    r=crosscheck(fantrax('C',2), DAY, get=bad)
    assert r['comparison']['ambiguous_nhl_names_for_active']==1
    assert r['identity_collision_trace']['cases'][0]['rejection_reason']=='multiple_nhl_candidates_same_team_and_position'

def test_missing_nhl_position_fails_closed():
    def bad(url, timeout):
        resp=nhl(url,timeout)
        old=resp.json
        def changed():
            data=old()
            if '/play-by-play' in url:
                for item in data['rosterSpots']:
                    item.pop('positionCode')
            return data
        resp.json=changed
        return resp
    r=crosscheck(fantrax('C',2), DAY, get=bad)
    assert r['comparison']['ambiguous_nhl_names_for_active']==1
    assert r['identity_collision_trace']['cases'][0]['rejection_reason']=='nhl_position_missing_or_ambiguous'

def test_duplicate_fantrax_position_conflict_fails_closed():
    data=fantrax('C',2)
    data['scorerMap']['a']['b'].append({'scorer':{'scorerId':'048x9','name':'Elias Pettersson','teamShortName':'VAN','posShortNames':'D','team':False}})
    assert _fantrax_position_groups(data)['048x9'] is None
    r=crosscheck(data,DAY,get=nhl)
    assert r['comparison']['ambiguous_nhl_names_for_active']==1

def test_strict_position_groups():
    assert _position_group('C, LW')=='F'
    assert _position_group('RD')=='D'
    assert _position_group('F / D') is None
    assert _position_group('12') is None
    assert _position_group('') is None
