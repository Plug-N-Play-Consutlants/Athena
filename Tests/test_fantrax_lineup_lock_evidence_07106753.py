from Tools.fantrax_lineup_lock_evidence import inspect_lineup_lock_evidence
from Tests.test_fantrax_game_start_roster_timeline_07106752 import calendar


def test_exact_start_boundary_is_flagged_but_not_certified():
    timeline={'days':[{'games':[{'game_id':2026020331,'status':'scheduled_start_mapped',
         'scheduled_start_utc':'2026-11-17T00:30:00+00:00'},
        {'game_id':2026020332,'status':'scheduled_start_mapped',
         'scheduled_start_utc':'2026-11-17T02:30:00+00:00'}]}]}
    report=inspect_lineup_lock_evidence({'rosterPeriods':[], 'lineupLockTime':'secret'},calendar(),timeline)
    assert report['game_start_exact_roster_boundary_count']==1
    assert report['games_at_exact_roster_boundary']==[2026020331]
    assert report['candidate_rule_field_names_present']==['lineupLockTime']
    assert 'secret' not in repr(report)
    assert not report['lineup_lock_rule_verified']
    assert not report['historical_lineup_verified']
    assert not report['ledger_written']


def test_calendar_only_never_certifies_lock_policy():
    report=inspect_lineup_lock_evidence({'rosterPeriods':[]},calendar(),{})
    assert report['status']=='league_lock_policy_not_source_verified'
    assert report['candidate_rule_field_names_present']==[]
    assert report['game_start_exact_roster_boundary_count']==0
    assert report['credit_eligible'] is False


def test_malformed_source_is_fail_closed():
    report=inspect_lineup_lock_evidence(None,{},None)
    assert report['lineup_lock_rule_verified'] is False
    assert report['transaction_effective_rule_verified'] is False
    assert report['ledger_written'] is False
