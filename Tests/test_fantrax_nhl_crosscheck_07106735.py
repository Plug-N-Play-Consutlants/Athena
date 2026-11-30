from Tools.fantrax_nhl_crosscheck import crosscheck, _nhl_boxscore_players

DAY = '2026-11-22'

def fantrax(vals):
    return {'scorerMap': {'a': {'b': {'c': [
        {'scorer': {'scorerId': sid, 'name': name, 'team': False}} for sid, name, _ in vals
    ]}}}, 'statsPerTeam': {'allTeamsStats': {'team_secret': {'ACTIVE': {'statsMap': {
        sid: {'object1': str(pts)} for sid, _, pts in vals
    }}}}}}

def player(pid, first, last, goals, assists):
    return dict(playerId=pid, firstName={'default':first}, lastName={'default':last},
                goals=goals, assists=assists, points=goals+assists)

def response(url, timeout):
    class R:
        def raise_for_status(self): pass
        def json(self):
            if '/score/' in url:
                return {'games': [{'id':2026020001, 'gameDate':DAY,'gameState':'OFF'}]}
            if '/play-by-play' in url:
                return {'id':2026020001, 'gameDate':DAY, 'rosterSpots': [
                    {'playerId':1, 'firstName':{'default':'Sidney'}, 'lastName':{'default':'Crosby'}},
                    {'playerId':2, 'firstName':{'default':'Joel'}, 'lastName':{'default':'Kiviranta'}}]}
            return {'id':2026020001, 'gameDate':DAY, 'playerByGameStats': {
                'awayTeam': {'forwards':[player(1,'Sidney','Crosby',0,0)], 'defense':[]},
                'homeTeam': {'forwards':[player(2,'Joel','Kiviranta',1,0)], 'defense':[]}}}
    return R()

def test_exact_match_and_zero_control_without_exposing_private_names():
    f = fantrax([('private_id1','Sidney Crosby',0),('private_id2','Joel Kiviranta',1)])
    r = crosscheck(f,DAY,get=response)
    assert r['status']=='compared_unverified'
    assert r['nhl']['final_games']==1
    assert r['comparison']['matched_exact_unique_names']==2
    assert r['comparison']['equal_numeric_values']==2
    assert r['comparison']['nhl_zero_point_matches']==1
    assert r['comparison']['nhl_positive_point_matches']==1
    assert r['credit_eligible'] is False and r['ledger_written'] is False
    assert not any(x in str(r) for x in ('Sidney','Kiviranta','private_id','team_secret'))

def test_disagreement_is_observed_not_verified_credit():
    r=crosscheck(fantrax([('p1','Joel Kiviranta',4)]),DAY,get=response)
    assert r['comparison']['different_numeric_values']==1
    assert r['comparison']['object1_semantics_verified'] is False

def test_ambiguous_names_are_not_matched():
    r=crosscheck(fantrax([('p1','Joel Kiviranta',1),('p2','Joel Kiviranta',1)]),DAY,get=response)
    assert r['comparison']['ambiguous_active_names']==2
    assert r['comparison']['matched_exact_unique_names']==0

def test_nonfinal_game_fails_closed():
    def bad(url,timeout):
        x=response(url,timeout)
        old=x.json
        x.json=lambda: dict(old(), games=[{'id':2026020001,'gameDate':DAY,'gameState':'LIVE'}]) if '/score/' in url else old()
        return x
    r=crosscheck(fantrax([('p1','Joel Kiviranta',1)]),DAY,get=bad)
    assert r['status']=='nhl_incomplete'
    assert r['credit_eligible'] is False

def test_invalid_boxscore_goal_assist_sum_fails_closed():
    p={'playerByGameStats':{'awayTeam':{'forwards':[dict(player(1,'First','Last',1,1),points=4)],'defense':[]},'homeTeam':{'forwards':[],'defense':[]}}}
    assert _nhl_boxscore_players(p) is None

def test_exception_never_exposes_secrets():
    def err(url,timeout):raise OSError('private_cookie=secret')
    r=crosscheck(fantrax([('id','Joel Kiviranta',1)]),DAY,get=err)
    assert r['status']=='crosscheck_failed'
    assert 'private_cookie' not in str(r)

def test_missing_optional_points_uses_goals_plus_assists():
    from Tools.fantrax_nhl_crosscheck import _parse_nhl_boxscore_players
    p=player(30,'Test','Player',1,2)
    p.pop('points')
    data={'playerByGameStats': {'awayTeam':{'forwards':[p],'defense':[]}, 'homeTeam':{'forwards':[],'defense':[]}}}
    found, reason=_parse_nhl_boxscore_players(data)
    assert reason=='ok' and found[30][1]==3

