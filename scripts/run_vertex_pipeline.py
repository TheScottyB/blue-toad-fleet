#!/usr/bin/env python3
"""
scripts/run_vertex_pipeline.py — End-to-End Live Vertex AI Sourcing Pipeline CLI.

Thin CLI entrypoint delegating to `src.pipeline`; re-exports public pipeline
and Aug-22 fixture symbols for backward compatibility.
"""

import argparse
import sys
from pathlib import Path
from types import MappingProxyType

from src.pipeline import (
    AUG22_CONSOLE_QUESTIONS,
    AUG22_DOMAIN_QUESTIONS,
    AppraisalStageResult,
    DEFAULT_STANDING_RULES,
    DecisionStageResult,
    IntakeStageResult,
    OPERATOR_APPROVED,
    PipelineConfig,
    PipelineResult,
    REFERENCE_COMPS,
    _write_exact_cache,
    apply_operator_cap,
    apply_operator_fit,
    comp_from_reference,
    email_artifact_path,
    exact_requested_rows,
    execute_pipeline,
    operator_lot_inputs,
    operator_lot_rulings,
    pipeline_cache_dir,
    pipeline_state_path,
    publish_absorption_evidence,
    run_appraisal_stage,
    run_decision_stage,
    run_intake_stage,
    run_pipeline,
    select_appraisal_candidates,
    select_decomposition_candidates,
    sheet_artifact_path,
    trusted_lot_flags,
    validate_cycle_questions,
    write_bid_sheet_artifact,
    write_email_artifact,
    write_pipeline_state_artifact,
)

__all__ = [
    "AUG22_CONSOLE_QUESTIONS",
    "AUG22_DOMAIN_QUESTIONS",
    "AppraisalStageResult",
    "DEFAULT_STANDING_RULES",
    "DecisionStageResult",
    "IntakeStageResult",
    "OPERATOR_APPROVED",
    "PipelineConfig",
    "PipelineResult",
    "REFERENCE_COMPS",
    "_write_exact_cache",
    "apply_operator_cap",
    "apply_operator_fit",
    "comp_from_reference",
    "email_artifact_path",
    "exact_requested_rows",
    "execute_pipeline",
    "main",
    "operator_lot_inputs",
    "operator_lot_rulings",
    "pipeline_cache_dir",
    "pipeline_state_path",
    "publish_absorption_evidence",
    "run_appraisal_stage",
    "run_decision_stage",
    "run_intake_stage",
    "run_pipeline",
    "select_appraisal_candidates",
    "select_decomposition_candidates",
    "sheet_artifact_path",
    "trusted_lot_flags",
    "validate_cycle_questions",
    "write_bid_sheet_artifact",
    "write_email_artifact",
    "write_pipeline_state_artifact",
]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="bypass model caches")
    parser.add_argument("--data-dir", type=Path,
                        default=Path("data/aug22_gallery_4160518"))
    # No default output dir: the canonical invocation seals state beside the
    # caches (where the server and seal tools read) and keeps the money artifacts
    # on their protected historical paths. Pass --output-dir only to stage a
    # publishable copy elsewhere, as the cloud worker does.
    parser.add_argument("--output-dir", type=Path, default=None)
    parser.add_argument("--grounded", action="store_true",
                        help="run the cited-comps grounded pricing stage "
                             "(per-lot cached; resumes for free)")
    args = parser.parse_args(argv)
    try:
        execute_pipeline(PipelineConfig(
            cycle_id="2026-08-22",
            listing_id="4160518",
            data_dir=args.data_dir,
            output_dir=args.output_dir,
            budget_cap=600.0,
            auto_send_threshold=35.0,
            force_live_vertex=args.live,
            auction_title="Blue Toad Auctions Estate Sale",
            auction_date="2026-08-22",
            auction_timezone="America/Chicago",
            auction_deadline="2026-08-21T16:00:00-05:00",
            venue="200 Elizabeth Lane, Genoa City, WI",
            email_to="info@bluetoadauctions.com",
            reference_comps=MappingProxyType(REFERENCE_COMPS),
            operator_approved=MappingProxyType(OPERATOR_APPROVED),
            standing_rules=tuple(DEFAULT_STANDING_RULES),
            cycle_questions=tuple(AUG22_DOMAIN_QUESTIONS),
            enable_grounded_pricing=args.grounded,
        ))
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"pipeline failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
