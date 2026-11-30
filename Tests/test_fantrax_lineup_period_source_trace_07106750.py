"""Read-only league period source trace contract and safe export limits."""
from Tools.fantrax_lineup_period_schedule import inspect_lineup_period_schedule, league_period_source_trace


def run(payload):
    return inspect_lineup_period_schedule(payload,start_date='2026-11-16',end_date='2026-11-22',expected_scoring_period=8)


def test_rejected_scalar_types_and_boundary_formats_observed_exactly():
    p={'rosterPeriods':[{'number':'8','startDate':1731715200000,'endDate':'2026-11-22T23:59:59Z'}]}
    result=run(p)
    assert result['status']=='roster_schedule_unverified'
    trace=result['league_period_source_trace']
    row=trace['rosterPeriods']['records'][0]
    assert row['fields']['number']=={'present':True,'type':'str','value':'8','truncated':False}
    assert row['fields']['startDate']['type']=='int'
    assert row['fields']['endDate']['value']=='2026-11-22T23:59:59Z'
    assert row['validation']=='invalid_period_number'
    assert trace['scoringPeriods']['present'] is False


def test_missing_schedule_trace_and_malformed_record():
    assert run({})['league_period_source_trace']['rosterPeriods']['present'] is False
    assert league_period_source_trace({'rosterPeriods':[1]})['rosterPeriods']['records'][0]['validation']=='malformed_row'
    assert run({'rosterPeriods':[{'number':8,'startDate':'wrong','endDate':'2026-11-22'}]})['league_period_source_trace']['rosterPeriods']['records'][0]['validation']=='invalid_start_boundary'


def test_sample_bounded_redacted_and_no_object_stringification():
    secret='EXTERNAL_SECRET_XXX'
    p={'rosterPeriods':[{'number':x,'startDate':'2026-11-16','endDate':'2026-11-22','userToken':secret} for x in range(1,6)],
       'scoringPeriods':[{'number':8,'startDate':{'password':secret},'endDate':'2026-11-22'}],
       'playerInfo':{'secret':secret},'leagueId':secret}
    trace=league_period_source_trace(p)
    assert len(trace['rosterPeriods']['records'])==3
    assert trace['rosterPeriods']['record_count']==5
    assert trace['scoringPeriods']['records'][0]['fields']['startDate']['non_scalar']
    assert secret not in str(trace)


def test_valid_calendar_also_reports_source_trace_without_credit_authorization():
    result=run({'rosterPeriods':[{'number':8,'startDate':'2026-11-16','endDate':'2026-11-22'}]})
    assert result['status']=='calendar_mapped_not_lineup_certified'
    assert result['league_period_source_trace']['rosterPeriods']['records'][0]['validation']=='valid_row'
    assert not result['credit_eligible'] and not result['historical_lineup_verified']
