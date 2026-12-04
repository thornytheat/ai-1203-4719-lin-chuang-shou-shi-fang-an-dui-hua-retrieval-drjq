from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from clinical_trial_rag.protocol_amend_vault import EffectiveProtocolSnapshot


class SiteFilingValidationError(ValueError):
    """Raised when a sub-center ethics filing payload or transition fails validation."""


class SiteFilingConflictError(SiteFilingValidationError):
    """Raised when a filing identity is reused with a different pinned revision/state."""


class StaleFilingVersionError(RuntimeError):
    """Raised when a filing status transition uses an outdated optimistic-lock version."""

    def __init__(self, filing_id: str, expected_version: int, actual_version: int) -> None:
        self.filing_id = filing_id
        self.expected_version = expected_version
        self.actual_version = actual_version
        super().__init__(
            f"Stale version for site filing '{filing_id}': "
            f"expected v{expected_version}, actual v{actual_version}"
        )


#: 分中心伦理备案状态机。
FILING_STATUS_FILED = "FILED"
FILING_STATUS_SUSPENDED = "SUSPENDED"
FILING_STATUS_WITHDRAWN = "WITHDRAWN"
VALID_FILING_STATUSES = frozenset(
    {FILING_STATUS_FILED, FILING_STATUS_SUSPENDED, FILING_STATUS_WITHDRAWN}
)
#: 状态变更在 as_of 时刻尚未生效（例如备案时间晚于提问时刻）。
FILING_STATUS_PENDING_AT_AS_OF = "PENDING_AT_AS_OF"

#: 问答裁定模式（同时作为回执 basis_code）。
MODE_CENTRAL_DEFAULT = "CENTRAL_DEFAULT_NO_SITE_FILING"
MODE_FILED_CURRENT = "SITE_FILED_CURRENT"
MODE_LEGACY_UNAFFECTED = "SITE_LEGACY_FILED_UNAFFECTED"
MODE_LEGACY_DEFER = "SITE_LEGACY_FILED_CHANGED_CONDITION_DEFER"
MODE_VOID_FALLBACK = "SITE_FILING_VOID_FALLBACK"
MODE_NO_USABLE_FILING = "SITE_NO_USABLE_FILING"
MODE_NO_CENTRAL_EFFECTIVE = "NO_CENTRAL_EFFECTIVE_AMENDMENT"

#: 新增问答决策码（写入台账 decision_code 与 brief.decision_code）。
DECISION_SITE_FILING_PENDING = "SITE_FILING_PENDING_CHANGED_CONDITION"
DECISION_SITE_NO_EFFECTIVE_FILING = "SITE_NO_EFFECTIVE_SITE_FILING"


@dataclass(frozen=True)
class SiteEthicsFiling:
    """一条分中心对某个总中心伦理修订的本地备案记录。

    备案通过 ``revision_digest`` 与修订正文指纹绑定：正文不可变，备案引用的
    修订版本因此可被精确复核。
    """

    filing_id: str
    protocol_id: str
    site_id: str
    amendment_id: str
    filing_no: str
    status: str
    revision_digest: str
    filed_at_utc: str
    filed_epoch: int
    version: int = 1
    status_changed_at_utc: str | None = None
    status_changed_epoch: int | None = None
    reason: str = ""
    note: str = ""
    updated_at_utc: str = ""

    def __post_init__(self) -> None:
        if not self.filing_id.strip():
            raise SiteFilingValidationError("filing_id is required")
        if not self.protocol_id.strip() or not self.site_id.strip() or not self.amendment_id.strip():
            raise SiteFilingValidationError(
                "protocol_id, site_id and amendment_id are required for a site ethics filing"
            )
        if self.status not in VALID_FILING_STATUSES:
            raise SiteFilingValidationError(
                f"Unsupported filing status '{self.status}'; "
                f"expected one of: {', '.join(sorted(VALID_FILING_STATUSES))}"
            )
        if self.filed_epoch <= 0:
            raise SiteFilingValidationError("filed_epoch must be a positive UTC epoch")

    def effective_status_at(self, as_of_epoch: int) -> str:
        """Return the filing status that was in force at ``as_of_epoch`` (time-cut safe)."""
        if self.filed_epoch > as_of_epoch:
            return FILING_STATUS_PENDING_AT_AS_OF
        if self.status in (FILING_STATUS_SUSPENDED, FILING_STATUS_WITHDRAWN):
            changed = self.status_changed_epoch
            if changed is not None and changed <= as_of_epoch:
                return self.status
        return FILING_STATUS_FILED

    def to_dict(self) -> dict[str, Any]:
        return {
            "filing_id": self.filing_id,
            "protocol_id": self.protocol_id,
            "site_id": self.site_id,
            "amendment_id": self.amendment_id,
            "filing_no": self.filing_no,
            "status": self.status,
            "revision_digest": self.revision_digest,
            "filed_at_utc": self.filed_at_utc,
            "filed_epoch": self.filed_epoch,
            "version": self.version,
            "status_changed_at_utc": self.status_changed_at_utc,
            "status_changed_epoch": self.status_changed_epoch,
            "reason": self.reason,
            "note": self.note,
            "updated_at_utc": self.updated_at_utc,
        }