def test_numeric_string_player_id_and_detailed_safe_failure():
    from Tools.fantrax_nhl_crosscheck import _parse_nhl_boxscore_players
    p=player('301','Test','Player',1,2)
    data={'playerByGameStats': {'awayTeam':{'forwards':[p],'defense':[]}, 'homeTeam':{'forwards':[],'defense':[]}}}
    found,reason=_parse_nhl_boxscore_players(data)
    assert reason=='ok' and 301 in found
    p['points']=9
    _,reason=_parse_nhl_boxscore_players(data)
    assert reason=='skater_points_disagree_with_g_a'


def test_live_diagnostic_surfaces_safe_structural_failure():
    def missing(url,timeout):
        x=response(url,timeout)
        if '/boxscore' in url:
            x.json=lambda: {'id':2026020001, 'gameDate':DAY,'playerByGameStats':{'awayTeam':{'forwards':[]},'homeTeam':{'forwards':[],'defense':[]}}}
        return x
    r=crosscheck(fantrax([('p1','Joel Kiviranta',1)]),DAY,get=missing)
    assert r['status']=='nhl_incomplete'
    assert r['nhl']['failure_category']=='skater_position_group_missing'
    assert 'team_secret' not in str(r)


def test_official_nhl_boxscore_name_default_matches_fantrax():
    # Actual playerByGameStats form; split first/last fields are not required.
    from Tools.fantrax_nhl_crosscheck import _parse_nhl_boxscore_players
    p = {'playerId': 8471675, 'name': {'default': 'Sidney Crosby'},
         'goals': 0, 'assists': 0, 'points': 0}
    box = {'playerByGameStats': {
        'awayTeam': {'forwards': [p], 'defense': []},
        'homeTeam': {'forwards': [], 'defense': []}}}
    players, reason = _parse_nhl_boxscore_players(box)
    assert reason == 'ok' and players[8471675][0] == 'sidney crosby'
    assert players[8471675][1] == 0


def test_live_crosscheck_accepts_official_full_name_field():
    def official_response(url, timeout):
        r = response(url, timeout)
        if '/boxscore' in url:
            original = r.json
            def as_official():
                box = original()
                for side in ('awayTeam', 'homeTeam'):
                    for p in box['playerByGameStats'][side]['forwards']:
                        p['name'] = {'default': p.pop('firstName')['default'] + ' ' + p.pop('lastName')['default']}
                return box
            r.json = as_official
        return r
    r = crosscheck(fantrax([('p1','Sidney Crosby',0),('p2','Joel Kiviranta',1)]), DAY, get=official_response)
    assert r['status'] == 'compared_unverified'
    assert r['comparison']['matched_exact_unique_names'] == 2
    assert r['comparison']['equal_numeric_values'] == 2


def test_conflicting_nhl_name_fields_fail_closed():
    from Tools.fantrax_nhl_crosscheck import _parse_nhl_boxscore_players
    p = player(32, 'Sidney', 'Crosby', 0, 0)
    p['name'] = {'default': 'Wrong Person'}
    box = {'playerByGameStats': {
        'awayTeam': {'forwards': [p], 'defense': []},
        'homeTeam': {'forwards': [], 'defense': []}}}
    _, reason = _parse_nhl_boxscore_players(box)
    assert reason == 'skater_name_fields_disagree'


def test_blank_nhl_name_fields_fail_closed():
    from Tools.fantrax_nhl_crosscheck import _parse_nhl_boxscore_players
    p = {'playerId':32, 'name':{}, 'goals':0, 'assists':0}
    box = {'playerByGameStats': {
        'awayTeam': {'forwards': [p], 'defense': []},
        'homeTeam': {'forwards': [], 'defense': []}}}
    _, reason = _parse_nhl_boxscore_players(box)
    assert reason == 'skater_name_missing'


def test_comma_separated_full_name_matches_only_unique_nhl_player():
    r = crosscheck(fantrax([('private','Crosby, Sidney',0)]), DAY, get=response)
    assert r['comparison']['matched_exact_unique_names'] == 1
    assert r['comparison']['equal_numeric_values'] == 1
    assert r['fantrax_name_format']['comma_separated'] == 1
    assert 'Crosby' not in str(r) and 'private' not in str(r)


def test_single_token_or_initial_name_never_matched_by_surname_guess():
    r = crosscheck(fantrax([('private','Crosby',0),('private2','Crosby, S.',0)]), DAY, get=response)
    assert r['comparison']['matched_exact_unique_names'] == 0
    assert r['fantrax_name_format']['single_token'] == 1


