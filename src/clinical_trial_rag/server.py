from __future__ import annotations

import json
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

from .blinded_role_guard import (
    BlindedTier,
    GrantUpdateRequest,
    GrantValidationError,
    StaleGrantVersionError,
)
from .pipeline import ClinicalTrialRagPipeline
from .protocol_amend_vault import AmendmentBodyConflictError, AmendmentValidationError
from .site_ethics_filing import (
    SiteFilingConflictError,
    SiteFilingValidationError,
    StaleFilingVersionError,
)

ROUTE_CATALOG: list[dict[str, str]] = [
    {"method": "GET", "path": "/healthz", "summary": "Liveness, config hash, ACL & ledger integrity summary"},
    {"method": "GET", "path": "/routes", "summary": "List all registered HTTP routes"},
    {"method": "GET", "path": "/api/v1/grants", "summary": "List site blinded role grants"},
    {"method": "POST", "path": "/api/v1/grants/update", "summary": "Optimistic-lock grant update (TRAP-26)"},
    {"method": "GET", "path": "/api/v1/protocols", "summary": "Inspect protocol amendments and effective snapshot"},
    {"method": "POST", "path": "/api/v1/amendments", "summary": "Ingest ethics-approved protocol amendment (idempotent retry; body immutable)"},
    {"method": "GET", "path": "/api/v1/site-filings", "summary": "List sub-center ethics filings (备案/暂停/撤回)"},
    {"method": "POST", "path": "/api/v1/site-filings", "summary": "Register sub-center ethics filing for an amendment (idempotent retry)"},
    {"method": "POST", "path": "/api/v1/site-filings/update", "summary": "Suspend/withdraw/restore site filing with optimistic version lock"},
    {"method": "POST", "path": "/api/v1/site-filings/resolve", "summary": "Dry-run site version adoption and changed-condition ruling for a query"},
    {"method": "POST", "path": "/api/v1/ask", "summary": "Execute multi-turn blinded eligibility retrieval with site filing ruling"},
    {"method": "GET", "path": "/api/v1/audit/integrity", "summary": "Bidirectional ACL & ledger chain integrity audit"},
    {"method": "GET", "path": "/api/v1/ledger", "summary": "List persisted CRC query receipts"},
]

#: 路由别名：兼容不同部署命名习惯，全部指向同一组分中心伦理备案处理器。
SITE_FILING_LIST_PATHS = frozenset(
    {"/api/v1/site-filings", "/api/v1/site-ethics-filings", "/api/v1/ethics-filings", "/api/v1/filings"}
)
SITE_FILING_UPDATE_PATHS = frozenset(
    {
        "/api/v1/site-filings/update",
        "/api/v1/site-ethics-filings/update",
        "/api/v1/ethics-filings/update",
        "/api/v1/filings/update",
    }
)
SITE_FILING_RESOLVE_PATHS = frozenset(
    {
        "/api/v1/site-filings/resolve",
        "/api/v1/site-ethics-filings/resolve",
        "/api/v1/ethics-filings/resolve",
        "/api/v1/filings/resolve",
    }
)


class ClinicalTrialRagHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], pipeline: ClinicalTrialRagPipeline) -> None:
        self.pipeline = pipeline
        super().__init__(server_address, ClinicalTrialRagRequestHandler)


