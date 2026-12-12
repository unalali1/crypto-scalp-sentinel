from scalp_sentinel.sfp_pair_audit import ARMS, PREFIX, analyze, classify


def trade(net=None, veto=False, pending=False):
    if veto:
        return {"status":"INVALIDATED","journal_json":{"policy_veto":"pool30"}}
    if pending:
        return {"status":"OPEN","journal_json":{"net_r_low":10,"costs_complete":False}}
    return {"status":"STOPPED","symbol":"SOLUSDT","side":"SHORT","filled_at_ms":2,
            "journal_json":{"costs_complete":True,"net_r_low":net,"gross_r_low":0.02,
                            "execution_cost_r":0.1,"funding_r_high":0.03}}


def test_pairs_compare_same_set_and_count_veto_as_no_trade():
    rows=[]
    for i, val in enumerate([0.5,-0.5,-1.0,0.1]):
        for arm in ARMS:
            rows.append((PREFIX+arm,str(i),i,trade(val, veto=arm=="pool30" and i>1)))
    result=analyze(rows)
    assert result["groups_complete"]==4
    assert result["arms"]["pool30"]["net_per_decided"]==0
    assert result["pool"]["accepted"]==2
    assert result["pool"]["control_rejected"]["net_per_decided"]==-0.45
    assert result["pool"]["paired_delta"]==0
    assert result["pool"]["random_same_k_control"]["draws"]==10000


def test_missing_and_incomplete_results_are_not_counted_as_zero():
    rows=[(PREFIX+arm,"waiting",100,trade(pending=True)) for arm in ARMS]
    rows += [(PREFIX+"control30","missing",101,trade(-1))]
    output=analyze(rows)
    assert output["groups_incomplete"]==1
    assert output["comparable_pool_control"]==0
    assert output["arms"]["pool30"]["net_per_decided"] is None
    assert classify({"status":"NO_ENTRY"})["kind"]=="no_fill"
