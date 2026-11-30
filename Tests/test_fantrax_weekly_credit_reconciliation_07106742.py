from datetime import date, timedelta
from Tools.fantrax_weekly_credit_reconciliation import _reconcile_weekly_payloads, probe_weekly_credit


def payload(a, b):
    return {'data':{'statsPerTeam':{'allTeamsStats':{
        '1':{'ACTIVE':{'statsMap':{'scorerA':{'object1': a},'_total':{'object1':a}}}},
        '2':{'ACTIVE':{'statsMap':{'scorerB':{'object1': b},'_total':{'object1':b}}}},
    }}}}


def snapshots(before, after):
    def snap(period, vals):
        return {'league_id':'league1', 'season':2026,'period':period,
                'source':'test_validated_archive','timeframe':'FROM_SEASON_START','complete':True,
                'teams':[{'team_id':str(i),'rank':rank,'points':v} for rank,(i,v) in enumerate(vals,1)]}
    return snap(7, before),snap(8,after)


def test_exact_7_day_aggregation_matches_official_delta():
    dates=[(date(2026,11,16)+timedelta(days=i)).isoformat() for i in range(7)]
    p={d:payload(i+1, 0) for i,d in enumerate(dates)}
    b,a=snapshots([(1,40),(2,20)],[(1,68),(2,20)])
    report=_reconcile_weekly_payloads(p,start_date=dates[0],end_date=dates[-1],
               cumulative_before=b,cumulative_after=a)
    assert report['official_comparison']['teams_equal']==2
    assert report['official_comparison']['period_totals_reconciled'] is True
    assert report['status']=='aggregate_equal_unverified_lineups'
    assert not report['ledger_written'] and not report['credit_eligible']
    assert 'scorerA' not in str(report) and 'league1' not in str(report)


def test_mismatch_is_not_a_pass():
    days=[(date(2026,11,16)+timedelta(days=i)).isoformat() for i in range(7)]
    p={d:payload(1, 2) for d in days}
    b,a=snapshots([(1,40),(2,20)],[(1,47),(2,35)])
    r=_reconcile_weekly_payloads(p,start_date=days[0],end_date=days[-1],cumulative_before=b,cumulative_after=a)
    assert r['status']=='aggregate_mismatch'
    assert r['official_comparison']['teams_equal']==1
    assert r['official_comparison']['teams_different']==1


def test_missing_day_blocks_archive_reconciliation():
    days=[(date(2026,11,16)+timedelta(days=i)).isoformat() for i in range(7)]
    b,a=snapshots([(1,40),(2,20)],[(1,47),(2,34)])
    r=_reconcile_weekly_payloads({d:payload(1,2) for d in days[:6]},start_date=days[0],end_date=days[-1],cumulative_before=b,cumulative_after=a)
    assert r['status']=='daily_evidence_incomplete'
    assert r['official_comparison']['status']=='not_checked'


def test_archive_is_required():
    days=[(date(2026,11,16)+timedelta(days=i)).isoformat() for i in range(7)]
    r=_reconcile_weekly_payloads({d:payload(1,2) for d in days},start_date=days[0],end_date=days[-1])
    assert r['status']=='archive_unavailable'
    assert not r['credit_eligible']


def test_identity_mismatch_blocks_comparison():
    days=[(date(2026,11,16)+timedelta(days=i)).isoformat() for i in range(7)]
    b,a=snapshots([(1,40),(2,20)],[(1,47),(3,34)])
    r=_reconcile_weekly_payloads({d:payload(1,2) for d in days},start_date=days[0],end_date=days[-1],cumulative_before=b,cumulative_after=a)
    assert r['status']=='archive_identity_or_contract_error'


def test_probe_keeps_no_ledger_even_if_auth_absent():
    class Client:
        def __init__(self, **kwargs):pass
        def has_cookie_auth(self):return False
    r=probe_weekly_credit(league='test',season='2026',period=8,week_ending='2026-11-22',client_factory=Client)
    assert r['status']=='authentication_unavailable'
    assert r['start_date']=='2026-11-16'
    assert not r['ledger_written']
