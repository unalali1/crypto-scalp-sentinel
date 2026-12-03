import copy
import unittest

from scalp_sentinel.cohort_study import (
    DAY_MS, cohort_report, paired_report, matched_null_report,
    calendar_block_lower, validate_plan,
)

START=DAY_MS
END=START+81*DAY_MS
HORIZON=4*3600000
ASOF=END+HORIZON
VERSIONS=dict(execution_version="paper-path-v3",
              decision_policy_version="pro-common-quote-v1",
              selector_context_version="pro-context-v1")


def plan():
    return dict(study_id="fixture",frozen_at_ms=0,start_ms=START,end_ms=END,
                horizon_ms=HORIZON,commit="a"*40,arms={"A":dict(VERSIONS),"B":dict(VERSIONS)},
                attempted_hypotheses=["A","B","C","D","E","F","G","H"],
                regimes=["TREND","RANGE"],seed=19,draws=5000)


def trade(i,arm="A",status="TP2_HIT",value=.2):
    stamp=START+(i//2)*DAY_MS
    return dict(cohort=arm,symbol=f"SYM{i%5}",side="LONG" if i%2 else "SHORT",
                sent_at_ms=stamp,finished_at_ms=stamp+60000,status=status,
                journal_json=dict(VERSIONS,paired_opportunity_id=f"idea-{i}",
                                  regime="TREND" if i<80 else "RANGE",
                                  net_r_low=value,net_r_high=value+.1,
                                  execution_cost_r=.01,execution_cost_r_high=.02,
                                  costs_complete=True))


def controls(rows):
    return dict(study_id="fixture",commit="a"*40,arm="A",
                method="matched-direction-replay-v1",selection_execution_versions=dict(VERSIONS),
                untouched_window=True,rows=[
                    dict(key=t["journal_json"]["paired_opportunity_id"],symbol=t["symbol"],
                         regime=t["journal_json"]["regime"],sent_at_ms=t["sent_at_ms"],
                         **{t["side"]:dict(status="TP2_HIT",net_r_low=.2,costs_complete=True),
                            ("SHORT" if t["side"]=="LONG" else "LONG"):
                                dict(status="STOPPED",net_r_low=-.2,costs_complete=True)})
                    for t in rows])


def ledger(rows):
    return [dict(cohort=t["cohort"],stage="recorded",observed_ms=t["sent_at_ms"],
                 details={"paired_opportunity_id":t["journal_json"]["paired_opportunity_id"]})
            for t in rows]


class CohortStudyTests(unittest.TestCase):
    def test_mature_all_ideas_include_zero_no_entry(self):
        rows=[trade(0,value=1),trade(1,status="NO_ENTRY",value=10),
              trade(2,status="INVALIDATED",value=10)]
        r=cohort_report(rows,plan(),"A",ASOF,opportunity_events=ledger(rows))
        self.assertEqual(r["resolved"],3)
        self.assertEqual(r["no_entry"],2)
        self.assertAlmostEqual(r["primary_all_idea_mean_low_r"],1/3)
        self.assertAlmostEqual(r["double_cost_mean_low_r"],.98/3)

    def test_expired_open_missing_version_and_data_gap_veto(self):
        rows=[trade(0),trade(1,status="OPEN"),trade(2,status="DATA_GAP"),trade(3)]
        rows[3]["journal_json"]["execution_version"]="old"
        r=cohort_report(rows,plan(),"A",ASOF,opportunity_events=ledger(rows))
        self.assertEqual(r["unresolved_reasons"],dict(expired_open=1,data_gap=1,version_mismatch=1))
        self.assertIsNone(r["primary_all_idea_mean_low_r"])
        self.assertEqual(r["complete_case_mean_low_r"],.2)
        self.assertFalse(r["pass_all"])

    def test_recent_idea_not_mature_and_window_cannot_pass(self):
        rows=[trade(0),trade(2,status="OPEN")]
        r=cohort_report(rows,plan(),"A",START+DAY_MS+60000)
        self.assertEqual(r["recent_ideas"],1)
        self.assertEqual(r["matured_ideas"],1)
        self.assertIn("preregistered_window_not_mature",r["reasons"])

    def test_pairs_use_exact_identity_and_no_entry_zero(self):
        rows=[trade(0,"A",value=.5),trade(0,"B",value=.8),
              trade(2,"A",status="NO_ENTRY"),trade(2,"B",value=-.1)]
        p=paired_report(rows,plan(),"A","B",ASOF,ledger(rows))
        self.assertTrue(p["complete_pair_coverage"])
        self.assertAlmostEqual(p["paired_mean_delta"],.1)
        self.assertEqual(len(p["paired_daily"]),2)
        r=paired_report(rows[:-1],plan(),"A","B",ASOF,ledger(rows))
        self.assertEqual(r["unmatched_ideas"],1)
        self.assertIsNone(r["paired_mean_delta"])

    def test_missing_recorded_idea_prevents_primary_mean(self):
        rows=[trade(0),trade(1)]
        r=cohort_report(rows[:1],plan(),"A",ASOF,opportunity_events=ledger(rows))
        self.assertEqual(r["opportunity_coverage"]["missing_outcomes"],1)
        self.assertIsNone(r["primary_all_idea_mean_low_r"])
        self.assertIn("opportunity_ledger_coverage_not_verified",r["reasons"])
        absent=cohort_report(rows,plan(),"A",ASOF)
        self.assertIsNone(absent["primary_all_idea_mean_low_r"])

    def test_calendar_blocks_keep_intraday_dependence(self):
        rows=[dict(sent_at_ms=d*DAY_MS,value=v) for d in range(60) for v in (1,-1)]
        for block in (1,3,7):
            self.assertEqual(calendar_block_lower(rows,.05,5000,3,block),0)

    def test_registered_family_and_real_matched_null_required(self):
        rows=[trade(i) for i in range(160)]
        r=cohort_report(rows,plan(),"A",ASOF,opportunity_events=ledger(rows))
        self.assertIn("matched_null_controls_not_verified",r["reasons"])
        self.assertAlmostEqual(r["alpha_per_hypothesis"],.05/8)
        export=controls(rows)
        null=matched_null_report(rows,plan(),"A",ASOF,export)
        self.assertTrue(null["passed"],null)
        self.assertLess(null["random_p"],.05/8)
        self.assertAlmostEqual(null["inverted_mean_r"],-.2)
        r=cohort_report(rows,plan(),"A",ASOF,export,ledger(rows))
        self.assertTrue(r["numeric_gates_pass"],r["reasons"])
        self.assertFalse(r["pass_all"])  # external provenance still requires independent review
        self.assertTrue(r["external_control_provenance_requires_review"])
        export["rows"].pop()
        self.assertFalse(matched_null_report(rows,plan(),"A",ASOF,export)["passed"])
        bad=plan(); bad["attempted_hypotheses"]=["A","B"]
        with self.assertRaises(ValueError):
            validate_plan(bad)

    def test_positive_mean_cannot_hide_cost_stress_or_concentration(self):
        rows=[trade(i,value=.01) for i in range(160)]
        for t in rows:
            t["symbol"]="ONE"
        r=cohort_report(rows,plan(),"A",ASOF,opportunity_events=ledger(rows))
        self.assertIn("double_cost_not_positive",r["reasons"])
        self.assertIn("positive_return_concentration",r["reasons"])


if __name__=="__main__":
    unittest.main()
