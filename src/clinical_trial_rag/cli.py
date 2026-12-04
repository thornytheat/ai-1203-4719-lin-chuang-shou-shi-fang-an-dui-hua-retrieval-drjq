from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Sequence

from .config import load_runtime_config
from .pipeline import ClinicalTrialRagPipeline
from .server import create_server


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="clinical-trial-rag",
        description="Clinical trial blinded eligibility RAG and protocol amendment expiry CLI.",
    )
    parser.add_argument("--data-dir", default=os.environ.get("CTRAG_DATA_DIR", "./data"))
    parser.add_argument("--config-dir", default=os.environ.get("CTRAG_CONFIG_DIR", "./configs"))
    parser.add_argument("--code-version", default=os.environ.get("CTRAG_CODE_VERSION", "2026.12.01"))

    subparsers = parser.add_subparsers(dest="command", required=True)

    init_cmd = subparsers.add_parser("init-db", help="Initialize SQLite WAL database and load sample fixtures.")
    init_cmd.add_argument("--sample-dir", default="./sample_data")

    replay_cmd = subparsers.add_parser("replay-sample", help="Load normal sample bundle and replay CRC multi-turn sessions.")
    replay_cmd.add_argument("--sample-dir", default="./sample_data")
    replay_cmd.add_argument("--export-json", default="")

    dirty_cmd = subparsers.add_parser("audit-dirty", help="Run dirty-data audit cases (TRAP-21/26/42/43/44).")
    dirty_cmd.add_argument("--sample-dir", default="./sample_data")
    dirty_cmd.add_argument("--export-json", default="")

    ask_cmd = subparsers.add_parser("ask", help="Execute a single blinded eligibility query.")
    ask_cmd.add_argument("--session-id", required=True)
    ask_cmd.add_argument("--protocol-id", required=True)
    ask_cmd.add_argument("--site-id", required=True)
    ask_cmd.add_argument("--user-id", required=True)
    ask_cmd.add_argument("--asked-at", required=True)
    ask_cmd.add_argument("--query", required=True)

    export_cmd = subparsers.add_parser("export-ledger", help="Atomically export SQLite WAL query ledger to JSON.")
    export_cmd.add_argument("--output", required=True)

    filing_cmd = subparsers.add_parser(
        "site-filings", help="Manage sub-center ethics filings (备案/暂停/撤回) and rulings."
    )
    filing_sub = filing_cmd.add_subparsers(dest="filing_command", required=True)

    filing_list = filing_sub.add_parser("list", help="List site ethics filings.")
    filing_list.add_argument("--protocol-id", default="")
    filing_list.add_argument("--site-id", default="")
    filing_list.add_argument("--status", default="")

    filing_file = filing_sub.add_parser("file", help="Register (idempotent retry) a site ethics filing.")
    filing_file.add_argument("--protocol-id", required=True)
    filing_file.add_argument("--site-id", required=True)
    filing_file.add_argument("--amendment-id", required=True)
    filing_file.add_argument("--filing-no", default="")
    filing_file.add_argument("--filed-at", default="")
    filing_file.add_argument("--note", default="")

    filing_update = filing_sub.add_parser("update", help="Suspend/withdraw/restore a site filing (optimistic lock).")
    filing_update.add_argument("--filing-id", default="")
    filing_update.add_argument("--protocol-id", default="")
    filing_update.add_argument("--site-id", default="")
    filing_update.add_argument("--amendment-id", default="")
    filing_update.add_argument("--status", required=True, choices=["FILED", "SUSPENDED", "WITHDRAWN"])
    filing_update.add_argument("--expected-version", type=int, required=True)
    filing_update.add_argument("--updated-at", default="")
    filing_update.add_argument("--reason", default="")

    filing_resolve = filing_sub.add_parser("resolve", help="Dry-run site version ruling for a query.")
    filing_resolve.add_argument("--protocol-id", required=True)
    filing_resolve.add_argument("--site-id", required=True)
    filing_resolve.add_argument("--asked-at", required=True)
    filing_resolve.add_argument("--query", required=True)

    serve_cmd = subparsers.add_parser("serve", help="Run pure-stdlib HTTP diagnostic and retrieval server.")
    serve_cmd.add_argument("--host", default=os.environ.get("CTRAG_HOST", "127.0.0.1"))
    serve_cmd.add_argument("--port", type=int, default=int(os.environ.get("CTRAG_PORT", "8000")))
    serve_cmd.add_argument("--sample-dir", default="./sample_data")
    serve_cmd.add_argument("--skip-seed", action="store_true")

    return parser


