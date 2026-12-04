from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from clinical_trial_rag.protocol_amend_vault import (
    ProtocolAmendVaultService,
    EffectiveProtocolSnapshot,
    normalize_to_utc,
)

from .contracts import (
    DECISION_SITE_FILING_PENDING,
    DECISION_SITE_NO_EFFECTIVE_FILING,
    FILING_STATUS_FILED,
    FILING_STATUS_SUSPENDED,
    FILING_STATUS_WITHDRAWN,
    VALID_FILING_STATUSES,
    FilingAuditEvent,
    SiteEthicsFiling,
    SiteFilingConflictError,
    SiteFilingValidationError,
    SiteVersionResolution,
    StaleFilingVersionError,
    MODE_CENTRAL_DEFAULT,
    MODE_FILED_CURRENT,
    MODE_LEGACY_DEFER,
    MODE_LEGACY_UNAFFECTED,
    MODE_NO_CENTRAL_EFFECTIVE,
    MODE_NO_USABLE_FILING,
    MODE_VOID_FALLBACK,
)
from .impact import ConditionImpactAnalyzer


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class SiteEthicsFilingService:
    """分中心伦理备案台账：备案登记、暂停/撤回乐观锁状态机与站点适用版本裁定。

    与总中心修订库共享同一 SQLite 文件但使用独立表；每次问答都从库内读取最新
    备案状态，因此暂停/撤回提交后，并发或后续问答立即按新状态召回。
    """

    def __init__(
        self,
        db_path: str | Path,
        amend_vault: ProtocolAmendVaultService,
        impact_analyzer: ConditionImpactAnalyzer | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.amend_vault = amend_vault
        self.impact_analyzer = impact_analyzer or ConditionImpactAnalyzer()
        self._initialize_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            with conn:
                yield conn
        finally:
            conn.close()

    def _initialize_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS site_ethics_filings (
                    filing_id TEXT PRIMARY KEY,
                    protocol_id TEXT NOT NULL,
                    site_id TEXT NOT NULL,
                    amendment_id TEXT NOT NULL,
                    filing_no TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL,
                    revision_digest TEXT NOT NULL,
                    filed_at_utc TEXT NOT NULL,
                    filed_epoch INTEGER NOT NULL,
                    version INTEGER NOT NULL DEFAULT 1,
                    status_changed_at_utc TEXT,
                    status_changed_epoch INTEGER,
                    reason TEXT NOT NULL DEFAULT '',
                    note TEXT NOT NULL DEFAULT '',
                    updated_at_utc TEXT NOT NULL,
                    UNIQUE (protocol_id, site_id, amendment_id)
                );

                CREATE INDEX IF NOT EXISTS idx_site_filings_lookup
                    ON site_ethics_filings (protocol_id, site_id, status);

                CREATE TABLE IF NOT EXISTS site_filing_audit_events (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    filing_id TEXT NOT NULL,
                    action TEXT NOT NULL,
                    old_status TEXT,
                    new_status TEXT NOT NULL,
                    old_version INTEGER NOT NULL,
                    new_version INTEGER NOT NULL,
                    created_at_utc TEXT NOT NULL,
                    detail_json TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_site_filing_audit_filing
                    ON site_filing_audit_events (filing_id, event_id);
                """
            )

    # ------------------------------------------------------------------
    # 备案登记（重试幂等，绝不覆盖既有备案绑定的修订正文指纹）
    # ------------------------------------------------------------------
    def register_filing(
        self,
        protocol_id: str,
        site_id: str,
        amendment_id: str,
        filing_no: str = "",
        filed_at: str = "",
        note: str = "",
        filing_id: str | None = None,
    ) -> tuple[SiteEthicsFiling, bool]:
        protocol_id = str(protocol_id).strip()
        site_id = str(site_id).strip()
        amendment_id = str(amendment_id).strip()
        if not protocol_id or not site_id or not amendment_id:
            raise SiteFilingValidationError(
                "protocol_id, site_id and amendment_id are required for site filing"
            )
        amendment = self.amend_vault.get_amendment(protocol_id, amendment_id)
        if amendment is None:
            raise SiteFilingValidationError(
                f"Cannot file unknown amendment '{amendment_id}' for protocol '{protocol_id}': "
                "ingest the central ethics amendment first"
            )
        filed_utc, filed_epoch = (
            normalize_to_utc(filed_at) if str(filed_at).strip() else (_utc_now_iso(), int(datetime.now(timezone.utc).timestamp()))
        )
        now_iso = _utc_now_iso()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            existing = conn.execute(
                """
                SELECT * FROM site_ethics_filings
                WHERE protocol_id = ? AND site_id = ? AND amendment_id = ?
                """,
                (protocol_id, site_id, amendment_id),
            ).fetchone()
            if existing is not None:
                existing_filing = self._row_to_filing(existing)
                if existing_filing.revision_digest != amendment.revision_digest:
                    raise SiteFilingConflictError(
                        f"Filing for {protocol_id}/{site_id}/{amendment_id} is pinned to revision "
                        f"digest {existing_filing.revision_digest}, cannot re-register against "
                        f"different body digest {amendment.revision_digest}; amendment bodies are immutable"
                    )
                if existing_filing.status == FILING_STATUS_FILED:
                    # 同载荷重试：原样返回既有备案，不写任何字段、不新增流水。
                    return existing_filing, False
                raise SiteFilingConflictError(
                    f"Filing {existing_filing.filing_id} for {amendment_id} is already "
                    f"{existing_filing.status}; use /api/v1/site-filings/update with its "
                    f"current version to change status"
                )

            new_filing_id = (filing_id or f"FIL-{uuid.uuid4().hex[:12].upper()}").strip()
            if not new_filing_id:
                raise SiteFilingValidationError("filing_id must not be empty")
            conn.execute(
                """
                INSERT INTO site_ethics_filings (
                    filing_id, protocol_id, site_id, amendment_id, filing_no, status,
                    revision_digest, filed_at_utc, filed_epoch, version,
                    status_changed_at_utc, status_changed_epoch, reason, note, updated_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?)
                """,
                (
                    new_filing_id,
                    protocol_id,
                    site_id,
                    amendment_id,
                    str(filing_no).strip(),
                    FILING_STATUS_FILED,
                    amendment.revision_digest,
                    filed_utc,
                    filed_epoch,
                    filed_utc,
                    filed_epoch,
                    "",
                    str(note).strip(),
                    now_iso,
                ),
            )
            conn.execute(
                """
                INSERT INTO site_filing_audit_events (
                    filing_id, action, old_status, new_status, old_version, new_version,
                    created_at_utc, detail_json
                ) VALUES (?, 'REGISTER_FILED', NULL, ?, 0, 1, ?, ?)
                """,
                (
                    new_filing_id,
                    FILING_STATUS_FILED,
                    now_iso,
                    json.dumps(
                        {
                            "filing_no": str(filing_no).strip(),
                            "filed_at_utc": filed_utc,
                            "revision_digest": amendment.revision_digest,
                            "note": str(note).strip(),
                        },
                        ensure_ascii=False,
                    ),
                ),
            )
        created_filing = self.get_filing(new_filing_id)
        if created_filing is None:
            raise SiteFilingValidationError(f"Filing '{new_filing_id}' missing after insert")
        return created_filing, True

    def file_amendment(self, **kwargs: Any) -> SiteEthicsFiling:
        filing, _created = self.register_filing(**kwargs)
        return filing

    # ------------------------------------------------------------------
    # 暂停 / 撤回 / 恢复（乐观锁 + 审计流水）
    # ------------------------------------------------------------------
    def update_filing_status(
        self,
        new_status: str,
        expected_version: int,
        filing_id: str | None = None,
        protocol_id: str | None = None,
        site_id: str | None = None,
        amendment_id: str | None = None,
        updated_at: str = "",
        reason: str = "",
    ) -> SiteEthicsFiling:
        target = str(new_status).strip().upper()
        if target not in VALID_FILING_STATUSES:
            raise SiteFilingValidationError(
                f"Unsupported filing status '{new_status}'; expected one of: "
                f"{', '.join(sorted(VALID_FILING_STATUSES))}"
            )
        try:
            expected_version_int = int(expected_version)
        except (TypeError, ValueError) as exc:
            raise SiteFilingValidationError("expected_version must be an integer") from exc
        timestamp_utc, timestamp_epoch = (
            normalize_to_utc(updated_at) if str(updated_at).strip() else (_utc_now_iso(), int(datetime.now(timezone.utc).timestamp()))
        )
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            row = self._select_filing_row(
                conn,
                filing_id=filing_id,
                protocol_id=protocol_id,
                site_id=site_id,
                amendment_id=amendment_id,
            )
            if row is None:
                raise SiteFilingValidationError(
                    "Site filing not found; provide filing_id or protocol_id+site_id+amendment_id"
                )
            current_version = int(row["version"])
            filing_id_value = str(row["filing_id"])
            if current_version != expected_version_int:
                raise StaleFilingVersionError(
                    filing_id=filing_id_value,
                    expected_version=expected_version_int,
                    actual_version=current_version,
                )
            old_status = str(row["status"])
            next_version = current_version + 1
            cursor = conn.execute(
                """
                UPDATE site_ethics_filings
                SET status = ?, version = ?, status_changed_at_utc = ?,
                    status_changed_epoch = ?, reason = ?, updated_at_utc = ?
                WHERE filing_id = ? AND version = ?
                """,
                (
                    target,
                    next_version,
                    timestamp_utc,
                    timestamp_epoch,
                    str(reason).strip(),
                    timestamp_utc,
                    filing_id_value,
                    expected_version_int,
                ),
            )
            if cursor.rowcount != 1:
                raise StaleFilingVersionError(
                    filing_id=filing_id_value,
                    expected_version=expected_version_int,
                    actual_version=current_version,
                )
            action = {
                FILING_STATUS_SUSPENDED: "SUSPEND_FILING",
                FILING_STATUS_WITHDRAWN: "WITHDRAW_FILING",
                FILING_STATUS_FILED: "RESTORE_FILING",
            }[target]
            conn.execute(
                """
                INSERT INTO site_filing_audit_events (
                    filing_id, action, old_status, new_status, old_version, new_version,
                    created_at_utc, detail_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    filing_id_value,
                    action,
                    old_status,
                    target,
                    current_version,
                    next_version,
                    timestamp_utc,
                    json.dumps({"reason": str(reason).strip()}, ensure_ascii=False),
                ),
            )
        updated = self.get_filing(filing_id_value)
        if updated is None:
            raise SiteFilingValidationError(f"Filing '{filing_id_value}' missing after update")
        return updated

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------
    @staticmethod
    def _row_to_filing(row: sqlite3.Row) -> SiteEthicsFiling:
        return SiteEthicsFiling(
            filing_id=str(row["filing_id"]),
            protocol_id=str(row["protocol_id"]),
            site_id=str(row["site_id"]),
            amendment_id=str(row["amendment_id"]),
            filing_no=str(row["filing_no"]),
            status=str(row["status"]),
            revision_digest=str(row["revision_digest"]),
            filed_at_utc=str(row["filed_at_utc"]),
            filed_epoch=int(row["filed_epoch"]),
            version=int(row["version"]),
            status_changed_at_utc=str(row["status_changed_at_utc"]) if row["status_changed_at_utc"] is not None else None,
            status_changed_epoch=int(row["status_changed_epoch"]) if row["status_changed_epoch"] is not None else None,
            reason=str(row["reason"]),
            note=str(row["note"]),
            updated_at_utc=str(row["updated_at_utc"]),
        )

    @staticmethod
    def _select_filing_row(
        conn: sqlite3.Connection,
        filing_id: str | None,
        protocol_id: str | None,
        site_id: str | None,
        amendment_id: str | None,
    ) -> sqlite3.Row | None:
        if filing_id and str(filing_id).strip():
            return conn.execute(
                "SELECT * FROM site_ethics_filings WHERE filing_id = ?",
                (str(filing_id).strip(),),
            ).fetchone()
        if protocol_id and site_id and amendment_id:
            return conn.execute(
                """
                SELECT * FROM site_ethics_filings
                WHERE protocol_id = ? AND site_id = ? AND amendment_id = ?
                """,
                (str(protocol_id).strip(), str(site_id).strip(), str(amendment_id).strip()),
            ).fetchone()
        return None

    def get_filing(self, filing_id: str) -> SiteEthicsFiling | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM site_ethics_filings WHERE filing_id = ?",
                (filing_id,),
            ).fetchone()
        return self._row_to_filing(row) if row is not None else None

    def get_filing_for_amendment(
        self, protocol_id: str, site_id: str, amendment_id: str
    ) -> SiteEthicsFiling | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM site_ethics_filings
                WHERE protocol_id = ? AND site_id = ? AND amendment_id = ?
                """,
                (protocol_id, site_id, amendment_id),
            ).fetchone()
        return self._row_to_filing(row) if row is not None else None

    def list_filings(
        self,
        protocol_id: str | None = None,
        site_id: str | None = None,
        status: str | None = None,
    ) -> list[SiteEthicsFiling]:
        clauses: list[str] = []
        params: list[Any] = []
        if protocol_id:
            clauses.append("protocol_id = ?")
            params.append(protocol_id)
        if site_id:
            clauses.append("site_id = ?")
            params.append(site_id)
        if status:
            clauses.append("status = ?")
            params.append(str(status).strip().upper())
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM site_ethics_filings {where_sql}
                ORDER BY protocol_id, site_id, filed_epoch ASC, amendment_id
                """,
                params,
            ).fetchall()
        return [self._row_to_filing(row) for row in rows]

    def list_audit_events(self, filing_id: str) -> list[FilingAuditEvent]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM site_filing_audit_events WHERE filing_id = ? ORDER BY event_id ASC",
                (filing_id,),
            ).fetchall()
        return [
            FilingAuditEvent(
                event_id=int(row["event_id"]),
                filing_id=str(row["filing_id"]),
                action=str(row["action"]),
                old_status=str(row["old_status"]) if row["old_status"] is not None else None,
                new_status=str(row["new_status"]),
                old_version=int(row["old_version"]),
                new_version=int(row["new_version"]),
                created_at_utc=str(row["created_at_utc"]),
                detail_json=str(row["detail_json"]),
            )
            for row in rows
        ]

    def compute_filing_digest(self, protocol_id: str, site_id: str) -> str:
        """缓存指纹分量：任一备案状态/版本/绑定修订变化即改变缓存键。"""
        filings = self.list_filings(protocol_id=protocol_id, site_id=site_id)
        payload = [
            {
                "amendment_id": item.amendment_id,
                "status": item.status,
                "version": item.version,
                "revision_digest": item.revision_digest,
                "filed_epoch": item.filed_epoch,
                "status_changed_epoch": item.status_changed_epoch,
            }
            for item in sorted(filings, key=lambda f: f.amendment_id)
        ]
        canonical = json.dumps(
            {"protocol_id": protocol_id, "site_id": site_id, "filings": payload},
            sort_keys=True,
            ensure_ascii=False,
        ).encode("utf-8")
        return hashlib.sha256(canonical).hexdigest()[:16]

    def load_seed_payload(self, payload: dict[str, Any]) -> int:
        count = 0
        for item in payload.get("filings", []):
            try:
                self.register_filing(
                    protocol_id=str(item["protocol_id"]),
                    site_id=str(item["site_id"]),
                    amendment_id=str(item["amendment_id"]),
                    filing_no=str(item.get("filing_no", "")),
                    filed_at=str(item.get("filed_at", "")),
                    note=str(item.get("note", "")),
                    filing_id=str(item["filing_id"]) if item.get("filing_id") else None,
                )
            except SiteFilingConflictError:
                # 重复播种（如容器重启/再次回放样本）时，运行期已暂停/撤回或绑定不同
                # 指纹的备案状态必须原样保留，种子数据不得覆盖治理状态。
                continue
            count += 1
        return count

    # ------------------------------------------------------------------
    # 核心裁定：站点适用修订 + 条件级变更影响
    # ------------------------------------------------------------------
    def resolve_site_version(
        self,
        protocol_id: str,
        site_id: str,
        as_of_timestamp: str,
        query_text: str = "",
    ) -> SiteVersionResolution:
        as_of_utc, as_of_epoch = normalize_to_utc(as_of_timestamp)
        central = self.amend_vault.get_effective_snapshot(protocol_id, as_of_utc)
        filings = self.list_filings(protocol_id=protocol_id, site_id=site_id)
        filing_by_amendment = {f.amendment_id: f for f in filings}
        filing_digest = self.compute_filing_digest(protocol_id, site_id)

        status_map: dict[str, str] = {}
        voided: list[SiteEthicsFiling] = []
        for filing in filings:
            effective_status = filing.effective_status_at(as_of_epoch)
            status_map[filing.amendment_id] = effective_status
            if effective_status in (FILING_STATUS_SUSPENDED, FILING_STATUS_WITHDRAWN):
                voided.append(filing)

        # 该中心在本方案下没有任何备案记录：保持既有“总中心生效快照直接检索”行为。
        if not filings:
            return SiteVersionResolution(
                protocol_id=protocol_id,
                site_id=site_id,
                as_of_utc=as_of_utc,
                as_of_epoch=as_of_epoch,
                mode=MODE_CENTRAL_DEFAULT,
                basis_code=MODE_CENTRAL_DEFAULT,
                basis_reason=(
                    f"该中心在方案 {protocol_id} 下暂无分中心伦理备案记录，"
                    f"按总中心 {central.active_amendment.amendment_id if central.active_amendment else '无'} "
                    "生效修订直接检索作答。"
                ),
                filing_digest=filing_digest,
                central_amendment_id=central.active_amendment.amendment_id if central.active_amendment else None,
                central_ethics_approval_no=central.active_amendment.ethics_approval_no if central.active_amendment else None,
                central_revision_digest=central.revision_digest,
                adopted_amendment_id=central.active_amendment.amendment_id if central.active_amendment else None,
                adopted_ethics_approval_no=central.active_amendment.ethics_approval_no if central.active_amendment else None,
                adopted_revision_digest=central.revision_digest,
                adopted_snapshot=central,
                filing_status_by_amendment=status_map,
            )

        if central.active_amendment is None:
            return SiteVersionResolution(
                protocol_id=protocol_id,
                site_id=site_id,
                as_of_utc=as_of_utc,
                as_of_epoch=as_of_epoch,
                mode=MODE_NO_CENTRAL_EFFECTIVE,
                basis_code=MODE_NO_CENTRAL_EFFECTIVE,
                basis_reason=f"所查时刻 {as_of_utc} 总中心尚无生效伦理修订，未引用任何未生效草案。",
                filing_digest=filing_digest,
                central_amendment_id=None,
                central_ethics_approval_no=None,
                central_revision_digest=central.revision_digest,
                adopted_amendment_id=None,
                adopted_ethics_approval_no=None,
                adopted_revision_digest=central.revision_digest,
                adopted_snapshot=central,
                filing_status_by_amendment=status_map,
            )

        central_amendment = central.active_amendment
        central_id = central_amendment.amendment_id
        central_filing = filing_by_amendment.get(central_id)
        central_effective_status = status_map.get(central_id)

        # 有效生效链（旧→新），仅包含截至 as_of 已生效的总中心修订。
        chain_ids = tuple(central.superseded_amendment_ids) + (central_id,)
        chain_amendments: dict[str, Any] = {}
        for amend_id in chain_ids:
            amendment = self.amend_vault.get_amendment(protocol_id, amend_id)
            if amendment is not None:
                chain_amendments[amend_id] = amendment

        # 本中心在 as_of 时刻仍有效（FILED 且备案时间已到）的备案候选，新→旧。
        valid_candidates: list[tuple[Any, SiteEthicsFiling]] = []
        for amend_id in reversed(chain_ids):
            filing = filing_by_amendment.get(amend_id)
            if filing is None:
                continue
            if filing.effective_status_at(as_of_epoch) == FILING_STATUS_FILED:
                amendment = chain_amendments.get(amend_id)
                if amendment is not None:
                    valid_candidates.append((amendment, filing))

        def snapshot_for(amendment: Any) -> EffectiveProtocolSnapshot:
            older_ids = tuple(
                aid for aid in chain_ids
                if chain_amendments.get(aid) is not None
                and chain_amendments[aid].effective_epoch < amendment.effective_epoch
            )
            return EffectiveProtocolSnapshot(
                protocol_id=protocol_id,
                as_of_utc=as_of_utc,
                as_of_epoch=as_of_epoch,
                active_amendment=amendment,
                superseded_amendment_ids=older_ids,
                excluded_future_amendment_ids=central.excluded_future_amendment_ids,
                clauses=amendment.clauses,
            )

        # 情形 A：总中心新版已在本中心完成有效备案 → 直接采用新版。
        if central_effective_status == FILING_STATUS_FILED and central_filing is not None:
            return SiteVersionResolution(
                protocol_id=protocol_id,
                site_id=site_id,
                as_of_utc=as_of_utc,
                as_of_epoch=as_of_epoch,
                mode=MODE_FILED_CURRENT,
                basis_code=MODE_FILED_CURRENT,
                basis_reason=(
                    f"总中心现行修订 {central_id}（伦理批件 {central_amendment.ethics_approval_no}，"
                    f"生效 {central_amendment.effective_at_utc}）已在本中心完成伦理备案"
                    f"（备案号 {central_filing.filing_no or central_filing.filing_id}，"
                    f"备案时间 {central_filing.filed_at_utc}，备案指纹 {central_filing.revision_digest}），"
                    f"故采用 {central_id} 正文检索与引证。"
                ),
                filing_digest=filing_digest,
                central_amendment_id=central_id,
                central_ethics_approval_no=central_amendment.ethics_approval_no,
                central_revision_digest=central_amendment.revision_digest,
                adopted_amendment_id=central_id,
                adopted_ethics_approval_no=central_amendment.ethics_approval_no,
                adopted_revision_digest=central_amendment.revision_digest,
                adopted_snapshot=central,
                adopted_filing=central_filing,
                central_filing=central_filing,
                filing_status_by_amendment=status_map,
            )

        # 情形 B：总中心新版的本中心备案被暂停/撤回（并发状态变更）→ 该修订立即退出召回，
        # 回落到本中心仍有效备案的最近旧版；旧引文由 expiry 检查器按备案作废原因失效。
        if central_effective_status in (FILING_STATUS_SUSPENDED, FILING_STATUS_WITHDRAWN) and central_filing is not None:
            voided_action = "暂停" if central_effective_status == FILING_STATUS_SUSPENDED else "撤回"
            if valid_candidates:
                legacy_amendment, legacy_filing = valid_candidates[0]
                return SiteVersionResolution(
                    protocol_id=protocol_id,
                    site_id=site_id,
                    as_of_utc=as_of_utc,
                    as_of_epoch=as_of_epoch,
                    mode=MODE_VOID_FALLBACK,
                    basis_code=MODE_VOID_FALLBACK,
                    basis_reason=(
                        f"本中心对总中心新版 {central_id} 的伦理备案（{central_filing.filing_no or central_filing.filing_id}）"
                        f"已于 {central_filing.status_changed_at_utc} 被{voided_action}"
                        f"（原因：{central_filing.reason or '未填写'}），{central_id} 立即退出召回且其旧引文同时失效；"
                        f"改采本中心仍有效备案的上一修订 {legacy_amendment.amendment_id}"
                        f"（备案号 {legacy_filing.filing_no or legacy_filing.filing_id}，"
                        f"备案时间 {legacy_filing.filed_at_utc}）。"
                    ),
                    filing_digest=filing_digest,
                    central_amendment_id=central_id,
                    central_ethics_approval_no=central_amendment.ethics_approval_no,
                    central_revision_digest=central_amendment.revision_digest,
                    adopted_amendment_id=legacy_amendment.amendment_id,
                    adopted_ethics_approval_no=legacy_amendment.ethics_approval_no,
                    adopted_revision_digest=legacy_amendment.revision_digest,
                    adopted_snapshot=snapshot_for(legacy_amendment),
                    adopted_filing=legacy_filing,
                    central_filing=central_filing,
                    pending_amendment_id=None,
                    voided_filings=tuple(voided),
                    filing_status_by_amendment=status_map,
                )
            return self._no_usable_resolution(
                protocol_id=protocol_id, site_id=site_id, as_of_utc=as_of_utc,
                as_of_epoch=as_of_epoch, filing_digest=filing_digest,
                central=central, central_filing=central_filing, voided=tuple(voided),
                status_map=status_map,
                reason=(
                    f"本中心对现行总中心修订 {central_id} 的备案已被{voided_action}，"
                    "且没有其他仍有效的分中心备案版本可沿用；为避免引用已作废修订，暂缓作答。"
                ),
            )

        # 情形 C：总中心新版已生效但本中心尚未备案（无 FILED 记录；可能存在未来备案时间）。
        if valid_candidates:
            legacy_amendment, legacy_filing = valid_candidates[0]
            impact = self.impact_analyzer.analyze(
                protocol_id=protocol_id,
                legacy_amendment=legacy_amendment,
                central_amendment=central_amendment,
                query_text=query_text or "",
            )
            if impact.query_touches_change:
                condition_labels = "、".join(
                    sorted({c.label for c in impact.condition_changes if c.condition_key in set(impact.touched_condition_keys)})
                ) or "相关筛选条件"
                return SiteVersionResolution(
                    protocol_id=protocol_id,
                    site_id=site_id,
                    as_of_utc=as_of_utc,
                    as_of_epoch=as_of_epoch,
                    mode=MODE_LEGACY_DEFER,
                    basis_code=MODE_LEGACY_DEFER,
                    basis_reason=(
                        f"总中心新版 {central_id}（批件 {central_amendment.ethics_approval_no}）已生效，"
                        f"但本中心尚未完成该版伦理备案；追问涉及 {legacy_amendment.amendment_id}→{central_id} "
                        f"之间发生变化的筛选条件（{condition_labels}；命中条款 "
                        f"{', '.join(impact.touched_clause_ids)}）。旧版 {legacy_amendment.amendment_id} "
                        "可能遗漏新版新增或收紧的排除条件，按分中心备案规程裁定暂缓作答，"
                        f"请先完成 {central_id} 备案后重试；未受变更影响的问法仍可按旧版查询。"
                    ),
                    filing_digest=filing_digest,
                    central_amendment_id=central_id,
                    central_ethics_approval_no=central_amendment.ethics_approval_no,
                    central_revision_digest=central_amendment.revision_digest,
                    adopted_amendment_id=legacy_amendment.amendment_id,
                    adopted_ethics_approval_no=legacy_amendment.ethics_approval_no,
                    adopted_revision_digest=legacy_amendment.revision_digest,
                    adopted_snapshot=snapshot_for(legacy_amendment),
                    adopted_filing=legacy_filing,
                    central_filing=central_filing,
                    pending_amendment_id=central_id,
                    voided_filings=tuple(voided),
                    filing_status_by_amendment=status_map,
                    impact=impact,
                    defer=True,
                    decision_code=DECISION_SITE_FILING_PENDING,
                )

            return SiteVersionResolution(
                protocol_id=protocol_id,
                site_id=site_id,
                as_of_utc=as_of_utc,
                as_of_epoch=as_of_epoch,
                mode=MODE_LEGACY_UNAFFECTED,
                basis_code=MODE_LEGACY_UNAFFECTED,
                basis_reason=(
                    f"总中心新版 {central_id} 已生效但本中心尚未备案；经条件级比对，追问涉及的筛选条件"
                    f"与 {legacy_amendment.amendment_id}→{central_id} 的变更（"
                    f"{', '.join(impact.changed_clause_ids) or '无'}）无涉，"
                    f"故沿用本中心已备案旧版 {legacy_amendment.amendment_id}"
                    f"（备案号 {legacy_filing.filing_no or legacy_filing.filing_id}，"
                    f"备案时间 {legacy_filing.filed_at_utc}，指纹 {legacy_filing.revision_digest}）作答。"
                ),
                filing_digest=filing_digest,
                central_amendment_id=central_id,
                central_ethics_approval_no=central_amendment.ethics_approval_no,
                central_revision_digest=central_amendment.revision_digest,
                adopted_amendment_id=legacy_amendment.amendment_id,
                adopted_ethics_approval_no=legacy_amendment.ethics_approval_no,
                adopted_revision_digest=legacy_amendment.revision_digest,
                adopted_snapshot=snapshot_for(legacy_amendment),
                adopted_filing=legacy_filing,
                central_filing=central_filing,
                pending_amendment_id=central_id,
                voided_filings=tuple(voided),
                filing_status_by_amendment=status_map,
                impact=impact,
            )

        # 情形 D：有备案记录但 as_of 时刻没有任何有效备案版本。
        return self._no_usable_resolution(
            protocol_id=protocol_id, site_id=site_id, as_of_utc=as_of_utc,
            as_of_epoch=as_of_epoch, filing_digest=filing_digest,
            central=central, central_filing=central_filing, voided=tuple(voided),
            status_map=status_map,
            reason=(
                f"本中心在方案 {protocol_id} 下虽有备案记录，但在 {as_of_utc} 没有任何仍有效的"
                f"分中心备案版本（总中心现行 {central_id} 尚未备案或备案已暂停/撤回），"
                "无法确定可引用的本地适用修订，暂缓作答。"
            ),
        )

    def _no_usable_resolution(
        self,
        protocol_id: str,
        site_id: str,
        as_of_utc: str,
        as_of_epoch: int,
        filing_digest: str,
        central: EffectiveProtocolSnapshot,
        central_filing: SiteEthicsFiling | None,
        voided: tuple[SiteEthicsFiling, ...],
        status_map: dict[str, str],
        reason: str,
    ) -> SiteVersionResolution:
        central_amendment = central.active_amendment
        return SiteVersionResolution(
            protocol_id=protocol_id,
            site_id=site_id,
            as_of_utc=as_of_utc,
            as_of_epoch=as_of_epoch,
            mode=MODE_NO_USABLE_FILING,
            basis_code=MODE_NO_USABLE_FILING,
            basis_reason=reason,
            filing_digest=filing_digest,
            central_amendment_id=central_amendment.amendment_id if central_amendment else None,
            central_ethics_approval_no=central_amendment.ethics_approval_no if central_amendment else None,
            central_revision_digest=central.revision_digest,
            adopted_amendment_id=None,
            adopted_ethics_approval_no=None,
            adopted_revision_digest=central.revision_digest,
            adopted_snapshot=None,
            central_filing=central_filing,
            pending_amendment_id=central_amendment.amendment_id if central_amendment else None,
            voided_filings=voided,
            filing_status_by_amendment=status_map,
            defer=True,
            decision_code=DECISION_SITE_NO_EFFECTIVE_FILING,
        )