def test_abbreviated_initial_surname_candidate_does_not_claim_exact_identity():
    r = crosscheck(fantrax([('private','S. Crosby',0)]),DAY,get=response)
    c=r['comparison']
    assert c['matched_exact_unique_names'] == 0
    assert c['unique_initial_surname_candidates_not_verified'] == 1
    assert c['candidate_values_equal_nhl'] == 1
    assert c['candidate_fantrax_initial_first_names'] == 1
    assert r['fantrax_name_format']['leading_initial'] == 1
    assert c['object1_semantics_verified'] is False and c['credit_eligible'] is False


def test_same_initial_surname_collision_blocks_candidate():
    r = crosscheck(fantrax([('private','S. Crosby',0),('private2','Sam Crosby',0)]),DAY,get=response)
    assert r['comparison']['unique_initial_surname_candidates_not_verified'] == 0
    assert r['comparison']['matched_exact_unique_names'] == 0


def test_initial_surname_candidate_disagreement_is_not_hidden():
    r = crosscheck(fantrax([('private','S. Crosby',3)]),DAY,get=response)
    assert r['comparison']['candidate_values_differ_nhl'] == 1
    assert r['comparison']['credit_eligible'] is False


def test_nhl_abbreviated_boxscore_names_use_roster_spots_full_names_by_id():
    from Tools.fantrax_nhl_crosscheck import _nhl_date_points
    def abbreviated(url, timeout):
        r=response(url, timeout)
        if '/boxscore' in url:
            original=r.json
            def abbreviated_box():
                box=original()
                for side in ('awayTeam','homeTeam'):
                    for p in box['playerByGameStats'][side]['forwards']:
                        first=p.pop('firstName')['default']
                        last=p.pop('lastName')['default']
                        p['name']={'default':first[0]+'. '+last}
                return box
            r.json=abbreviated_box
        return r
    r=crosscheck(fantrax([('p1','Sidney Crosby',0),('p2','Joel Kiviranta',1)]),DAY,get=abbreviated)
    assert r['nhl']['identity_source']=='play_by_play.rosterSpots_by_nhl_playerId'
    assert r['nhl']['verified_nhl_id_joins']==2
    assert r['comparison']['matched_exact_unique_names']==2
    assert r['comparison']['equal_numeric_values']==2
    assert r['credit_eligible'] is False

def test_full_roster_missing_fails_closed_instead_of_initial_guess():
    def no_roster(url, timeout):
        r=response(url,timeout)
        if '/play-by-play' in url:
            r.json=lambda:{'id':2026020001,'gameDate':DAY,'rosterSpots':[]}
        return r
    r=crosscheck(fantrax([('p1','Sidney Crosby',0)]),DAY,get=no_roster)
    assert r['status']=='nhl_incomplete'
    assert r['nhl']['failure_category']=='roster_spots_missing'
    assert r['ledger_written'] is False

def test_full_roster_id_missing_fails_closed():
    from Tools.fantrax_nhl_crosscheck import _join_boxscore_to_full_roster
    names, reason=_join_boxscore_to_full_roster({1:('a fox',0)}, {2:'adam fox'})
    assert names is None and reason=='boxscore_player_absent_from_roster'

def test_roster_missing_full_first_name_rejected():
    from Tools.fantrax_nhl_crosscheck import _nhl_full_names_from_game_roster
    n, reason=_nhl_full_names_from_game_roster({'id':1, 'gameDate':DAY, 'rosterSpots':[{'playerId':12,'firstName':{'default':'A.'},'lastName':{'default':'Fox'}}]},1,DAY)
    assert n is None and reason=='roster_spot_full_name_missing'


def _with_same_name_nhl_ids(url, timeout):
    """One game's boxscore includes two distinct NHL IDs sharing a full name."""
    r = response(url, timeout)
    original = r.json
    def wrapped():
        item = original()
        if '/play-by-play' in url:
            item['rosterSpots'].extend([
                {'playerId': 3, 'firstName': {'default': 'Alex'}, 'lastName': {'default': 'Example'}},
                {'playerId': 4, 'firstName': {'default': 'Alex'}, 'lastName': {'default': 'Example'}}])
        elif '/boxscore' in url:
            item['playerByGameStats']['awayTeam']['defense'].append(player(3, 'Alex', 'Example', 0, 0))
            item['playerByGameStats']['homeTeam']['defense'].append(player(4, 'Alex', 'Example', 0, 0))
        return item
    r.json = wrapped
    return r


def test_distinct_nhl_ids_same_full_name_do_not_block_unrelated_active_players():
    r = crosscheck(fantrax([('private','Sidney Crosby',0)]), DAY, get=_with_same_name_nhl_ids)
    assert r['status'] == 'compared_unverified'
    assert r['nhl']['nhl_skaters'] == 4
    assert r['nhl']['ambiguous_nhl_names'] == 1
    assert r['comparison']['equal_numeric_values'] == 1
    assert r['comparison']['ambiguous_nhl_names_for_active'] == 0
    assert r['ledger_written'] is False
    assert 'Alex Example' not in str(r)


