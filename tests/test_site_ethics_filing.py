from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from clinical_trial_rag.config import load_runtime_config
from clinical_trial_rag.pipeline import ClinicalTrialRagPipeline
from clinical_trial_rag.protocol_amend_vault import (
    AmendmentBodyConflictError,
    ProtocolAmendVaultService,
)
from clinical_trial_rag.server import create_server
from clinical_trial_rag.site_ethics_filing import (
    SiteEthicsFilingService,
    StaleFilingVersionError,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SAMPLE_DIR = PROJECT_ROOT / "sample_data"
CONFIG_DIR = PROJECT_ROOT / "configs"

ONCO = "ONCO-2026-III"
GZ = "SITE-GZ-03"
BJ = "SITE-BJ-01"
GZ_USER = "pi_chen_04"
BJ_USER = "crc_lin_01"
DEC_2026 = "2026-12-04T10:00:00+08:00"


class TestAmendmentIngestIdempotency(unittest.TestCase):
    """修订入库重试：同载荷幂等、异正文冲突且绝不覆盖已入库正文。"""

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.vault = ProtocolAmendVaultService(Path(self.tmpdir.name) / "vault.sqlite3")
        self.clauses = [
            {
                "clause_id": "EXC-01",
                "section": "排除标准",
                "blinded_tier": "SITE_BLINDED",
                "site_scope": ["SITE-GZ-03"],
                "title": "新增排除条款",
                "text": "筛选期活动性乙型肝炎 HBsAg 阳性者排除。",
            }
        ]

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_identical_retry_with_equivalent_timezone_is_noop(self) -> None:
        first, replayed_first = self.vault.ingest_amendment_idempotent(
            protocol_id="P1", amendment_id="AMD-1", ethics_approval_no="EC-1",
            effective_at="2026-11-01T08:00:00+08:00", summary="s1",
            clauses_payload=self.clauses,
        )
        second, replayed_second = self.vault.ingest_amendment_idempotent(
            protocol_id="P1", amendment_id="AMD-1", ethics_approval_no="EC-1",
            effective_at="2026-11-01T00:00:00Z", summary="s1",
            clauses_payload=[dict(self.clauses[0])],
        )
        self.assertFalse(replayed_first)
        self.assertTrue(replayed_second)
        self.assertEqual(first.revision_digest, second.revision_digest)
        stored = self.vault.get_amendment("P1", "AMD-1")
        self.assertEqual(stored.clauses[0].text, "筛选期活动性乙型肝炎 HBsAg 阳性者排除。")
        self.assertEqual(stored.effective_at_utc, "2026-11-01T00:00:00Z")

    def test_divergent_retry_raises_conflict_and_keeps_original_body(self) -> None:
        self.vault.ingest_amendment(
            protocol_id="P1", amendment_id="AMD-1", ethics_approval_no="EC-1",
            effective_at="2026-11-01T00:00:00Z", summary="s1",
            clauses_payload=self.clauses,
        )
        with self.assertRaises(AmendmentBodyConflictError) as ctx:
            self.vault.ingest_amendment(
                protocol_id="P1", amendment_id="AMD-1", ethics_approval_no="EC-1",
                effective_at="2026-11-01T00:00:00Z", summary="s1-tampered",
                clauses_payload=[{**self.clauses[0], "text": "被重试载荷覆盖的伪造正文。"}],
            )
        self.assertEqual(ctx.exception.amendment_id, "AMD-1")
        stored = self.vault.get_amendment("P1", "AMD-1")
        self.assertEqual(stored.summary, "s1")
        self.assertEqual(stored.clauses[0].text, "筛选期活动性乙型肝炎 HBsAg 阳性者排除。")
        # 冲突后同载荷重试仍可幂等成功。
        again, replayed = self.vault.ingest_amendment_idempotent(
            protocol_id="P1", amendment_id="AMD-1", ethics_approval_no="EC-1",
            effective_at="2026-11-01T00:00:00Z", summary="s1",
            clauses_payload=self.clauses,
        )
        self.assertTrue(replayed)
        self.assertEqual(again.revision_digest, stored.revision_digest)


class TestSiteEthicsFilingLifecycle(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        db_path = Path(self.tmpdir.name) / "shared.sqlite3"
        self.vault = ProtocolAmendVaultService(db_path)
        self.vault.ingest_amendment(
            protocol_id="P1", amendment_id="AMD-1", ethics_approval_no="EC-1",
            effective_at="2026-11-01T00:00:00Z", summary="v1",
            clauses_payload=[
                {"clause_id": "C1", "section": "入选标准", "blinded_tier": "PUBLIC_PROTOCOL",
                 "title": "年龄", "text": "年龄 18～75 岁。"}
            ],
        )
        self.filings = SiteEthicsFilingService(db_path=db_path, amend_vault=self.vault)

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_register_is_idempotent_and_pins_revision_digest(self) -> None:
        filing, created = self.filings.register_filing(
            protocol_id="P1", site_id="SITE-1", amendment_id="AMD-1",
            filing_no="F-1", filed_at="2026-11-02T00:00:00Z",
        )
        self.assertTrue(created)
        self.assertEqual(filing.status, "FILED")
        self.assertEqual(filing.revision_digest, self.vault.get_amendment("P1", "AMD-1").revision_digest)
        replay, created_again = self.filings.register_filing(
            protocol_id="P1", site_id="SITE-1", amendment_id="AMD-1",
            filing_no="F-1", filed_at="2026-11-02T00:00:00Z",
        )
        self.assertFalse(created_again)
        self.assertEqual(replay.filing_id, filing.filing_id)
        self.assertEqual(len(self.filings.list_audit_events(filing.filing_id)), 1)

    def test_register_unknown_amendment_rejected(self) -> None:
        with self.assertRaises(Exception):
            self.filings.register_filing(
                protocol_id="P1", site_id="SITE-1", amendment_id="AMD-NOPE",
                filed_at="2026-11-02T00:00:00Z",
            )

    def test_suspend_with_optimistic_lock_then_stale_update_conflicts(self) -> None:
        filing, _ = self.filings.register_filing(
            protocol_id="P1", site_id="SITE-1", amendment_id="AMD-1",
            filing_no="F-1", filed_at="2026-11-02T00:00:00Z",
        )
        suspended = self.filings.update_filing_status(
            new_status="SUSPENDED", expected_version=filing.version,
            filing_id=filing.filing_id, updated_at="2026-12-04T02:00:00Z", reason="暂停",
        )
        self.assertEqual(suspended.version, 2)
        self.assertEqual(suspended.status, "SUSPENDED")
        self.assertEqual(suspended.status_changed_at_utc, "2026-12-04T02:00:00Z")
        events = self.filings.list_audit_events(filing.filing_id)
        self.assertEqual([e.action for e in events], ["REGISTER_FILED", "SUSPEND_FILING"])
        with self.assertRaises(StaleFilingVersionError):
            self.filings.update_filing_status(
                new_status="WITHDRAWN", expected_version=filing.version,
                filing_id=filing.filing_id,
            )
        # 用最新版本号可以撤回。
        withdrawn = self.filings.update_filing_status(
            new_status="WITHDRAWN", expected_version=suspended.version,
            filing_id=filing.filing_id, updated_at="2026-12-04T03:00:00Z", reason="撤回",
        )
        self.assertEqual(withdrawn.status, "WITHDRAWN")
        self.assertEqual(withdrawn.version, 3)
        # 备案摘要指纹随状态变化。
        self.assertNotEqual(
            self.filings.compute_filing_digest("P1", "SITE-1"),
            self.filings.compute_filing_digest("P1", "SITE-2"),
        )

    def test_reseed_payload_preserves_runtime_suspended_state(self) -> None:
        filing, _ = self.filings.register_filing(
            protocol_id="P1", site_id="SITE-1", amendment_id="AMD-1",
            filing_no="F-1", filed_at="2026-11-02T00:00:00Z",
        )
        self.filings.update_filing_status(
            new_status="SUSPENDED", expected_version=filing.version,
            filing_id=filing.filing_id, updated_at="2026-12-04T02:00:00Z",
        )
        # 容器重启/再次回放样本：种子仍声明该备案为 FILED，但运行期暂停状态不得被覆盖。
        loaded = self.filings.load_seed_payload({"filings": [
            {"protocol_id": "P1", "site_id": "SITE-1", "amendment_id": "AMD-1",
             "filing_no": "F-1", "filed_at": "2026-11-02T00:00:00Z"},
        ]})
        self.assertEqual(loaded, 0)
        preserved = self.filings.get_filing(filing.filing_id)
        self.assertEqual(preserved.status, "SUSPENDED")
        self.assertEqual(preserved.version, 2)


class SamplePipelineTestCase(unittest.TestCase):
    """加载随仓样本（含 6 条分中心备案）的端到端裁定测试。"""

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmpdir.name) / "data"
        self.config = load_runtime_config(data_dir=self.data_dir, config_dir=CONFIG_DIR)
        self.pipeline = ClinicalTrialRagPipeline(self.config)
        self.stats = self.pipeline.load_sample_directory(SAMPLE_DIR)

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def _ask(self, session: str, site: str, user: str, query: str, asked_at: str = DEC_2026):
        return self.pipeline.ask_turn(
            session_id=session, protocol_id=ONCO, site_id=site, user_id=user,
            query=query, asked_at=asked_at,
        )

    def test_seed_loaded_with_site_filings(self) -> None:
        self.assertEqual(self.stats["site_filings_loaded"], 6)
        gz = self.pipeline.site_filings.list_filings(protocol_id=ONCO, site_id=GZ)
        self.assertEqual([f.amendment_id for f in gz], ["AMD-2.0"])
        bj_ids = sorted(f.amendment_id for f in self.pipeline.site_filings.list_filings(
            protocol_id=ONCO, site_id=BJ))
        self.assertEqual(bj_ids, ["AMD-2.0", "AMD-3.0"])

    def test_pending_new_version_touching_changed_egfr_condition_defers(self) -> None:
        result = self._ask("SES-T-GZ-EGFR", GZ, GZ_USER,
                           "我们中心还没备案 AMD-3.0，筛选期 eGFR 肌酐清除率阈值是多少？")
        brief = result["brief"]
        filing = result["site_filing"]
        self.assertTrue(brief["refused"])
        self.assertEqual(brief["decision_code"], "SITE_FILING_PENDING_CHANGED_CONDITION")
        self.assertEqual(filing["mode"], "SITE_LEGACY_FILED_CHANGED_CONDITION_DEFER")
        self.assertEqual(filing["central_active_amendment_id"], "AMD-3.0")
        self.assertEqual(filing["adopted_amendment_id"], "AMD-2.0")
        self.assertEqual(filing["pending_amendment_id"], "AMD-3.0")
        self.assertTrue(filing["defer"])
        self.assertTrue(filing["impact"]["query_touches_change"])
        self.assertIn("INC-02", filing["impact"]["touched_clause_ids"])
        self.assertEqual(brief["citations"], [])
        # 回执（台账记录）写明采用修订与依据。
        receipt = self.pipeline.ledger.get_receipt(result["receipt_id"])
        self.assertIsNotNone(receipt)
        self.assertEqual(receipt.decision_code, "SITE_FILING_PENDING_CHANGED_CONDITION")
        self.assertEqual(receipt.filing_attribution["adopted_amendment_id"], "AMD-2.0")
        self.assertIn("备案", receipt.filing_attribution["basis_reason"])
        self.assertTrue(self.pipeline.ledger.verify_ledger_integrity().intact)

    def test_pending_new_version_touching_age_change_defers(self) -> None:
        result = self._ask("SES-T-GZ-AGE", GZ, GZ_USER, "受试者年龄上限是多少岁？")
        self.assertEqual(result["brief"]["decision_code"], "SITE_FILING_PENDING_CHANGED_CONDITION")
        self.assertIn("INC-01", result["site_filing"]["impact"]["touched_clause_ids"])

    def test_unaffected_phrasing_still_answers_from_filed_legacy_version(self) -> None:
        result = self._ask("SES-T-GZ-ECOG", GZ, GZ_USER,
                           "入组对 ECOG PS 体能评分和预期生存期有什么要求？")
        brief = result["brief"]
        filing = result["site_filing"]
        self.assertFalse(brief["refused"], msg=brief["answer_summary"])
        self.assertEqual(brief["decision_code"], "GROUNDED_BRIEF_READY")
        self.assertEqual(filing["mode"], "SITE_LEGACY_FILED_UNAFFECTED")
        self.assertEqual(brief["active_amendment_id"], "AMD-2.0")
        self.assertTrue(brief["citations"])
        self.assertTrue(all(c["amendment_id"] == "AMD-2.0" for c in brief["citations"]))
        cited_clauses = {c["clause_id"] for c in brief["citations"]}
        self.assertIn("INC-01", cited_clauses)
        # 摘要与结构化回执均写明沿用旧版及备案依据。
        self.assertIn("分中心伦理备案依据", brief["answer_summary"])
        self.assertIn("AMD-2.0", brief["answer_summary"])
        self.assertIn("GZ-EC-FIL-20261102-01", brief["answer_summary"])
        self.assertEqual(brief["filing_attribution"]["basis_code"], "SITE_LEGACY_FILED_UNAFFECTED")

    def test_sh_site_pending_same_ruling(self) -> None:
        defer = self._ask("SES-T-SH-EGFR", "SITE-SH-02", "crc_wang_03",
                          "肾功能 eGFR 阈值是多少？")
        self.assertEqual(defer["brief"]["decision_code"], "SITE_FILING_PENDING_CHANGED_CONDITION")
        clear = self._ask("SES-T-SH-ECOG", "SITE-SH-02", "crc_wang_03",
                          "ECOG 评分 0–1 分要求是什么？")
        self.assertEqual(clear["brief"]["decision_code"], "GROUNDED_BRIEF_READY")
        self.assertEqual(clear["brief"]["active_amendment_id"], "AMD-2.0")

    def test_bj_filed_new_version_answers_new_body_with_filing_basis(self) -> None:
        result = self._ask("SES-T-BJ-NOW", BJ, BJ_USER,
                          "肾功能 eGFR 筛选阈值是多少？", "2026-12-04T09:55:00+08:00")
        brief = result["brief"]
        self.assertEqual(brief["decision_code"], "GROUNDED_BRIEF_READY")
        self.assertEqual(result["site_filing"]["mode"], "SITE_FILED_CURRENT")
        self.assertEqual(brief["active_amendment_id"], "AMD-3.0")
        self.assertIn("≥50 mL/min", brief["answer_summary"])
        self.assertIn("BJ-EC-FIL-20261116-03", brief["answer_summary"])

    def test_suspend_filing_concurrent_with_qa_voids_revision_and_expires_citations(self) -> None:
        session = "SES-T-SUSPEND"
        first = self._ask(session, BJ, BJ_USER, "肾功能 eGFR 筛选阈值是多少？",
                          "2026-12-04T09:55:00+08:00")
        self.assertEqual(first["brief"]["active_amendment_id"], "AMD-3.0")
        first_receipt_before = self.pipeline.ledger.get_receipt(first["receipt_id"])
        first_dict_before = first_receipt_before.to_dict()

        filing = self.pipeline.site_filings.get_filing_for_amendment(ONCO, BJ, "AMD-3.0")
        suspended = self.pipeline.site_filings.update_filing_status(
            new_status="SUSPENDED", expected_version=filing.version,
            filing_id=filing.filing_id, updated_at="2026-12-04T10:00:00+08:00",
            reason="伦理办暂停新版备案",
        )
        self.assertEqual(suspended.version, 2)

        second = self._ask(session, BJ, BJ_USER, "肾功能 eGFR 筛选阈值是多少？",
                           "2026-12-04T10:05:00+08:00")
        self.assertEqual(second["site_filing"]["mode"], "SITE_FILING_VOID_FALLBACK")
        self.assertEqual(second["brief"]["active_amendment_id"], "AMD-2.0")
        expired = second["expiry_report"]["expired_citations"]
        self.assertTrue(
            any(e["expiry_reason"] == "SITE_FILING_SUSPENDED" and e["amendment_id"] == "AMD-3.0"
                for e in expired),
            msg=json.dumps(second["expiry_report"], ensure_ascii=False),
        )
        self.assertTrue(all(c["amendment_id"] == "AMD-2.0" for c in second["brief"]["citations"]))
        self.assertIn("SITE_FILING_SUSPENDED", second["expiry_report"]["invalidation_reasons"])
        # 既有回执与摘要原样保留：首条回执在暂停后不被改写，哈希链仍完整。
        first_receipt_after = self.pipeline.ledger.get_receipt(first["receipt_id"])
        self.assertEqual(first_receipt_after.to_dict(), first_dict_before)
        self.assertTrue(self.pipeline.ledger.verify_ledger_integrity().intact)
        # 暂停状态进入缓存指纹，后续不同追问也不会复用 AMD-3.0 旧缓存。
        self.assertEqual(second["expiry_report"]["site_filing_digest"],
                         self.pipeline.site_filings.compute_filing_digest(ONCO, BJ))

    def test_withdraw_only_filed_revision_leaves_no_usable_version(self) -> None:
        filing = self.pipeline.site_filings.get_filing_for_amendment(ONCO, GZ, "AMD-2.0")
        self.pipeline.site_filings.update_filing_status(
            new_status="WITHDRAWN", expected_version=filing.version,
            filing_id=filing.filing_id, updated_at="2026-12-04T11:00:00+08:00",
            reason="中心撤回备案",
        )
        result = self._ask("SES-T-GZ-WD", GZ, GZ_USER, "ECOG 评分要求？",
                           "2026-12-04T11:05:00+08:00")
        self.assertEqual(result["brief"]["decision_code"], "SITE_NO_EFFECTIVE_SITE_FILING")
        self.assertEqual(result["site_filing"]["mode"], "SITE_NO_USABLE_FILING")
        self.assertTrue(result["brief"]["refused"])

    def test_concurrent_asks_after_suspend_all_see_fallback(self) -> None:
        filing = self.pipeline.site_filings.get_filing_for_amendment(ONCO, BJ, "AMD-3.0")
        self.pipeline.site_filings.update_filing_status(
            new_status="SUSPENDED", expected_version=filing.version,
            filing_id=filing.filing_id, updated_at="2026-12-04T10:00:00+08:00",
        )

        def one_ask(index: int) -> str:
            result = self._ask(f"SES-CONC-{index}", BJ, BJ_USER,
                               "肾功能 eGFR 阈值是多少？", "2026-12-04T10:05:00+08:00")
            self.assertEqual(result["site_filing"]["mode"], "SITE_FILING_VOID_FALLBACK")
            self.assertTrue(all(c["amendment_id"] == "AMD-2.0" for c in result["brief"]["citations"]))
            return result["receipt_id"]

        with ThreadPoolExecutor(max_workers=8) as pool:
            receipt_ids = list(pool.map(one_ask, range(12)))
        self.assertEqual(len(set(receipt_ids)), 12)
        self.assertTrue(self.pipeline.ledger.verify_ledger_integrity().intact)


class TestAddedExclusionConditionAndDefaultMode(unittest.TestCase):
    """自定义夹具：新版新增排除条件触发暂缓；无备案中心保持总中心默认行为。"""

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmpdir.name) / "data"
        self.config = load_runtime_config(data_dir=self.data_dir, config_dir=CONFIG_DIR)
        self.pipeline = ClinicalTrialRagPipeline(self.config)
        self.guard = self.pipeline.role_guard
        self.vault = self.pipeline.amend_vault
        self.filings = self.pipeline.site_filings
        from clinical_trial_rag.blinded_role_guard import (
            BlindedTier,
            ProtocolSiteRegistry,
            RoleGrant,
        )
        self.guard.register_protocol(ProtocolSiteRegistry(
            protocol_id="P-NEW", study_title="新增排除条件试验", sponsor_code="SP-X",
            authorized_sites=("SITE-NEW-1", "SITE-NOFILING-2"),
        ))
        self.guard.upsert_grant(RoleGrant(
            grant_id="GR-NEW-CRC", site_id="SITE-NEW-1", protocol_id="P-NEW",
            user_id="crc_new", role_name="BLINDED_CRC",
            allowed_tiers=(BlindedTier.PUBLIC_PROTOCOL, BlindedTier.SITE_BLINDED),
            version=1,
        ), allow_overwrite=True)
        self.guard.upsert_grant(RoleGrant(
            grant_id="GR-NOFIL-CRC", site_id="SITE-NOFILING-2", protocol_id="P-NEW",
            user_id="crc_nofiling", role_name="BLINDED_CRC",
            allowed_tiers=(BlindedTier.PUBLIC_PROTOCOL, BlindedTier.SITE_BLINDED),
            version=1,
        ), allow_overwrite=True)
        self.vault.ingest_amendment(
            protocol_id="P-NEW", amendment_id="AMD-1.0", ethics_approval_no="EC-N1",
            effective_at="2026-11-01T00:00:00Z", summary="初版",
            clauses_payload=[
                {"clause_id": "INC-01", "section": "入选标准", "blinded_tier": "PUBLIC_PROTOCOL",
                 "title": "年龄与体能", "text": "年龄 18～75 岁，ECOG PS 评分 0–1 分。"},
                {"clause_id": "EXC-01", "section": "排除标准", "blinded_tier": "SITE_BLINDED",
                 "site_scope": ["SITE-NEW-1"], "title": "既往治疗排除",
                 "text": "随机前 4 周内接受过系统性免疫检查点抑制剂者排除。"},
            ],
        )
        self.vault.ingest_amendment(
            protocol_id="P-NEW", amendment_id="AMD-2.0", ethics_approval_no="EC-N2",
            effective_at="2026-11-20T00:00:00Z", supersedes="AMD-1.0", summary="新增肝炎排除",
            clauses_payload=[
                {"clause_id": "INC-01", "section": "入选标准", "blinded_tier": "PUBLIC_PROTOCOL",
                 "title": "年龄与体能", "text": "年龄 18～75 岁，ECOG PS 评分 0–1 分。"},
                {"clause_id": "EXC-01", "section": "排除标准", "blinded_tier": "SITE_BLINDED",
                 "site_scope": ["SITE-NEW-1"], "title": "既往治疗排除",
                 "text": "随机前 4 周内接受过抗 PD-1/PD-L1 治疗者排除。"},
                {"clause_id": "EXC-02", "section": "排除标准", "blinded_tier": "SITE_BLINDED",
                 "site_scope": ["SITE-NEW-1", "SITE-NOFILING-2"], "title": "活动性肝炎新增排除",
                 "text": "筛选期 HBsAg 阳性，或活动性乙型肝炎/丙型肝炎（HCV 抗体阳性且 HCV-RNA 阳性）者不得入组。"},
            ],
        )
        self.filings.register_filing(
            protocol_id="P-NEW", site_id="SITE-NEW-1", amendment_id="AMD-1.0",
            filing_no="NEW-FIL-1", filed_at="2026-11-02T00:00:00Z",
        )

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def _ask(self, site: str, user: str, query: str, at: str = "2026-12-04T12:00:00+08:00"):
        return self.pipeline.ask_turn(
            session_id=f"SES-NEW-{site}-{abs(hash(query)) % 100000}",
            protocol_id="P-NEW", site_id=site, user_id=user, query=query, asked_at=at,
        )

    def test_newly_added_exclusion_in_unfiled_version_forces_defer(self) -> None:
        result = self._ask("SITE-NEW-1", "crc_new", "活动性乙型肝炎 HBsAg 阳性的受试者能入组吗？")
        self.assertEqual(result["brief"]["decision_code"], "SITE_FILING_PENDING_CHANGED_CONDITION")
        impact = result["site_filing"]["impact"]
        self.assertTrue(impact["query_touches_change"])
        self.assertIn("EXC-02", impact["touched_clause_ids"])
        change_types = {c["change_type"] for c in impact["condition_changes"]
                        if c["clause_id"] == "EXC-02"}
        self.assertIn("ADDED_CONDITION", change_types)
        # 未受影响的 ECOG 问法仍查旧版。
        clear = self._ask("SITE-NEW-1", "crc_new", "ECOG PS 评分要求是多少？")
        self.assertEqual(clear["brief"]["decision_code"], "GROUNDED_BRIEF_READY")
        self.assertEqual(clear["brief"]["active_amendment_id"], "AMD-1.0")
        self.assertIn("INC-01", [c["clause_id"] for c in clear["brief"]["citations"]])

    def test_after_site_files_new_version_query_grounded_on_new_clause(self) -> None:
        self.filings.register_filing(
            protocol_id="P-NEW", site_id="SITE-NEW-1", amendment_id="AMD-2.0",
            filing_no="NEW-FIL-2", filed_at="2026-12-03T16:00:00Z",
        )
        result = self._ask("SITE-NEW-1", "crc_new", "活动性乙型肝炎 HBsAg 阳性的受试者能入组吗？")
        self.assertEqual(result["brief"]["decision_code"], "GROUNDED_BRIEF_READY",
                         msg=result["brief"]["answer_summary"])
        self.assertEqual(result["site_filing"]["mode"], "SITE_FILED_CURRENT")
        cited = [(c["clause_id"], c["amendment_id"]) for c in result["brief"]["citations"]]
        self.assertIn(("EXC-02", "AMD-2.0"), cited)

    def test_site_without_any_filing_keeps_central_default_behavior(self) -> None:
        result = self._ask("SITE-NOFILING-2", "crc_nofiling",
                           "活动性乙型肝炎 HBsAg 阳性的受试者能入组吗？")
        # 无备案记录 → 直接采用总中心新版 AMD-2.0（既有行为），可召回新增 EXC-02。
        self.assertEqual(result["site_filing"]["mode"], "CENTRAL_DEFAULT_NO_SITE_FILING")
        self.assertEqual(result["brief"]["active_amendment_id"], "AMD-2.0")
        self.assertIn("EXC-02", [c["clause_id"] for c in result["brief"]["citations"]])