class ClinicalTrialRagRequestHandler(BaseHTTPRequestHandler):
    server: ClinicalTrialRagHTTPServer

    def log_message(self, format: str, *args: object) -> None:
        return

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict[str, Any]:
        raw_len = self.headers.get("Content-Length", "0").strip()
        try:
            content_length = int(raw_len)
        except ValueError as exc:
            raise ValueError("Invalid Content-Length header") from exc
        if content_length <= 0:
            return {}
        raw_bytes = self.rfile.read(content_length)
        parsed = json.loads(raw_bytes.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError("Request body must be a JSON object")
        return parsed

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        query = parse_qs(parsed.query)
        pipeline = self.server.pipeline

        try:
            if path == "/healthz":
                self._send_json(HTTPStatus.OK, pipeline.health_summary())
                return
            if path == "/routes":
                self._send_json(HTTPStatus.OK, {"routes": ROUTE_CATALOG})
                return
            if path == "/api/v1/grants":
                protocol_id = query.get("protocol_id", [None])[0]
                site_id = query.get("site_id", [None])[0]
                grants = pipeline.role_guard.list_grants(protocol_id=protocol_id, site_id=site_id)
                self._send_json(
                    HTTPStatus.OK,
                    {"count": len(grants), "grants": [item.to_dict() for item in grants]},
                )
                return
            if path == "/api/v1/protocols":
                protocol_id = query.get("protocol_id", [""])[0]
                if not protocol_id:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "protocol_id query param is required"})
                    return
                as_of = query.get("as_of", [None])[0]
                amendments = pipeline.amend_vault.list_amendments(protocol_id)
                payload: dict[str, Any] = {
                    "protocol_id": protocol_id,
                    "amendments": [item.to_dict() for item in amendments],
                }
                if as_of:
                    snapshot = pipeline.amend_vault.get_effective_snapshot(protocol_id, as_of)
                    payload["effective_snapshot"] = snapshot.to_dict()
                self._send_json(HTTPStatus.OK, payload)
                return
            if path in SITE_FILING_LIST_PATHS:
                protocol_id = query.get("protocol_id", [None])[0]
                site_id = query.get("site_id", [None])[0]
                status = query.get("status", [None])[0]
                filings = pipeline.site_filings.list_filings(
                    protocol_id=protocol_id, site_id=site_id, status=status
                )
                self._send_json(
                    HTTPStatus.OK,
                    {"count": len(filings), "filings": [item.to_dict() for item in filings]},
                )
                return
            if path == "/api/v1/audit/integrity":
                acl_report = pipeline.role_guard.audit_bidirectional_references()
                ledger_report = pipeline.ledger.verify_ledger_integrity()
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "acl_referential_integrity": acl_report.to_dict(),
                        "ledger_integrity": ledger_report.to_dict(),
                    },
                )
                return
            if path == "/api/v1/ledger":
                session_id = query.get("session_id", [None])[0]
                protocol_id = query.get("protocol_id", [None])[0]
                only_refused = query.get("only_refused", ["false"])[0].lower() in {"1", "true", "yes"}
                receipts = pipeline.ledger.list_receipts(
                    session_id=session_id,
                    protocol_id=protocol_id,
                    only_refused=only_refused,
                )
                self._send_json(
                    HTTPStatus.OK,
                    {"count": len(receipts), "receipts": [item.to_dict() for item in receipts]},
                )
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown route: {path}"})
        except (ValueError, AmendmentValidationError, GrantValidationError) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        pipeline = self.server.pipeline

        try:
            body = self._read_json_body()
            if path == "/api/v1/ask":
                required_fields = ("session_id", "protocol_id", "site_id", "user_id", "query", "asked_at")
                missing = [field for field in required_fields if not str(body.get(field, "")).strip()]
                if missing:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"error": f"Missing required fields: {', '.join(missing)}"},
                    )
                    return
                result = pipeline.ask_turn(
                    session_id=str(body["session_id"]),
                    protocol_id=str(body["protocol_id"]),
                    site_id=str(body["site_id"]),
                    user_id=str(body["user_id"]),
                    query=str(body["query"]),
                    asked_at=str(body["asked_at"]),
                )
                self._send_json(HTTPStatus.OK, result)
                return

            if path == "/api/v1/grants/update":
                raw_tiers = body.get("allowed_tiers")
                parsed_tiers = (
                    tuple(BlindedTier.parse(str(item)) for item in raw_tiers)
                    if isinstance(raw_tiers, list)
                    else None
                )
                request = GrantUpdateRequest(
                    grant_id=str(body.get("grant_id", "")),
                    expected_version=int(body.get("expected_version", 0)),
                    allowed_tiers=parsed_tiers,
                    status=str(body["status"]) if "status" in body and body["status"] is not None else None,
                    role_name=str(body["role_name"]) if "role_name" in body and body["role_name"] is not None else None,
                    updated_at=str(body.get("updated_at", "")),
                )
                updated = pipeline.role_guard.update_grant_optimistic(request)
                self._send_json(HTTPStatus.OK, {"grant": updated.to_dict()})
                return

            if path == "/api/v1/amendments":
                amendment, replayed = pipeline.amend_vault.ingest_amendment_idempotent(
                    protocol_id=str(body.get("protocol_id", "")),
                    amendment_id=str(body.get("amendment_id", "")),
                    ethics_approval_no=str(body.get("ethics_approval_no", "")),
                    effective_at=str(body.get("effective_at", "")),
                    summary=str(body.get("summary", "")),
                    clauses_payload=body.get("clauses", []),
                    supersedes=body.get("supersedes"),
                )
                self._send_json(
                    HTTPStatus.OK if replayed else HTTPStatus.CREATED,
                    {
                        "amendment": amendment.to_dict(),
                        "idempotent_replay": replayed,
                        "body_immutable": True,
                    },
                )
                return

            if path in SITE_FILING_LIST_PATHS:
                registration, created = pipeline.site_filings.register_filing(
                    protocol_id=str(body.get("protocol_id", "")),
                    site_id=str(body.get("site_id", "")),
                    amendment_id=str(body.get("amendment_id", "")),
                    filing_no=str(body.get("filing_no", "")),
                    filed_at=str(body.get("filed_at", "")),
                    note=str(body.get("note", "")),
                    filing_id=str(body["filing_id"]) if body.get("filing_id") else None,
                )
                self._send_json(
                    HTTPStatus.CREATED if created else HTTPStatus.OK,
                    {
                        "filing": registration.to_dict(),
                        "idempotent_replay": not created,
                    },
                )
                return

            if path in SITE_FILING_UPDATE_PATHS:
                updated = pipeline.site_filings.update_filing_status(
                    new_status=str(body.get("status", "")),
                    expected_version=int(body.get("expected_version", 0)),
                    filing_id=str(body["filing_id"]) if body.get("filing_id") else None,
                    protocol_id=str(body["protocol_id"]) if body.get("protocol_id") else None,
                    site_id=str(body["site_id"]) if body.get("site_id") else None,
                    amendment_id=str(body["amendment_id"]) if body.get("amendment_id") else None,
                    updated_at=str(body.get("updated_at", "")),
                    reason=str(body.get("reason", "")),
                )
                self._send_json(HTTPStatus.OK, {"filing": updated.to_dict()})
                return

            if path in SITE_FILING_RESOLVE_PATHS:
                required_resolve = ("protocol_id", "site_id", "query", "asked_at")
                missing_resolve = [
                    field for field in required_resolve if not str(body.get(field, "")).strip()
                ]
                if missing_resolve:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"error": f"Missing required fields: {', '.join(missing_resolve)}"},
                    )
                    return
                resolution = pipeline.site_filings.resolve_site_version(
                    protocol_id=str(body["protocol_id"]),
                    site_id=str(body["site_id"]),
                    as_of_timestamp=str(body["asked_at"]),
                    query_text=str(body["query"]),
                )
                self._send_json(HTTPStatus.OK, {"resolution": resolution.to_dict()})
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown route: {path}"})
        except AmendmentBodyConflictError as exc:
            self._send_json(
                HTTPStatus.CONFLICT,
                {
                    "error": str(exc),
                    "error_code": "AMENDMENT_BODY_IMMUTABLE",
                    "protocol_id": exc.protocol_id,
                    "amendment_id": exc.amendment_id,
                    "existing_digest": exc.existing_digest,
                    "incoming_digest": exc.incoming_digest,
                },
            )
        except SiteFilingConflictError as exc:
            self._send_json(
                HTTPStatus.CONFLICT,
                {"error": str(exc), "error_code": "SITE_FILING_CONFLICT"},
            )
        except StaleFilingVersionError as exc:
            self._send_json(
                HTTPStatus.CONFLICT,
                {
                    "error": str(exc),
                    "error_code": "STALE_FILING_VERSION",
                    "filing_id": exc.filing_id,
                    "expected_version": exc.expected_version,
                    "actual_version": exc.actual_version,
                },
            )
        except StaleGrantVersionError as exc:
            self._send_json(
                HTTPStatus.CONFLICT,
                {
                    "error": str(exc),
                    "error_code": "STALE_GRANT_VERSION",
                    "grant_id": exc.grant_id,
                    "expected_version": exc.expected_version,
                    "actual_version": exc.actual_version,
                },
            )
        except (
            ValueError,
            json.JSONDecodeError,
            AmendmentValidationError,
            GrantValidationError,
            SiteFilingValidationError,
        ) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})


def create_server(host: str, port: int, pipeline: ClinicalTrialRagPipeline) -> ClinicalTrialRagHTTPServer:
    return ClinicalTrialRagHTTPServer((host, port), pipeline)
