"""理疗候补“口述诉求 → 层级放宽排班表”专项验收测试。

覆盖任务约定的六条业务约束：

1. 经现有候补入口（pipeline / HTTP / CLI）按口述诉求产出排班表；
2. 词典释义更新后一律用原始查询重新判定（含按回执原查询 rejudge）；
3. 本组空档不足时启动分层跨组放宽，且不放进别科；
4. 同一俗称撞上同期规则时仅最高优先级释义参与召回，并记录原话字符位置；
5. 越界低相关空档不占配额，合格空档的校准概率不随其增减波动；
6. 跨组补位保住本组已合格排位，排班表与每条结果注明放宽层级。
"""

from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any, Dict, Tuple

from clinicqueue.cli import run_cln_cli
from clinicqueue.db_store import ClinicWalLedger
from clinicqueue.http_app import create_cln_http_server
from clinicqueue.pipeline import TherapyQueuePipeline
from clinicqueue.seed_loader import load_cln_baseline_seed
from clinicqueue.therapy_intent.service import RehabSlotLexiconService
from clinicqueue.slot_recall.contracts import (
    RehabSlotRecallHit,
    RehabSlotRelaxationPlan,
)
from clinicqueue.attendance_signals.contracts import RehabSlotResolvedSignal
from clinicqueue.diversity_reranker.mmr_scheduler import cln_select_relaxed_entries

AT = "2026-12-02T10:00:00Z"
ZONE_HOME = "张技师组"
QUERY = "肩周松解空档 康复"
QUERY_PLAIN = "肩周松解空档"
EXPECTED_SHOULDER_IDS = ["CLN-701", "CLN-702", "CLN-703", "CLN-704"]
OTHER_DEPT_ID = "CLN-706"


