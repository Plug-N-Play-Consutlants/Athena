from Tools.fantrax_nhl_crosscheck import crosscheck
from Tests.test_fantrax_nhl_crosscheck_07106735 import fantrax, response, DAY


def test_source_trace_off_by_default():
    out = crosscheck(fantrax([('private_player_id', 'Sidney Crosby', 0)]), DAY, get=response)
    assert 'source_identity_trace' not in out


def test_actual_raw_fantrax_name_and_id_returned_no_fantasy_team_id():
    payload = fantrax([('private_player_id', 'Sidney Crosby', 0), ('second_id', 'Joel Kiviranta', 1)])
    scorer = payload['scorerMap']['a']['b']['c'][0]['scorer']
    scorer['shortName'] = 'S. Crosby'
    scorer['teamShortName'] = 'PIT'
    out = crosscheck(payload, DAY, get=response, identity_trace=True)
    trace = out['source_identity_trace']
    assert trace['status'] == 'sampled_unverified'
    assert trace['active_ids_examined'] == 2
    assert any(x['fantrax_name'] == 'Sidney Crosby' and x['fantrax_short_name'] == 'S. Crosby'
               and x['fantrax_scorer_id'] == 'private_player_id' for x in trace['fantrax_active_sample'])
    assert 'sidney crosby' in trace['nhl_name_sample']
    assert trace['cross_provider_identity_verified'] is False
    assert 'team_secret' not in str(out)
    assert out['credit_eligible'] is False and out['ledger_written'] is False


def test_source_trace_sample_limit():
    players = [(f'p{i}', f'Player{i} Surname{i}', 0) for i in range(80)]
    out = crosscheck(fantrax(players), DAY, get=response, identity_trace=True)
    trace = out['source_identity_trace']
    assert len(trace['fantrax_active_sample']) <= 12
    assert len(trace['nhl_name_sample']) <= 12