class TestSiteFilingHttpApi(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmpdir.name) / "data"
        self.config = load_runtime_config(data_dir=self.data_dir, config_dir=CONFIG_DIR)
        self.pipeline = ClinicalTrialRagPipeline(self.config)
        self.pipeline.load_sample_directory(SAMPLE_DIR)
        self.httpd = create_server("127.0.0.1", 0, self.pipeline)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.port}"

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=3)
        self.tmpdir.cleanup()

    def _request(self, method: str, path: str, payload: dict | None = None):
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
        req = urllib.request.Request(
            f"{self.base}{path}", data=data,
            headers={"Content-Type": "application/json"}, method=method,
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_routes_catalog_lists_filing_endpoints(self) -> None:
        status, body = self._request("GET", "/routes")
        self.assertEqual(status, 200)
        paths = {item["path"] for item in body["routes"]}
        for path in ("/api/v1/site-filings", "/api/v1/site-filings/update",
                     "/api/v1/site-filings/resolve", "/api/v1/ask"):
            self.assertIn(path, paths)

    def test_list_filings_and_alias_route(self) -> None:
        status, body = self._request("GET", f"/api/v1/site-filings?protocol_id={ONCO}&site_id={GZ}")
        self.assertEqual(status, 200)
        self.assertEqual(body["count"], 1)
        self.assertEqual(body["filings"][0]["amendment_id"], "AMD-2.0")
        status_alias, body_alias = self._request(
            "GET", f"/api/v1/ethics-filings?protocol_id={ONCO}&site_id={BJ}")
        self.assertEqual(status_alias, 200)
        self.assertEqual(body_alias["count"], 2)

    def test_resolve_endpoint_returns_defer_ruling_without_receipt(self) -> None:
        status, body = self._request("POST", "/api/v1/site-filings/resolve", {
            "protocol_id": ONCO, "site_id": GZ, "query": "eGFR 肌酐清除率阈值是多少？",
            "asked_at": DEC_2026,
        })
        self.assertEqual(status, 200)
        resolution = body["resolution"]
        self.assertEqual(resolution["decision_code"], "SITE_FILING_PENDING_CHANGED_CONDITION")
        self.assertTrue(resolution["impact"]["query_touches_change"])

    def test_ask_http_returns_filing_receipt_and_full_receipt_record(self) -> None:
        status, body = self._request("POST", "/api/v1/ask", {
            "session_id": "SES-HTTP-FIL-1", "protocol_id": ONCO, "site_id": GZ,
            "user_id": GZ_USER, "query": "ECOG PS 体能评分要求是什么？",
            "asked_at": DEC_2026,
        })
        self.assertEqual(status, 200)
        self.assertEqual(body["brief"]["decision_code"], "GROUNDED_BRIEF_READY")
        self.assertEqual(body["site_filing"]["basis_code"], "SITE_LEGACY_FILED_UNAFFECTED")
        self.assertEqual(body["receipt"]["filing_attribution"]["adopted_amendment_id"], "AMD-2.0")
        ledger_status, ledger_body = self._request(
            "GET", f"/api/v1/ledger?session_id=SES-HTTP-FIL-1")
        self.assertEqual(ledger_status, 200)
        self.assertEqual(ledger_body["count"], 1)
        self.assertEqual(ledger_body["receipts"][0]["filing_attribution"]["mode"],
                         "SITE_LEGACY_FILED_UNAFFECTED")

    def test_file_filing_idempotent_then_ask_uses_new_version(self) -> None:
        payload = {
            "protocol_id": ONCO, "site_id": GZ, "amendment_id": "AMD-3.0",
            "filing_no": "GZ-EC-FIL-20261204-03",
            "filed_at": "2026-12-03T16:00:00Z",
            "note": "广州中心完成 3.0 备案",
        }
        status1, body1 = self._request("POST", "/api/v1/site-filings", payload)
        self.assertEqual(status1, 201)
        self.assertFalse(body1["idempotent_replay"])
        status2, body2 = self._request("POST", "/api/v1/site-filings", payload)
        self.assertEqual(status2, 200)
        self.assertTrue(body2["idempotent_replay"])
        self.assertEqual(body2["filing"]["filing_id"], body1["filing"]["filing_id"])

        status, body = self._request("POST", "/api/v1/ask", {
            "session_id": "SES-HTTP-GZ-FILED", "protocol_id": ONCO, "site_id": GZ,
            "user_id": GZ_USER, "query": "eGFR 阈值是多少？",
            "asked_at": "2026-12-04T12:00:00+08:00",
        })
        self.assertEqual(status, 200)
        self.assertEqual(body["site_filing"]["mode"], "SITE_FILED_CURRENT")
        self.assertEqual(body["brief"]["active_amendment_id"], "AMD-3.0")

    def test_filing_update_optimistic_lock_409_and_suspend_takes_effect(self) -> None:
        # 暂停前同会话先产生 AMD-3.0 旧引文 pin。
        pre_status, pre_body = self._request("POST", "/api/v1/ask", {
            "session_id": "SES-HTTP-SUSP", "protocol_id": ONCO, "site_id": BJ,
            "user_id": BJ_USER, "query": "eGFR 阈值是多少？",
            "asked_at": "2026-12-04T09:55:00+08:00",
        })
        self.assertEqual(pre_status, 200)
        self.assertEqual(pre_body["brief"]["active_amendment_id"], "AMD-3.0")

        _, listing = self._request("GET", f"/api/v1/site-filings?protocol_id={ONCO}&site_id={BJ}")
        amd3 = next(f for f in listing["filings"] if f["amendment_id"] == "AMD-3.0")
        stale_status, stale_body = self._request("POST", "/api/v1/site-filings/update", {
            "filing_id": amd3["filing_id"], "expected_version": 99, "status": "SUSPENDED",
            "updated_at": "2026-12-04T10:00:00+08:00", "reason": "test stale",
        })
        self.assertEqual(stale_status, 409)
        self.assertEqual(stale_body["error_code"], "STALE_FILING_VERSION")

        ok_status, ok_body = self._request("POST", "/api/v1/site-filings/update", {
            "filing_id": amd3["filing_id"], "expected_version": amd3["version"],
            "status": "SUSPENDED", "updated_at": "2026-12-04T10:00:00+08:00",
            "reason": "并发暂停测试",
        })
        self.assertEqual(ok_status, 200)
        self.assertEqual(ok_body["filing"]["status"], "SUSPENDED")
        self.assertEqual(ok_body["filing"]["version"], amd3["version"] + 1)

        ask_status, ask_body = self._request("POST", "/api/v1/ask", {
            "session_id": "SES-HTTP-SUSP", "protocol_id": ONCO, "site_id": BJ,
            "user_id": BJ_USER, "query": "eGFR 阈值是多少？",
            "asked_at": "2026-12-04T10:05:00+08:00",
        })
        self.assertEqual(ask_status, 200)
        self.assertEqual(ask_body["site_filing"]["mode"], "SITE_FILING_VOID_FALLBACK")
        self.assertEqual(ask_body["brief"]["active_amendment_id"], "AMD-2.0")
        self.assertTrue(
            any(e["expiry_reason"] == "SITE_FILING_SUSPENDED" and e["amendment_id"] == "AMD-3.0"
                for e in ask_body["expiry_report"]["expired_citations"]),
            msg=json.dumps(ask_body["expiry_report"], ensure_ascii=False),
        )

    def test_amendment_retry_endpoint_idempotent_and_divergent_conflict_409(self) -> None:
        amendment_payload = {
            "protocol_id": "P-HTTP-RET", "amendment_id": "AMD-R1",
            "ethics_approval_no": "EC-R1", "effective_at": "2026-11-01T00:00:00Z",
            "summary": "retry fixture",
            "clauses": [{"clause_id": "C1", "section": "排除标准",
                         "blinded_tier": "PUBLIC_PROTOCOL", "title": "T",
                         "text": "近 3 个月内心肌梗死排除。"}],
        }
        s1, b1 = self._request("POST", "/api/v1/amendments", amendment_payload)
        self.assertEqual(s1, 201)
        self.assertFalse(b1["idempotent_replay"])
        s2, b2 = self._request("POST", "/api/v1/amendments", amendment_payload)
        self.assertEqual(s2, 200)
        self.assertTrue(b2["idempotent_replay"])
        divergent = {**amendment_payload, "summary": "changed",
                     "clauses": [{**amendment_payload["clauses"][0], "text": "伪造正文。"}]}
        s3, b3 = self._request("POST", "/api/v1/amendments", divergent)
        self.assertEqual(s3, 409)
        self.assertEqual(b3["error_code"], "AMENDMENT_BODY_IMMUTABLE")
        protocols_status, protocols_body = self._request(
            "GET", "/api/v1/protocols?protocol_id=P-HTTP-RET")
        self.assertEqual(protocols_status, 200)
        amd = next(a for a in protocols_body["amendments"] if a["amendment_id"] == "AMD-R1")
        self.assertEqual(amd["summary"], "retry fixture")


if __name__ == "__main__":
    unittest.main()