class TestWaitlistRelaxationPipeline(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "waitlist.sqlite3"
        self.store = ClinicWalLedger(self.db_path)
        load_cln_baseline_seed(self.store.connection)
        self.pipe = TherapyQueuePipeline(self.store)
        self.lex = RehabSlotLexiconService(self.store.connection)

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def _query(self, text: str = QUERY, zone: str = ZONE_HOME, limit: int = 5) -> Dict[str, Any]:
        return self.pipe.execute_cln_query(text, at=AT, zone=zone, limit=limit)

    # ---- 约束 4：同俗称同期规则，仅高优先级释义召回，并记录原话字符位置 ----

    def test_priority_sense_only_and_char_offsets(self) -> None:
        parsed = self.lex.parse_cln_request(QUERY, AT)
        resolutions = [r for r in parsed.cln_sense_resolutions if r.cln_alias_key == QUERY_PLAIN]
        self.assertEqual(len(resolutions), 1)
        res = resolutions[0]
        self.assertEqual(res.cln_chosen_rule_id, "R-01")
        self.assertEqual(res.cln_chosen_priority, 22)
        self.assertIn("R-02", res.cln_dropped_rule_ids)
        self.assertIn("普通热敷体验", res.cln_dropped_canonicals)
        self.assertEqual(res.cln_resolution_code, "CLN_PRIORITY_WIN_CONCURRENT_SENSE")
        self.assertTrue(res.cln_window_overlap_start < res.cln_window_overlap_end)
        # 原话字符位置：“肩周松解空档”位于句首 [0,6)
        self.assertEqual((res.cln_orig_start, res.cln_orig_end), (0, 6))
        self.assertEqual(parsed.session_query[res.cln_orig_start:res.cln_orig_end], QUERY_PLAIN)

        rule_spans = [s for s in parsed.cln_spans if s.cln_rule_id == "R-01"]
        self.assertEqual(len(rule_spans), 1)
        self.assertEqual((rule_spans[0].cln_orig_start, rule_spans[0].cln_orig_end), (0, 6))
        self.assertEqual(rule_spans[0].cln_surface, QUERY_PLAIN)

        joined_terms = " ".join(parsed.cln_terms)
        self.assertIn("肩关节粘连手法松解", parsed.cln_terms)
        self.assertNotIn("普通热敷体验", joined_terms)

        data = parsed.serialize_cln_query()
        self.assertEqual(data["sense_resolutions"][0]["chosen_rule_id"], "R-01")
        self.assertEqual(data["spans"][0]["orig_start"], 0)
        self.assertEqual(data["spans"][0]["orig_end"], 6)

    def test_wrapped_colloquial_phrase_records_exact_positions(self) -> None:
        utterance = "帮我挂一下肩周松解空档明天上午的号"
        phrase_start = utterance.index(QUERY_PLAIN)
        phrase_end = phrase_start + len(QUERY_PLAIN)
        self.assertEqual((phrase_start, phrase_end), (5, 11))
        parsed = self.lex.parse_cln_request(utterance, AT)
        self.assertEqual(len(parsed.cln_sense_resolutions), 1)
        res = parsed.cln_sense_resolutions[0]
        self.assertEqual((res.cln_orig_start, res.cln_orig_end), (phrase_start, phrase_end))
        self.assertEqual(utterance[res.cln_orig_start:res.cln_orig_end], QUERY_PLAIN)
        rule_span = [s for s in parsed.cln_spans if s.cln_rule_id == "R-01"][0]
        self.assertEqual((rule_span.cln_orig_start, rule_span.cln_orig_end), (5, 11))
        self.assertEqual(rule_span.cln_surface, QUERY_PLAIN)

    # ---- 约束 3/6：本组不足 → L1 同释义跨组补位，保住本组排位并注明层级 ----

    def test_home_shortage_triggers_l1_cross_group_with_rank_preservation(self) -> None:
        result = self._query()
        ids = [e["slot_id"] for e in result["ranked_sessions"]]
        self.assertEqual(ids, EXPECTED_SHOULDER_IDS)

        entries = {e["slot_id"]: e for e in result["ranked_sessions"]}
        # 本组已合格两档稳居排班表最前，且保持组内分数降序
        home_entries = [entries[sid] for sid in ("CLN-701", "CLN-702")]
        self.assertTrue(all(e["home_group"] is True for e in home_entries))
        self.assertTrue(all(e["relaxation_tier"] == 0 for e in home_entries))
        self.assertGreaterEqual(home_entries[0]["final_score"], home_entries[1]["final_score"])
        # 跨组补位档来自同释义范围的林/周技师组，标注 L1
        for sid in ("CLN-703", "CLN-704"):
            self.assertEqual(entries[sid]["therapist_group"], {"CLN-703": "林技师组", "CLN-704": "周技师组"}[sid])
            self.assertTrue(entries[sid]["home_group"] is False)
            self.assertEqual(entries[sid]["relaxation_tier"], 1)
            self.assertTrue(entries[sid]["scope_reason"].startswith("CLN_SCOPE_"))

        relax = result["relaxation"]
        self.assertTrue(relax["enabled"])
        self.assertEqual(relax["home_zone"], ZONE_HOME)
        self.assertEqual(relax["level_used"], 1)
        self.assertEqual(relax["level_code"], "CLN_RELAX_SAME_SPECIALTY")
        self.assertIn("L1", relax["level_label"])
        self.assertTrue(relax["relaxation_applied"])
        self.assertEqual([step["level"] for step in relax["ladder"]], [0, 1, 2])
        self.assertEqual([step["qualified_count"] for step in relax["ladder"]], [2, 4, 4])
        self.assertEqual(set(relax["home_qualified_ids"]), {"CLN-701", "CLN-702"})
        self.assertEqual(relax["home_ranked_ids"], ["CLN-701", "CLN-702"])
        self.assertEqual(relax["cross_fill_ids"], ["CLN-703", "CLN-704"])

        # 排班表顶层也带放宽层级注记
        self.assertEqual(result["relaxation_level"], 1)
        self.assertEqual(result["relaxation_code"], "CLN_RELAX_SAME_SPECIALTY")

        # 配额只在合格组间分配，别科陈技师组不占配额，配额合计等于入排数
        self.assertEqual(
            result["quota_allocation"],
            {"张技师组": 2, "林技师组": 1, "周技师组": 1},
        )
        self.assertEqual(sum(result["quota_allocation"].values()), len(result["ranked_sessions"]))
        self.assertNotIn("陈技师组", result["quota_allocation"])

        # 合格档概率在合格集内归一化
        prob_sum = sum(e["calibrated_prob"] for e in result["ranked_sessions"])
        self.assertAlmostEqual(prob_sum, 1.0, places=4)

        # 召回轨迹同步标注放宽层级
        self.assertEqual(result["recall"]["relaxation_tier"], 1)
        self.assertEqual(result["recall"]["status_code"], "CLN_RELAXED_SAME_SPECIALTY")
        hit_by_id = {h["slot_id"]: h for h in result["recall"]["hits"]}
        self.assertTrue(all(hit_by_id[sid]["qualified"] for sid in EXPECTED_SHOULDER_IDS))
        self.assertFalse(hit_by_id[OTHER_DEPT_ID]["qualified"])

        # 回执绑定本次排班
        self.assertEqual(result["receipt"]["item_ids"], EXPECTED_SHOULDER_IDS)

    def test_home_sufficient_keeps_l0_no_cross_fill(self) -> None:
        result = self._query(limit=2)
        ids = [e["slot_id"] for e in result["ranked_sessions"]]
        self.assertEqual(ids, ["CLN-701", "CLN-702"])
        self.assertTrue(all(e["home_group"] and e["relaxation_tier"] == 0 for e in result["ranked_sessions"]))
        self.assertEqual(result["relaxation"]["level_used"], 0)
        self.assertEqual(result["relaxation"]["level_code"], "CLN_RELAX_HOME_GROUP")
        self.assertFalse(result["relaxation"]["relaxation_applied"])
        self.assertEqual(result["relaxation"]["cross_fill_ids"], [])
        # L1 边界仍被评估并留痕（本组 2 个、同范围 4 个）
        counts = {step["level"]: step["qualified_count"] for step in result["relaxation"]["ladder"]}
        self.assertEqual(counts, {0: 2, 1: 4, 2: 4})

    def test_no_home_zone_still_isolates_out_of_scope_department_slot(self) -> None:
        result = self._query(zone="", limit=5)
        ids = [e["slot_id"] for e in result["ranked_sessions"]]
        self.assertEqual(set(ids), set(EXPECTED_SHOULDER_IDS))
        self.assertNotIn(OTHER_DEPT_ID, ids)
        self.assertFalse(result["relaxation"]["enabled"])
        self.assertEqual(result["relaxation"]["level_used"], 0)
        self.assertEqual(
            [o["slot_id"] for o in result["relaxation"]["ood_excluded"]], [OTHER_DEPT_ID]
        )
        self.assertEqual(
            result["relaxation"]["ood_excluded"][0]["reason_code"], "CLN_OOD_SCOPE_MISMATCH"
        )
        self.assertEqual(sum(result["quota_allocation"].values()), len(ids))
        self.assertAlmostEqual(
            sum(e["calibrated_prob"] for e in result["ranked_sessions"]), 1.0, places=4
        )

    # ---- 约束 5：越界低相关档不占配额，且不扰动合格档概率 ----

    def test_ood_slot_does_not_change_qualified_probs_or_quota(self) -> None:
        items = {
            "H1": _make_item("H1", "本组甲档", "H组", 0.95),
            "H2": _make_item("H2", "本组乙档", "H组", 0.90),
            "C1": _make_item("C1", "跨组同项目甲档", "G2组", 0.88),
            "C2": _make_item("C2", "跨组同项目乙档", "G3组", 0.86),
            "O1": _make_item("O1", "别科低相关档", "X组", 0.80),
        }
        signals = {sid: _make_signal(sid) for sid in items}
        qualified_hits = [
            _make_hit("H1", 0.040),
            _make_hit("H2", 0.036),
            _make_hit("C1", 0.034),
            _make_hit("C2", 0.032),
        ]
        plan = RehabSlotRelaxationPlan(
            cln_zone="H组",
            cln_enabled=True,
            cln_home_ids=("H1", "H2"),
            cln_qualified_ids=("H1", "H2", "C1", "C2"),
            cln_scope_ids=("H1", "H2", "C1", "C2"),
            cln_tier_by_id={"H1": 0, "H2": 0, "C1": 1, "C2": 1},
        )
        entries_a, quota_a = cln_select_relaxed_entries(
            qualified_hits, items, signals, cln_limit=5, cln_plan=plan
        )
        probs_a = {e.slot_id: e.cln_prob for e in entries_a}
        self.assertEqual(set(probs_a), {"H1", "H2", "C1", "C2"})
        self.assertNotIn("O1", {e.slot_id for e in entries_a})

        ood_hit = _make_hit("O1", 0.030, qualified=False, reason="CLN_OOD_SCOPE_MISMATCH")
        entries_b, quota_b = cln_select_relaxed_entries(
            qualified_hits + [ood_hit], items, signals, cln_limit=5, cln_plan=plan
        )
        probs_b = {e.slot_id: e.cln_prob for e in entries_b}
        self.assertEqual(probs_b, probs_a)
        self.assertEqual(quota_b, quota_a)
        self.assertEqual([e.slot_id for e in entries_b], [e.slot_id for e in entries_a])
        # OOD 所在组从未进入配额
        self.assertNotIn("X组", quota_b)

    # ---- 约束 2：词典更新释义后用原查询重判 ----

    def test_lexicon_update_then_rejudge_with_original_query(self) -> None:
        first = self._query(QUERY_PLAIN)
        rid = first["receipt"]["receipt_id"]
        self.assertEqual(first["query_analysis"]["lexicon_generation"], 1)
        self.assertEqual([e["slot_id"] for e in first["ranked_sessions"]], EXPECTED_SHOULDER_IDS)

        # 把同俗称的低优先级“热敷”释义提权并改写为新释义 → 中选释义翻转
        upd = self.pipe.upsert_cln_lexicon_rule(
            {
                "rule_id": "R-02",
                "source": QUERY_PLAIN,
                "canonical": "普通热敷体验（新版释义）",
                "priority": 99,
                "equiv_group": "rehab-heat",
                "eff_start": "2026-01-01T00:00:00Z",
                "eff_end": "2027-01-01T00:00:00Z",
            },
            "2026-12-02T10:30:00Z",
        )
        self.assertEqual(upd["lexicon_generation"], 2)

        # 直接用同一原始查询再次走入口：当前词典重判，中选变为 R-02
        again = self._query(QUERY_PLAIN)
        qa = again["query_analysis"]
        self.assertEqual(qa["lexicon_generation"], 2)
        self.assertEqual(qa["sense_resolutions"][0]["chosen_rule_id"], "R-02")
        self.assertIn("普通热敷体验", qa["sense_resolutions"][0]["chosen_canonical"])
        # 种子目录没有热敷档：新释义范围下原肩周档全部越界，排班不得再排进别科/旧义档
        self.assertEqual(again["outcome_code"], "CLN_ZERO_QUALIFIED_AFTER_RELAX")
        self.assertEqual(again["ranked_sessions"], [])
        self.assertEqual(len(again["relaxation"]["ood_excluded"]), 4)

        # 按旧回执中的“原查询”执行 rejudge：不取旧改写、不缓存旧解析
        rej = self.pipe.rejudge_cln_query(receipt_id=rid, zone=ZONE_HOME, limit=5)
        self.assertEqual(rej["rejudge"]["mode"], "original_query_reparse")
        self.assertEqual(rej["rejudge"]["source_receipt_id"], rid)
        self.assertEqual(rej["rejudge"]["original_query"], QUERY_PLAIN)
        self.assertEqual(rej["rejudge"]["lexicon_generation"], 2)
        self.assertNotEqual(rej["rejudge"]["new_receipt_id"], rid)
        self.assertEqual(rej["query_analysis"]["sense_resolutions"][0]["chosen_rule_id"], "R-02")

    def test_rejudge_requires_original_query_or_receipt(self) -> None:
        with self.assertRaises(ValueError):
            self.pipe.rejudge_cln_query()
        with self.assertRaises(ValueError):
            self.pipe.rejudge_cln_query(receipt_id="BKG-NOT-EXIST")


class TestWaitlistRelaxationHttpAndCli(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "http_cli.sqlite3"
        self.store = ClinicWalLedger(self.db_path)
        load_cln_baseline_seed(self.store.connection)
        self.pipe = TherapyQueuePipeline(self.store)
        self.server = create_cln_http_server("127.0.0.1", 0, self.pipe)
        self.port = int(self.server.server_address[1])
        self._thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self._thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(timeout=2.0)
        self.store.close()
        self._tmp.cleanup()

    def _http(self, method: str, path: str, body: Dict[str, Any] | None = None) -> Tuple[int, Dict[str, Any]]:
        url = f"http://127.0.0.1:{self.port}{path}"
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"} if data is not None else {}
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                return int(resp.status), json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            return int(err.code), json.loads(err.read().decode("utf-8"))

    def test_http_sessions_carries_relaxation_annotation(self) -> None:
        st, qr = self._http(
            "POST",
            "/api/v1/sessions",
            {"query": QUERY, "at": AT, "zone": ZONE_HOME, "limit": 5},
        )
        self.assertEqual(st, 200)
        self.assertEqual([e["slot_id"] for e in qr["ranked_sessions"]], EXPECTED_SHOULDER_IDS)
        self.assertEqual(qr["relaxation"]["level_used"], 1)
        self.assertEqual(qr["ranked_sessions"][0]["relaxation_tier"], 0)
        self.assertTrue(qr["ranked_sessions"][2]["home_group"] is False)

        st, routes = self._http("GET", "/routes")
        self.assertEqual(st, 200)
        self.assertIn("/api/v1/sessions/rejudge", [r["path"] for r in routes["routes"]])

    def test_http_rejudge_endpoint_uses_receipt_original_query(self) -> None:
        st, qr = self._http(
            "POST",
            "/api/v1/sessions",
            {"query": QUERY, "at": AT, "zone": ZONE_HOME, "limit": 5},
        )
        self.assertEqual(st, 200)
        rid = qr["receipt"]["receipt_id"]

        st, lex = self._http(
            "POST",
            "/api/v1/lexicon",
            {
                "rule_id": "L-REJ-01",
                "source": "重判联调别名",
                "canonical": "重判联调规范词",
                "priority": 10,
                "at": "2026-12-02T10:30:00Z",
            },
        )
        self.assertEqual(st, 200)
        self.assertEqual(lex["lexicon_generation"], 2)

        st, rej = self._http(
            "POST",
            "/api/v1/sessions/rejudge",
            {"receipt_id": rid, "zone": ZONE_HOME, "limit": 5},
        )
        self.assertEqual(st, 200, rej)
        self.assertEqual(rej["rejudge"]["original_query"], QUERY)
        self.assertEqual(rej["rejudge"]["lexicon_generation"], 2)
        self.assertEqual([e["slot_id"] for e in rej["ranked_sessions"]], EXPECTED_SHOULDER_IDS)
        self.assertEqual(rej["relaxation"]["level_used"], 1)

        st_bad, bad = self._http("POST", "/api/v1/sessions/rejudge", {"receipt_id": "BKG-MISSING"})
        self.assertEqual(st_bad, 400)
        self.assertIn("CLN_RECEIPT_NOT_FOUND", bad["error"])

    def test_cli_rejudge_subcommand(self) -> None:
        cli_db = str(Path(self._tmp.name) / "cli_rejudge.sqlite3")
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc_init = run_cln_cli(["--db", cli_db, "init-db", "--force"])
        self.assertEqual(rc_init, 0)

        buf2 = io.StringIO()
        with redirect_stdout(buf2):
            rc = run_cln_cli(
                [
                    "--db", cli_db,
                    "rejudge",
                    "--query", QUERY_PLAIN,
                    "--at", AT,
                    "--zone", ZONE_HOME,
                    "--limit", "5",
                ]
            )
        self.assertEqual(rc, 0)
        out = json.loads(buf2.getvalue())
        self.assertEqual(out["rejudge"]["mode"], "original_query_reparse")
        self.assertEqual(out["rejudge"]["original_query"], QUERY_PLAIN)
        self.assertEqual(out["relaxation"]["level_used"], 1)
        self.assertEqual([e["slot_id"] for e in out["ranked_sessions"]], EXPECTED_SHOULDER_IDS)

        buf3 = io.StringIO()
        with redirect_stdout(buf3):
            rc_off = run_cln_cli(
                ["--db", cli_db, "rerank-sessions", "--query", QUERY, "--at", AT, "--zone", ZONE_HOME,
                 "--limit", "5", "--relaxation", "off"]
            )
        self.assertEqual(rc_off, 0)
        off_out = json.loads(buf3.getvalue())
        self.assertEqual(off_out["relaxation"]["mode"], "off")
        self.assertEqual([e["slot_id"] for e in off_out["ranked_sessions"]], ["CLN-701", "CLN-702"])


def _make_item(slot_id: str, title: str, group: str, base_score: float):
    from clinicqueue.session_catalog.contracts import RehabSlotCatalogItem

    return RehabSlotCatalogItem(
        slot_id=slot_id,
        session_title=title,
        therapist_group=group,
        session_code=f"CODE-{slot_id}",
        cln_tags=("康复",),
        completion_rate=0.9,
        cln_base_score=base_score,
        session_exp_pos=1,
        session_is_new=False,
        cln_win_start="2026-12-01T00:00:00Z",
        cln_win_end="2026-12-02T20:00:00Z",
        cln_meta={},
    )


def _make_signal(slot_id: str) -> RehabSlotResolvedSignal:
    return RehabSlotResolvedSignal(
        slot_id=slot_id,
        cln_canon_val=0.9,
        cln_obs_unit="ratio",
        cln_zscore=0.0,
        cln_src_kind="catalog_fallback",
        cln_schema_ver="v2",
        cln_fb_reason="CLN_CATALOG_NOMINAL_FALLBACK",
    )


def _make_hit(slot_id: str, rrf: float, qualified: bool = True, reason: str = "CLN_SCOPE_CANONICAL_MATCH") -> RehabSlotRecallHit:
    return RehabSlotRecallHit(
        slot_id=slot_id,
        cln_bm25=1.0,
        cln_sec_raw=0.2,
        cln_rrf=rrf,
        cln_ips=1.0,
        cln_matched=("康复",),
        cln_ch_note="cln_diversity_channel",
        cln_tier=0,
        cln_qualified=qualified,
        cln_scope_reason=reason,
    )


if __name__ == "__main__":
    unittest.main()