def _emit_json(payload: object) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    config = load_runtime_config(
        data_dir=args.data_dir,
        config_dir=args.config_dir,
        code_version=args.code_version,
    )
    pipeline = ClinicalTrialRagPipeline(config=config)

    if args.command == "init-db":
        stats = pipeline.load_sample_directory(args.sample_dir)
        _emit_json({"command": "init-db", "db_path": str(config.db_path), "stats": stats})
        return 0

    if args.command == "replay-sample":
        sample_dir = Path(args.sample_dir)
        load_stats = pipeline.load_sample_directory(sample_dir)
        turns = pipeline.replay_sample_sessions(sample_dir / "crc_multiturn_sessions.json")
        summary: dict[str, object] = {
            "command": "replay-sample",
            "load_stats": load_stats,
            "turn_count": len(turns),
            "turns": [
                {
                    "receipt_id": item["receipt_id"],
                    "session_id": item["brief"]["session_id"],
                    "turn_no": item["brief"]["turn_no"],
                    "active_amendment_id": item["brief"]["active_amendment_id"],
                    "decision_code": item["brief"]["decision_code"],
                    "refused": item["brief"]["refused"],
                    "calibrated_confidence": item["brief"]["calibrated_confidence"],
                    "expired_citations": item["expiry_report"]["expired_citations"],
                    "cited_clauses": [c["clause_id"] for c in item["brief"]["citations"]],
                }
                for item in turns
            ],
            "ledger_integrity": pipeline.ledger.verify_ledger_integrity().to_dict(),
        }
        if args.export_json:
            summary["export"] = pipeline.export_ledger(args.export_json).to_dict()
        _emit_json(summary)
        return 0

    if args.command == "audit-dirty":
        sample_dir = Path(args.sample_dir)
        pipeline.load_sample_directory(sample_dir)
        audit = pipeline.run_dirty_audit_suite(sample_dir / "dirty_audit_cases.json")
        output: dict[str, object] = {
            "command": "audit-dirty",
            "audit_results": audit,
            "ledger_integrity": pipeline.ledger.verify_ledger_integrity().to_dict(),
        }
        if args.export_json:
            output["export"] = pipeline.export_ledger(args.export_json).to_dict()
        _emit_json(output)
        return 0

    if args.command == "ask":
        result = pipeline.ask_turn(
            session_id=args.session_id,
            protocol_id=args.protocol_id,
            site_id=args.site_id,
            user_id=args.user_id,
            query=args.query,
            asked_at=args.asked_at,
        )
        _emit_json(result)
        return 0

    if args.command == "export-ledger":
        export_summary = pipeline.export_ledger(args.output)
        _emit_json(export_summary.to_dict())
        return 0

    if args.command == "site-filings":
        if args.filing_command == "list":
            filings = pipeline.site_filings.list_filings(
                protocol_id=args.protocol_id or None,
                site_id=args.site_id or None,
                status=args.status or None,
            )
            _emit_json({"count": len(filings), "filings": [item.to_dict() for item in filings]})
            return 0
        if args.filing_command == "file":
            filing, created = pipeline.site_filings.register_filing(
                protocol_id=args.protocol_id,
                site_id=args.site_id,
                amendment_id=args.amendment_id,
                filing_no=args.filing_no,
                filed_at=args.filed_at,
                note=args.note,
            )
            _emit_json({"created": created, "idempotent_replay": not created, "filing": filing.to_dict()})
            return 0
        if args.filing_command == "update":
            updated = pipeline.site_filings.update_filing_status(
                new_status=args.status,
                expected_version=args.expected_version,
                filing_id=args.filing_id or None,
                protocol_id=args.protocol_id or None,
                site_id=args.site_id or None,
                amendment_id=args.amendment_id or None,
                updated_at=args.updated_at,
                reason=args.reason,
            )
            _emit_json({"filing": updated.to_dict()})
            return 0
        if args.filing_command == "resolve":
            resolution = pipeline.resolve_site_filing(
                protocol_id=args.protocol_id,
                site_id=args.site_id,
                asked_at=args.asked_at,
                query=args.query,
            )
            _emit_json({"resolution": resolution.to_dict()})
            return 0

    if args.command == "serve":
        if not args.skip_seed and Path(args.sample_dir).is_dir():
            pipeline.load_sample_directory(args.sample_dir)
        httpd = create_server(args.host, args.port, pipeline)
        sys.stderr.write(f"clinical_trial_rag listening on http://{args.host}:{args.port}\n")
        try:
            httpd.serve_forever()
        finally:
            httpd.server_close()
        return 0

    parser.error(f"Unsupported command: {args.command}")
    return 2