def test_distinct_nhl_ids_same_full_name_block_affected_active_player():
    r = crosscheck(fantrax([('private','Alex Example',0)]), DAY, get=_with_same_name_nhl_ids)
    assert r['status'] == 'compared_unverified'
    assert r['nhl']['ambiguous_nhl_names'] == 1
    assert r['comparison']['matched_exact_unique_names'] == 0
    assert r['comparison']['ambiguous_nhl_names_for_active'] == 1
    assert r['comparison']['equal_numeric_values'] == 0
    assert r['credit_eligible'] is False


def test_repeated_identical_nhl_player_id_roster_rows_are_accepted():
    from Tools.fantrax_nhl_crosscheck import _nhl_full_names_from_game_roster
    spot = {'playerId': 101, 'firstName': {'default': 'Adam'}, 'lastName': {'default': 'Fox'}}
    names, reason = _nhl_full_names_from_game_roster(
        {'id':1, 'gameDate':DAY, 'rosterSpots':[spot, dict(spot)]}, 1, DAY)
    assert reason == 'ok' and names == {101: 'adam fox'}


def test_repeated_nhl_id_conflicting_names_is_rejected():
    from Tools.fantrax_nhl_crosscheck import _nhl_full_names_from_game_roster
    names, reason = _nhl_full_names_from_game_roster({'id':1, 'gameDate':DAY, 'rosterSpots':[
        {'playerId':101,'firstName':{'default':'Adam'},'lastName':{'default':'Fox'}},
        {'playerId':101,'firstName':{'default':'Other'},'lastName':{'default':'Fox'}}]},1,DAY)
    assert names is None and reason == 'roster_spot_same_id_conflicting_names_or_teams'


def test_collision_trace_reports_real_team_source_gap_without_guessing():
    def get(url, timeout):
        class R:
            def raise_for_status(self): pass
            def json(self):
                if '/score/' in url:
                    return {'games':[{'id':2026020001,'gameDate':DAY,'gameState':'OFF'}]}
                if '/play-by-play' in url:
                    return {'id':2026020001,'gameDate':DAY,
                            'awayTeam':{'id':1,'abbrev':'LAK'},'homeTeam':{'id':2,'abbrev':'NJD'},
                            'rosterSpots':[
                                {'playerId':10,'firstName':{'default':'Jack'},'lastName':{'default':'Hughes'},'teamId':1},
                                {'playerId':20,'firstName':{'default':'Jack'},'lastName':{'default':'Hughes'},'teamId':2}]}
                return {'id':2026020001,'gameDate':DAY,'playerByGameStats':{
                    'awayTeam':{'forwards':[player(10,'Jack','Hughes',0,0)],'defense':[]},
                    'homeTeam':{'forwards':[player(20,'Jack','Hughes',0,0)],'defense':[]}}}
        return R()
    f = fantrax([('one','Jack Hughes',0)])
    r = crosscheck(f,DAY,get=get)
    assert r['comparison']['ambiguous_nhl_names_for_active'] == 1
    case = r['identity_collision_trace']['cases'][0]
    assert case['rejection_reason'] == 'fantrax_team_missing_or_conflicting'
    assert {x['nhl_team'] for x in case['nhl_candidates']} == {'LAK','NJD'}
    assert 'team_secret' not in str(r)


def test_collision_trace_shows_source_team_disagreement():
    def get(url, timeout):
        class R:
            def raise_for_status(self): pass
            def json(self):
                if '/score/' in url:return {'games':[{'id':2026020001,'gameDate':DAY,'gameState':'OFF'}]}
                if '/play-by-play' in url:return {'id':2026020001,'gameDate':DAY,'awayTeam':{'id':1,'abbrev':'LAK'},'homeTeam':{'id':2,'abbrev':'NJD'},'rosterSpots':[{'playerId':10,'firstName':{'default':'Jack'},'lastName':{'default':'Hughes'},'teamId':1},{'playerId':20,'firstName':{'default':'Jack'},'lastName':{'default':'Hughes'},'teamId':2}]}
                return {'id':2026020001,'gameDate':DAY,'playerByGameStats':{'awayTeam':{'forwards':[player(10,'Jack','Hughes',0,0)],'defense':[]},'homeTeam':{'forwards':[player(20,'Jack','Hughes',0,0)],'defense':[]}}}
        return R()
    f=fantrax([('one','Jack Hughes',0)])
    f['scorerMap']['a']['b']['c'][0]['scorer']['teamShortName']='TOR'
    r=crosscheck(f,DAY,get=get)
    assert r['identity_collision_trace']['cases'][0]['rejection_reason']=='team_not_in_nhl_candidates'
    assert r['comparison']['matched_exact_unique_names']==0