@dataclass(frozen=True)
class FilingAuditEvent:
    event_id: int
    filing_id: str
    action: str
    old_status: str | None
    new_status: str
    old_version: int
    new_version: int
    created_at_utc: str
    detail_json: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "filing_id": self.filing_id,
            "action": self.action,
            "old_status": self.old_status,
            "new_status": self.new_status,
            "old_version": self.old_version,
            "new_version": self.new_version,
            "created_at_utc": self.created_at_utc,
            "detail": self.detail_json,
        }


@dataclass(frozen=True)
class ConditionChange:
    """单个筛选条件在两个修订版本之间的条件级变化（而非整条款级）。"""

    change_type: str  # THRESHOLD_CHANGED / ADDED_CONDITION / REMOVED_CONDITION / CRITERION_REWORDED
    domain: str  # ELIGIBILITY / OPERATIONAL
    clause_id: str
    condition_key: str
    concept_ids: tuple[str, ...]
    label: str
    old_snippet: str
    new_snippet: str
    old_value: str
    new_value: str
    anchor_terms: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "change_type": self.change_type,
            "domain": self.domain,
            "clause_id": self.clause_id,
            "condition_key": self.condition_key,
            "concept_ids": list(self.concept_ids),
            "label": self.label,
            "old_snippet": self.old_snippet,
            "new_snippet": self.new_snippet,
            "old_value": self.old_value,
            "new_value": self.new_value,
            "anchor_terms": list(self.anchor_terms),
        }


@dataclass(frozen=True)
class ChangeImpactReport:
    """追问文本对旧版→新版筛选条件变更的命中裁定依据。"""

    protocol_id: str
    legacy_amendment_id: str
    central_amendment_id: str
    changed_clause_ids: tuple[str, ...]
    condition_changes: tuple[ConditionChange, ...]
    touched_condition_keys: tuple[str, ...]
    touched_clause_ids: tuple[str, ...]
    matched_query_terms: tuple[str, ...]
    query_touches_change: bool
    eligibility_change_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "protocol_id": self.protocol_id,
            "legacy_amendment_id": self.legacy_amendment_id,
            "central_amendment_id": self.central_amendment_id,
            "changed_clause_ids": list(self.changed_clause_ids),
            "condition_changes": [item.to_dict() for item in self.condition_changes],
            "touched_condition_keys": list(self.touched_condition_keys),
            "touched_clause_ids": list(self.touched_clause_ids),
            "matched_query_terms": list(self.matched_query_terms),
            "query_touches_change": self.query_touches_change,
            "eligibility_change_count": self.eligibility_change_count,
        }


@dataclass(frozen=True)
class SiteVersionResolution:
    """分中心在某一时刻对某方案应适用修订的完整裁定结果。

    ``adopted_snapshot`` 是实际送入检索器的时间截断快照：可能是总中心新版
    （已备案），也可能是本中心仍有效备案的旧版。``defer=True`` 时编排层不得
    基于旧版正文作答，而应返回暂缓回执。
    """

    protocol_id: str
    site_id: str
    as_of_utc: str
    as_of_epoch: int
    mode: str
    basis_code: str
    basis_reason: str
    filing_digest: str
    central_amendment_id: str | None
    central_ethics_approval_no: str | None
    central_revision_digest: str
    adopted_amendment_id: str | None
    adopted_ethics_approval_no: str | None
    adopted_revision_digest: str
    adopted_snapshot: EffectiveProtocolSnapshot | None
    adopted_filing: SiteEthicsFiling | None = None
    central_filing: SiteEthicsFiling | None = None
    pending_amendment_id: str | None = None
    voided_filings: tuple[SiteEthicsFiling, ...] = field(default_factory=tuple)
    filing_status_by_amendment: dict[str, str] = field(default_factory=dict)
    impact: ChangeImpactReport | None = None
    defer: bool = False
    decision_code: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "protocol_id": self.protocol_id,
            "site_id": self.site_id,
            "as_of_utc": self.as_of_utc,
            "mode": self.mode,
            "basis_code": self.basis_code,
            "basis_reason": self.basis_reason,
            "filing_digest": self.filing_digest,
            "central_active_amendment_id": self.central_amendment_id,
            "central_ethics_approval_no": self.central_ethics_approval_no,
            "central_revision_digest": self.central_revision_digest,
            "adopted_amendment_id": self.adopted_amendment_id,
            "adopted_ethics_approval_no": self.adopted_ethics_approval_no,
            "adopted_revision_digest": self.adopted_revision_digest,
            "adopted_snapshot": self.adopted_snapshot.to_dict() if self.adopted_snapshot else None,
            "adopted_filing": self.adopted_filing.to_dict() if self.adopted_filing else None,
            "central_filing": self.central_filing.to_dict() if self.central_filing else None,
            "pending_amendment_id": self.pending_amendment_id,
            "voided_filings": [item.to_dict() for item in self.voided_filings],
            "filing_status_by_amendment": dict(self.filing_status_by_amendment),
            "impact": self.impact.to_dict() if self.impact else None,
            "defer": self.defer,
            "decision_code": self.decision_code,
        }
