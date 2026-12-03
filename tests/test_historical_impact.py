import copy
import unittest
from scalp_sentinel.historical_impact import compare_trade,summarize_impact,compare_export
from test_audit_p0_tracker import trade,bar


def original():
    t=trade()
    t.update(status="TP1_AMBIGUOUS_EXIT",finished_at_ms=120000,
             sent_at_ms=60000,filled_at_ms=60000,tp1_at_ms=120000)
    p=t["journal_json"]
    p.update(entry_window_ms=300000,max_hold_ms=3600000,fill_delay_ms=0,
             net_r_low=.468944,net_r_high=1.189, costs_complete=True)
    return t


def history():
    return [bar(1,100,100.2,99.9,100.1),
            bar(2,100.5,101.2,100.05,101.1),
            bar(3,96,96.2,95.8,96.1)]


class HistoricalImpactTests(unittest.TestCase):
    def test_corrected_gap_vs_legacy_is_read_only(self):
        old=original()
        before=copy.deepcopy(old)
        result=compare_trade(old,history(),[])
        self.assertEqual(old,before)
        self.assertTrue(result["comparable"],result)
        self.assertAlmostEqual(result["corrected_net_r_low"],-1.1292)
        self.assertAlmostEqual(result["delta_net_r_low"],-1.598144)
        self.assertEqual(result["original_status"],"TP1_AMBIGUOUS_EXIT")

    def test_offline_export_requires_explicit_funding_history_coverage(self):
        row={"trade":original(),"bars":history(),"funding_events":[]}
        result=compare_export([row])
        self.assertEqual(result["unreconstructible_reasons"],{"funding_history_not_supplied":1})
        row["funding_history_complete"]=True
        self.assertEqual(compare_export([row])["comparable"],1)

    def test_history_ending_at_legacy_exit_is_not_a_completed_replay(self):
        r=compare_trade(original(),history()[:2],[])
        self.assertFalse(r["comparable"])
        self.assertEqual(r["reason"],"corrected_path_still_open_or_history_ends_early")

    def test_gap_and_missing_funding_not_silently_zero(self):
        old=original()
        a=compare_trade(old,history()[1:],[])
        b=compare_trade(old,history(),None)
        self.assertEqual(a["reason"],"invalid_or_noncontiguous_replay_data")
        self.assertEqual(b["reason"],"funding_history_not_supplied")
        old["journal_json"]["funding_expected_times"]=[180000]
        c=compare_trade(old,history(),[])
        self.assertEqual(c["reason"],"expected_funding_missing")
        summary=summarize_impact([a,b,c])
        self.assertEqual(summary["comparable"],0)
        self.assertEqual(summary["unreconstructible"],3)
        self.assertEqual(summary["unreconstructible_reasons"]["expected_funding_missing"],1)


if __name__=="__main__":
    unittest.main()
