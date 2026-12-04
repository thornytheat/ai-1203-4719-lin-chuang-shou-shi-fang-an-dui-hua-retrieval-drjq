"""Compatibility alias for :mod:`clinical_trial_rag.site_ethics_filing`.

The canonical module is ``site_ethics_filing`` (M8); this package re-exports
the same public surface under the shorter ``site_filing`` name so callers and
tests using either naming convention resolve to the same implementation.
"""

from __future__ import annotations

from clinical_trial_rag.site_ethics_filing import (  # noqa: F401
    ChangeImpactReport,
    ConditionChange,
    ConditionImpactAnalyzer,
    DECISION_SITE_FILING_PENDING,
    DECISION_SITE_NO_EFFECTIVE_FILING,
    FILING_STATUS_FILED,
    FILING_STATUS_SUSPENDED,
    FILING_STATUS_WITHDRAWN,
    FilingAuditEvent,
    SiteEthicsFiling,
    SiteEthicsFilingService,
    SiteFilingConflictError,
    SiteFilingValidationError,
    SiteVersionResolution,
    StaleFilingVersionError,
    VALID_FILING_STATUSES,
)

__all__ = [
    "ConditionImpactAnalyzer",
    "ChangeImpactReport",
    "ConditionChange",
    "DECISION_SITE_FILING_PENDING",
    "DECISION_SITE_NO_EFFECTIVE_FILING",
    "FILING_STATUS_FILED",
    "FILING_STATUS_SUSPENDED",
    "FILING_STATUS_WITHDRAWN",
    "FilingAuditEvent",
    "SiteEthicsFiling",
    "SiteEthicsFilingService",
    "SiteFilingConflictError",
    "SiteFilingValidationError",
    "SiteVersionResolution",
    "StaleFilingVersionError",
    "VALID_FILING_STATUSES",
]
