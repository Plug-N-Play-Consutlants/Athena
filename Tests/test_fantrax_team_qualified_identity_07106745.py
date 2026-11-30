"""No surname guesses: collision resolution requires game roster's team ID."""
from Tools.fantrax_nhl_crosscheck import crosscheck

DAY = '2026-11-16'


def ft(name='Alex Example', team='NYR', points=2):
    scorer = {'scorerId':'private', 'name':name, 'team':False}
    if team is not None:
        scorer['teamShortName'] = team
    return {'scorerMap':{'a':{'b':{'c':[{'scorer':scorer}]}}},
            'statsPerTeam': {'allTeamsStats': {'private_team': {'ACTIVE': {'statsMap': {'private':{'object1':str(points)}}}}}}}


def nhl(url, timeout):
    class R:
        def raise_for_status(self): pass
        def json(self):
            if '/score/' in url:
                return {'games':[{'id':2026020020,'gameDate':DAY,'gameState':'FINAL'}]}
            if '/play-by-play' in url:
                return {'id':2026020020, 'gameDate':DAY,
                        'awayTeam':{'id':3,'abbrev':'NYR'},'homeTeam':{'id':4,'abbrev':'BOS'},
                        'rosterSpots':[
                            {'playerId':12,'firstName':{'default':'Alex'},'lastName':{'default':'Example'},'teamId':3},
                            {'playerId':13,'firstName':{'default':'Alex'},'lastName':{'default':'Example'},'teamId':4},
                            {'playerId':14,'firstName':{'default':'Adam'},'lastName':{'default':'Other'},'teamId':3}]}
            p=lambda pid, first, last, pts: {'playerId':pid,'name':{'default':first+' '+last},'goals':pts,'assists':0,'points':pts}
            return {'id':2026020020,'gameDate':DAY,'playerByGameStats': {
                'awayTeam':{'forwards':[p(12,'Alex','Example',2), p(14,'Adam','Other',1)],'defense':[]},
                'homeTeam':{'forwards':[p(13,'Alex','Example',0)],'defense':[]}}}
    return R()


def test_unique_team_qualified_match_reconciles_conflicting_full_names():
    r=crosscheck(ft(),DAY,get=nhl)
    assert r['nhl']['ambiguous_nhl_names']==1
    assert r['comparison']['team_qualified_ambiguous_matches']==1
    assert r['comparison']['matched_exact_unique_names']==1
    assert r['comparison']['equal_numeric_values']==1
    assert r['comparison']['ambiguous_nhl_names_for_active']==0
    assert r['ledger_written'] is False and r['credit_eligible'] is False
    assert 'private' not in str(r) and 'Example' not in str(r)


def test_opponent_team_qualified_match_uses_correct_nhl_player():
    r=crosscheck(ft(team='BOS', points=0),DAY,get=nhl)
    assert r['comparison']['equal_numeric_values']==1
    assert r['comparison']['team_qualified_ambiguous_matches']==1


def test_team_disagreement_stays_ambiguous():
    r=crosscheck(ft(team='CHI'),DAY,get=nhl)
    assert r['comparison']['team_qualified_ambiguous_matches']==0
    assert r['comparison']['ambiguous_nhl_names_for_active']==1
    assert r['comparison']['matched_exact_unique_names']==0


def test_missing_team_stays_ambiguous():
    r=crosscheck(ft(team=None),DAY,get=nhl)
    assert r['comparison']['ambiguous_nhl_names_for_active']==1


def test_missing_nhl_team_provenance_stays_ambiguous():
    def no_team(url,timeout):
        resp=nhl(url,timeout)
        old=resp.json
        def altered():
            record=old()
            if '/play-by-play' in url:
                record.pop('awayTeam')
            return record
        resp.json=altered
        return resp
    r=crosscheck(ft(), DAY, get=no_team)
    assert r['comparison']['ambiguous_nhl_names_for_active']==1


def test_same_team_collision_never_picks_arbitrary_player():
    def same_team(url,timeout):
        resp=nhl(url,timeout)
        old=resp.json
        def altered():
            data=old()
            if '/play-by-play' in url:
                data['rosterSpots'][1]['teamId']=3
            return data
        resp.json=altered
        return resp
    r=crosscheck(ft(),DAY,get=same_team)
    assert r['comparison']['team_qualified_ambiguous_matches']==0
    assert r['comparison']['ambiguous_nhl_names_for_active']==1


def test_team_qualified_numeric_disagreement_is_not_hidden():
    r=crosscheck(ft(points=99),DAY,get=nhl)
    assert r['comparison']['team_qualified_ambiguous_matches']==1
    assert r['comparison']['different_numeric_values']==1
