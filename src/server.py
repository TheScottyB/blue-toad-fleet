#!/usr/bin/env python3
"""
src/server.py — Cloud Run Web Server & API for Blue Toad Fleet.

Serves the interactive Gate Console UI, real-time collaboration endpoints,
automated absentee email generator, and live Vertex AI appraisal execution on Google Cloud.
"""

import hmac
import json
import math
import os
import sys
import tempfile
import threading
from dataclasses import dataclass, replace
from pathlib import Path
from statistics import median
from typing import Any
from fastapi import FastAPI, HTTPException, Body, Header
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import (HTMLResponse, PlainTextResponse,
                               RedirectResponse, Response)

from src.intake.embed import load_reshoot_edges, sha256_file
from src.intake.manifest import TriagedPhoto
from src.intake.puzzle import as_lot_groups, puzzle_loop, walk_proposal_edges
from src.intake.spatial import (
    SpatiallyTaggedPhoto, Zone, apply_trajectory, load_observations,
    seats_from_groups,
)
from src.assemble import assemble_lots, compile_absentee_email
from src.bidmath import (
    BID_INCREMENT, BidMechanic, CompEstimate,
    CoverageGap, Decision, Priority, all_in_cost, allocate, clerk_directive,
    price_lot, remainder_opportunity, snap_to_increment, summarize,
)
from src.appraisal import (
    Confidence as AppConfidence, StandingRule, build_queue, learn, learn_rulings,
)
from src.memory import (
    DeskStateRecord, LotRulingRecord, MemoryConflict, StandingRuleRecord,
    make_question_id, make_rule_id, make_ruling_id, open_rule_store, seed_rules,
)
from src.memory.store import InMemoryRuleStore
from src.cycles import (
    CycleConflict, CycleNotFound, CycleStatus,
    open_cycle_repository, open_job_launcher,
)
from src.appraiser import AppraisalEngine
from src.appraiser.containers import visible_contents
from src.appraiser.grounded_batch import grounded_reference_comps, grounded_status_reason
from src.appraiser.pricing import MAX_SPREAD_RATIO, MIN_SOLD_COMPS
from src.appraiser.routing import GEMMA_MODEL, rate_snapshot_usd_per_million
from src.evidence.audit import AuditTrail
from src.evidence.telemetry import UsageTelemetry
from src.gate import CycleView, render_console
from src.gate.walkstrip import render_walk_strip
from src.gate.pitch import build_pitch
from src.gate.voice import write_pitch_voice
from src.pipeline import (
    AUG22_CONSOLE_QUESTIONS, OPERATOR_APPROVED,
    apply_lot_rulings as _apply_lot_rulings, apply_operator_cap,
    load_aug22_lots, operator_lot_rulings,
    photo_from_raw,  # noqa: F401  (re-exported for callers/tests)
)
from src.pipeline.aug22 import trusted_lot_flags

REPO_ROOT = Path(__file__).resolve().parents[1]


def _cors_origins() -> list[str]:
    raw = (os.environ.get("BTF_CORS_ORIGINS") or "").strip()
    if raw:
        return [origin.strip() for origin in raw.split(",") if origin.strip()]
    if os.environ.get("K_SERVICE"):
        return []
    return ["http://localhost:8080", "http://127.0.0.1:8080"]


app = FastAPI(title="Blue Toad Fleet", version="2.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins(),
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type", "X-Operator-Token", "Authorization"],
)

SHOP_ID = os.environ.get("BTF_SHOP_ID", "richmond-general")
RULES = open_rule_store()
CYCLES = open_cycle_repository()
CYCLE_JOBS = open_job_launcher()

# Cycle-scoped runtime. Standing rules live in RULES, not here.
STATE = {
    "cycle_id": "2026-08-22",
    "listing_id": "4160518",
    "budget_cap": 600.00,
    "auto_send_threshold": 35.00,
    "user_constraints": {"payment_method": "credit_card", "budget_envelope": 600.00},
}


def current_rules() -> list[StandingRule]:
    return RULES.active_rules(SHOP_ID)


def current_rulings(cycle_id: str | None = None):
    resolved_cycle = STATE["cycle_id"] if cycle_id is None else cycle_id
    return RULES.active_rulings(SHOP_ID, resolved_cycle)


def apply_lot_rulings(lots, rulings=None, operator_approved=None):
    """Apply exact-object grouping rulings before any money is priced.

    A durable answer wins over the historic Aug-22 fixture. Scope answers are
    retained by memory but do not pretend to be mechanic instructions; only a
    LOT_GROUPING ruling is parsed into unit exposure here.
    """
    resolved = current_rulings() if rulings is None else rulings
    return _apply_lot_rulings(
        lots, rulings=resolved, operator_approved=operator_approved,
    )


def reset_rule_store(seed=None):
    """Tests only. Replaces the process store with a fresh in-memory seed."""
    global RULES
    with _SERVER_LOCK:
        RULES = InMemoryRuleStore(
            seed=seed_rules() if seed is None else seed, shop_id=SHOP_ID,
        )
        _PUBLISHED_CYCLE_CACHE.clear()


_SERVER_LOCK = threading.RLock()
_FALLBACK_DESKS: dict[tuple[str, str], DeskStateRecord] = {}
_PUBLISHED_CYCLE_CACHE: dict[str, Any] = {}


def _read_desk(cycle_id: str | None = None) -> DeskStateRecord:
    resolved_cycle = STATE["cycle_id"] if cycle_id is None else cycle_id
    with _SERVER_LOCK:
        if hasattr(RULES, "desk_state"):
            return RULES.desk_state(SHOP_ID, resolved_cycle)
        return _FALLBACK_DESKS.get(
            (SHOP_ID, resolved_cycle),
            DeskStateRecord(shop_id=SHOP_ID, cycle_id=resolved_cycle),
        )


def _write_desk(
    *,
    cycle_id: str | None = None,
    declined: set[str] | frozenset[str] | None = None,
    human_caps: dict[str, float] | None = None,
    walk_approved: set[frozenset[str]] | frozenset[frozenset[str]] | None = None,
    walk_rejected: set[frozenset[str]] | frozenset[frozenset[str]] | None = None,
) -> DeskStateRecord:
    resolved_cycle = STATE["cycle_id"] if cycle_id is None else cycle_id
    with _SERVER_LOCK:
        current = _read_desk(resolved_cycle)
        updated = DeskStateRecord(
            shop_id=SHOP_ID,
            cycle_id=resolved_cycle,
            declined=current.declined if declined is None else frozenset(declined),
            human_caps=current.human_caps if human_caps is None else dict(human_caps),
            walk_approved=(
                current.walk_approved if walk_approved is None else frozenset(walk_approved)
            ),
            walk_rejected=(
                current.walk_rejected if walk_rejected is None else frozenset(walk_rejected)
            ),
            actor=_operator_actor(),
        )
        if hasattr(RULES, "put_desk_state"):
            return RULES.put_desk_state(updated)
        _FALLBACK_DESKS[(SHOP_ID, resolved_cycle)] = updated
        return updated


class OperatorSheet:
    """Cycle-scoped envelope edits backed by RULES. Never applied to sheet='sent'."""

    @property
    def declined(self) -> set[str]:
        return set(_read_desk().declined)

    @property
    def human_caps(self) -> dict[str, float]:
        return dict(_read_desk().human_caps)

    def reset(self) -> None:
        _write_desk(declined=frozenset(), human_caps={})


OPERATOR_SHEET = OperatorSheet()


def reset_operator_sheet() -> None:
    """Tests only. Clears in/out and human caps on the full desk."""
    OPERATOR_SHEET.reset()


class WalkEdits:
    """Cycle-scoped membership rulings backed by RULES. Never applied to sheet='sent'."""

    @property
    def approved(self) -> set[frozenset[str]]:
        return set(_read_desk().walk_approved)

    @property
    def rejected(self) -> set[frozenset[str]]:
        return set(_read_desk().walk_rejected)

    def reset(self) -> None:
        _write_desk(walk_approved=frozenset(), walk_rejected=frozenset())


WALK_EDITS = WalkEdits()


def reset_walk_edits() -> None:
    """Tests only. Clears operator walk same-lot / not-same rulings."""
    WALK_EDITS.reset()


TELEMETRY = UsageTelemetry(
    STATE["cycle_id"],
    rates_usd_per_million=rate_snapshot_usd_per_million(),
)
AUDIT = AuditTrail(STATE["cycle_id"])
engine = AppraisalEngine(telemetry=TELEMETRY)


def reset_audit() -> None:
    """Tests only. Clears in-process operator/agent events and Google calls."""
    AUDIT.reset()
    TELEMETRY.reset()


def _resolve_repo_path(rel: str | Path) -> Path:
    rel_path = Path(rel)
    for base in (Path("."), REPO_ROOT, Path("/app")):
        candidate = base / rel_path
        if candidate.exists():
            return candidate
    return rel_path


def _resolve_local_photo(
    raw_local: str | None, *, manifest_dir: Path | None = None,
) -> Path | None:
    cleaned = str(raw_local or "").strip()
    if not cleaned:
        return None
    rel = Path(cleaned)
    if not rel.is_absolute() and ".." in rel.parts:
        return None
    candidates: list[Path] = []
    if rel.is_absolute():
        candidates.append(rel)
    else:
        candidates.append(rel)
        if manifest_dir is not None:
            candidates.append(manifest_dir / rel)
        candidates.extend((REPO_ROOT / rel, Path("/app") / rel))
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def _normalize_usage_summary(summary: dict, calls: list | None = None) -> dict:
    out = dict(summary)
    if int(out.get("request_count") or 0) == 0:
        out["cost_status"] = "no_calls"
        out["measured_cost_usd"] = None
        return out
    if out.get("cost_status") == "unavailable" and isinstance(calls, list):
        costs = [
            float(row["measured_cost_usd"])
            for row in calls
            if isinstance(row, dict) and row.get("measured_cost_usd") is not None
        ]
        if costs and len(costs) < len(calls):
            out["cost_status"] = "partial"
            out["measured_cost_usd"] = round(sum(costs), 8)
    return out


def _cycle_usage_summary() -> dict:
    bundle = _load_published_cycle_bundle()
    if bundle is not None:
        telemetry = bundle.get("usage_telemetry")
        if isinstance(telemetry, dict) and isinstance(telemetry.get("summary"), dict):
            return _normalize_usage_summary(
                telemetry["summary"], calls=telemetry.get("calls"),
            )
        state = bundle.get("pipeline_state")
        if isinstance(state, dict):
            measured = (state.get("performance_and_cost") or {}).get("measured")
            if isinstance(measured, dict):
                return _normalize_usage_summary(measured)
        return {"cost_status": "no_calls", "request_count": 0, "measured_cost_usd": None}

    path = _resolve_repo_path("data/aug22_gallery_4160518/usage_telemetry.json")
    if not path.is_file():
        path = _resolve_repo_path("data/usage_telemetry.json")
    if not path.is_file():
        return {"cost_status": "no_calls", "request_count": 0, "measured_cost_usd": None}
    try:
        payload = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return {"cost_status": "unavailable", "request_count": None, "measured_cost_usd": None}
    summary = payload.get("summary") if isinstance(payload, dict) else None
    if not isinstance(summary, dict):
        return {"cost_status": "unavailable", "request_count": None, "measured_cost_usd": None}
    return _normalize_usage_summary(summary, calls=payload.get("calls"))


def _audit_payload() -> dict:
    usage = TELEMETRY.aggregate()
    model_events = [
        {
            "schema_version": 1,
            "at": row["finished_at"],
            "cycle_id": row["cycle_id"],
            "actor": "agent",
            "kind": "model_call",
            "detail": {
                "stage": row["stage"],
                "model": row["model"],
                "status": row["status"],
            },
            "measured_cost_usd": row["measured_cost_usd"],
        }
        for row in usage["calls"]
    ]
    events = AUDIT.snapshot() + model_events
    events.sort(key=lambda event: event.get("at") or "")
    return {
        "google": {
            "process": usage["summary"],
            "cycle_artifact": _cycle_usage_summary(),
        },
        "events": events,
    }


def cached_photo_bytes(lot_id: str) -> bytes | None:
    """The lot's cached gallery photo, or None if the drop has no image for it."""
    bundle = _load_published_cycle_bundle()
    if bundle is not None:
        for photo in bundle["manifest"].get("photos") or []:
            if f"BT-{photo['sequence']:03d}" != lot_id:
                continue
            local = _resolve_local_photo(photo.get("local_path"))
            if local is not None:
                return local.read_bytes()
            source_obj = str(photo.get("source_object") or "")
            if source_obj and CYCLES is not None:
                try:
                    return CYCLES.objects.get_bytes(source_obj)
                except CycleNotFound:
                    return None
            return None
        return None

    manifest_path = _resolve_repo_path("data/aug22_gallery_4160518/manifest.json")
    if not manifest_path.is_file():
        return None

    manifest = json.loads(manifest_path.read_text())
    for photo in manifest["photos"]:
        if f"BT-{photo['sequence']:03d}" != lot_id:
            continue
        path = _resolve_local_photo(
            photo.get("local_path"), manifest_dir=manifest_path.parent,
        )
        return path.read_bytes() if path is not None else None
    return None


def coverage_gap_for(lot_id: str, grounded: dict) -> CoverageGap:
    """Why this lot's dollar field is empty, from the live grounded cache only.

    Does not read the remaining-search sidecar. Usable rows are not a gap.
    """
    row = grounded.get(lot_id)
    if row is None:
        return CoverageGap.NOT_SEARCHED
    if row.get("usable"):
        return CoverageGap.NONE
    samples = [s for s in (row.get("samples") or []) if isinstance(s, dict)]
    highs = [float(s["high"]) for s in samples if s.get("high") is not None]
    if highs and min(highs) > 0 and max(highs) / min(highs) > MAX_SPREAD_RATIO:
        return CoverageGap.SPREAD
    sold = [s["comps"] for s in samples if s.get("comps") is not None]
    if not sold and row.get("sold_comp_count") is not None:
        sold = [row["sold_comp_count"]]
    if sold and median(sold) < MIN_SOLD_COMPS:
        return CoverageGap.NO_SOLD_COMPS
    return CoverageGap.SPREAD


def stamp_coverage_gap(decision: Decision, grounded: dict) -> Decision:
    if not decision.needs_human_pricing:
        return decision
    return replace(decision, coverage_gap=coverage_gap_for(decision.lot_id, grounded))


@dataclass(frozen=True)
class _ActiveCycleContext:
    cycle_id: str
    listing_id: str
    auction_title: str
    auction_date: str
    deadline: str
    venue: str
    email_to: str
    budget_cap: float
    auto_send_threshold: float
    photos: list[dict]
    seats: list
    lots: list
    decisions: list[Decision]
    summary: Any
    queue: Any
    captions_map: dict[str, str]
    manifest_by_seq: dict[int, dict]
    is_published_cycle: bool = False


def get_aug22_state(*, sheet: str = "full"):
    """Build the historical August fixture view.

    ``sheet="sent"`` is an archival compatibility mode used only to reconcile
    the closed absentee email against the exact hand-comp inputs it received.
    Application endpoints use the full local fixture; fresh cloud cycles are
    built independently by ``src.cycles.worker``.
    """
    if sheet not in {"full", "sent"}:
        raise ValueError(f"unknown August fixture sheet: {sheet}")
    if sheet == "sent":
        return _build_aug22_state_unlocked(sheet="sent")
    with _SERVER_LOCK:
        return _build_aug22_state_unlocked(sheet=sheet)


def _build_aug22_state_unlocked(*, sheet: str = "full"):
    desk = _read_desk() if sheet != "sent" else DeskStateRecord(
        shop_id=SHOP_ID, cycle_id=STATE["cycle_id"],
    )
    photos, seats, lots, captions_map, grounded_by_lot, emitted_questions = (
        load_aug22_lots(
            sheet=sheet,
            walk_approved=desk.walk_approved,
            walk_rejected=desk.walk_rejected,
            rulings=() if sheet == "sent" else current_rulings(),
            apply_lot_rulings_fn=apply_lot_rulings,
            load_reshoot_edges_fn=load_reshoot_edges,
        )
    )

    # 4. BidMath Pricing & Allocation
    decisions = []
    for lot in lots:
        decision = apply_operator_cap(price_lot(lot))
        if decision.needs_deep_comps:
            decision = replace(
                decision,
                reason=grounded_status_reason(grounded_by_lot.get(lot.lot_id)),
            )
        decisions.append(stamp_coverage_gap(decision, grounded_by_lot))
    pristine = list(decisions)
    if sheet != "sent":
        decisions = [_apply_human_cap(d, desk.human_caps) for d in decisions]
        decisions = [
            replace(d, priority=Priority.SKIP) if d.lot_id in desk.declined else d
            for d in decisions
        ]
    desk_edits = sheet != "sent" and (desk.declined or desk.human_caps)
    if desk_edits:
        # Envelope edits, not re-optimization: budget the operator frees by
        # declining a lot is NOT auto-respent on the machine's next-cheapest
        # picks. The pool is pinned to the PRE-EDIT baseline seats minus
        # declines, plus lots the operator explicitly priced by hand — under
        # a full-coverage corpus an open pool refills every freed dollar
        # instantly, which un-does the human's edit while he watches.
        baseline = allocate(
            pristine,
            budget_cap=STATE["budget_cap"],
            auto_send_threshold=STATE["auto_send_threshold"],
        )
        pool = ({d.lot_id for d in baseline if d.allocated}
                - desk.declined) | set(desk.human_caps)
        seated = {d.lot_id: d for d in allocate(
            [d for d in decisions if d.lot_id in pool],
            budget_cap=STATE["budget_cap"],
            auto_send_threshold=STATE["auto_send_threshold"],
        )}
        allocated_decisions = [
            seated.get(d.lot_id, replace(d, allocated=False, auto_send=False))
            for d in decisions
        ]
    else:
        allocated_decisions = allocate(
            decisions,
            budget_cap=STATE["budget_cap"],
            auto_send_threshold=STATE["auto_send_threshold"],
        )
    summary = summarize(allocated_decisions)

    # 5. Questions Queue (Domain Policies + Model-Emitted)
    domain_questions = list(AUG22_CONSOLE_QUESTIONS)
    all_questions = domain_questions + emitted_questions
    queue_res = build_queue(
        all_questions,
        current_rules(),
        cap=12,
        lot_rulings=(*operator_lot_rulings(OPERATOR_APPROVED), *current_rulings()),
        kept_lot_ids=frozenset(OPERATOR_APPROVED),
    )

    return photos, seats, lots, allocated_decisions, summary, queue_res, captions_map


def _load_published_cycle_bundle() -> dict | None:
    if CYCLES is None:
        return None
    with _SERVER_LOCK:
        try:
            active = CYCLES.get_json(CYCLES.active_name(SHOP_ID))
        except _CYCLE_METADATA_ERRORS:
            return None
        if not isinstance(active, dict) or not isinstance(active.get("cycle_id"), str):
            return None
        cycle_id = active["cycle_id"].strip()
        if not cycle_id:
            return None
        manifest_sha = str(active.get("artifact_manifest_sha256") or "")
        cache_key = (SHOP_ID, cycle_id, manifest_sha, id(CYCLES))
        if _PUBLISHED_CYCLE_CACHE.get("key") == cache_key:
            return _PUBLISHED_CYCLE_CACHE["bundle"]

        try:
            manifest_name = active.get("artifact_manifest")
            if not isinstance(manifest_name, str) or not manifest_name.strip():
                raise ValueError("artifact_manifest must be a non-empty string")
            artifact_manifest = CYCLES.get_json(manifest_name)
            if not isinstance(artifact_manifest, dict):
                raise ValueError("artifact_manifest must be a JSON object")
            artifacts = artifact_manifest.get("artifacts") or {}
            if not isinstance(artifacts, dict):
                raise ValueError("artifact_manifest artifacts must be a JSON object")
            request = CYCLES.read_request(SHOP_ID, cycle_id)

            def _read_artifact(filename: str, default=None):
                entry = artifacts.get(filename)
                if not isinstance(entry, dict) or not entry.get("object"):
                    return default
                return json.loads(CYCLES.objects.get_bytes(str(entry["object"])))

            manifest = _read_artifact("manifest.json", default={})
            if not isinstance(manifest, dict):
                raise ValueError("manifest.json must be a JSON object")
            triage_rows = _read_artifact("triage_results.json", default=[])
            appraisal_rows = _read_artifact("appraisal_results.json", default=[])
            grounded_rows = _read_artifact("grounded_prices.json", default=[])
            decomposition_rows = _read_artifact("decomposition_results.json", default=[])
            for label, rows_obj in (
                ("triage_results.json", triage_rows),
                ("appraisal_results.json", appraisal_rows),
                ("grounded_prices.json", grounded_rows),
                ("decomposition_results.json", decomposition_rows),
            ):
                if not isinstance(rows_obj, list):
                    raise ValueError(f"{label} must be a JSON array")
            usage_telemetry = _read_artifact("usage_telemetry.json", default=None)
            pipeline_state = _read_artifact("pipeline_state.json", default=None)

            raw_photos = manifest.get("photos")
            if raw_photos is None:
                photos = []
            elif isinstance(raw_photos, list):
                photos = list(raw_photos)
            else:
                raise ValueError("manifest.json photos must be a list")
            photo_by_seq = {int(p["sequence"]): f"BT-{int(p['sequence']):03d}" for p in photos}
            gallery_ids = {str(p["photo_id"]): f"BT-{int(p['sequence']):03d}" for p in photos}
            sequences = {f"BT-{int(p['sequence']):03d}": int(p['sequence']) for p in photos}

            base_edges: set = set()
            spatial_observations = None
            input_prefix = f"{request.prefix}/input"
            has_edges = (
                CYCLES.objects.exists(f"{input_prefix}/reshoot_edges.json")
                and CYCLES.objects.exists(f"{input_prefix}/embeddings.json")
            )
            has_spatial = (
                CYCLES.objects.exists(f"{input_prefix}/spatial_observations.json")
                and CYCLES.objects.exists(f"{input_prefix}/manifest.json")
            )
            if has_edges or has_spatial:
                with tempfile.TemporaryDirectory(prefix="btf-cycle-input-") as tmp:
                    tmp_dir = Path(tmp)
                    manifest_sha256 = str(artifact_manifest.get("source_manifest_sha256") or "")
                    if CYCLES.objects.exists(f"{input_prefix}/manifest.json"):
                        raw_in_manifest = CYCLES.objects.get_bytes(f"{input_prefix}/manifest.json")
                        (tmp_dir / "manifest.json").write_bytes(raw_in_manifest)
                        manifest_sha256 = sha256_file(tmp_dir / "manifest.json")
                    if has_edges:
                        (tmp_dir / "embeddings.json").write_bytes(
                            CYCLES.objects.get_bytes(f"{input_prefix}/embeddings.json")
                        )
                        (tmp_dir / "reshoot_edges.json").write_bytes(
                            CYCLES.objects.get_bytes(f"{input_prefix}/reshoot_edges.json")
                        )
                        base_edges = load_reshoot_edges(
                            tmp_dir / "embeddings.json",
                            photo_by_seq,
                            sequences,
                            gallery_ids=gallery_ids,
                            expected_manifest_sha256=manifest_sha256 or "missing",
                        )
                    if has_spatial:
                        (tmp_dir / "spatial_observations.json").write_bytes(
                            CYCLES.objects.get_bytes(f"{input_prefix}/spatial_observations.json")
                        )
                        spatial_observations = load_observations(
                            tmp_dir / "spatial_observations.json",
                            expected_photo_ids={str(p["photo_id"]) for p in photos},
                            expected_manifest_sha256=manifest_sha256,
                        )
            bundle = {
                "request": request,
                "artifact_manifest": artifact_manifest,
                "manifest": manifest or {"photos": []},
                "triage_rows": triage_rows,
                "appraisal_rows": appraisal_rows,
                "grounded_rows": grounded_rows,
                "decomposition_rows": decomposition_rows,
                "usage_telemetry": usage_telemetry,
                "pipeline_state": pipeline_state,
                "base_edges": frozenset(base_edges),
                "spatial_observations": spatial_observations,
            }
            _assemble_published_cycle_state(bundle)
        except _CYCLE_METADATA_ERRORS as exc:
            print(
                f"[!] Published cycle {cycle_id} unreadable ({type(exc).__name__}: {exc}); "
                "falling back to Aug-22 state",
                file=sys.stderr,
            )
            return None

        _PUBLISHED_CYCLE_CACHE["key"] = cache_key
        _PUBLISHED_CYCLE_CACHE["bundle"] = bundle
        return bundle


def _assemble_published_cycle_state(bundle: dict) -> _ActiveCycleContext:
    request = bundle["request"]
    cycle_id = request.cycle_id
    desk = _read_desk(cycle_id)
    rulings = current_rulings(cycle_id)
    photos = list(bundle["manifest"].get("photos") or [])

    grounded_rows = bundle["grounded_rows"]
    grounded_by_lot = {
        row.get("lot_id"): row for row in grounded_rows if isinstance(row, dict)
    }
    cycle_comps = grounded_reference_comps(grounded_rows)

    decomp_by_lot = {
        row.get("lot_id"): row
        for row in bundle["decomposition_rows"]
        if isinstance(row, dict) and row.get("lot_id")
    }
    appraisals_by_lot = {}
    emitted_questions = []
    for raw in bundle["appraisal_rows"]:
        if not isinstance(raw, dict):
            continue
        lot_id = raw.get("lot_id")
        enriched_raw = dict(raw)
        if (
            lot_id in decomp_by_lot
            and "container_decomposition" not in enriched_raw
            and decomp_by_lot[lot_id].get("is_container_lot")
        ):
            enriched_raw["container_decomposition"] = decomp_by_lot[lot_id]
        cat_hint = cycle_comps.get(lot_id, {}).get("cat")
        app_obj, qs = AppraisalEngine.parse_appraisal_to_domain(
            enriched_raw, category_override=cat_hint,
        )
        appraisals_by_lot[app_obj.lot_id] = (app_obj, enriched_raw)
        emitted_questions.extend(qs)

    triage_by_photo = {
        row.get("photo_id"): row
        for row in bundle["triage_rows"]
        if isinstance(row, dict)
    }

    appraised_photos = []
    photo_tags: list[tuple[str, str]] = []
    for i, p in enumerate(photos):
        seq_num = int(p.get("sequence", i + 1))
        lot_tag = f"BT-{seq_num:03d}"
        pid = str(p.get("photo_id", f"fp_{seq_num:03d}"))
        cap = str(p.get("caption") or "")
        prev_has_cap = bool(
            i > 0
            and photos[i - 1].get(
                "has_caption", bool(str(photos[i - 1].get("caption") or "").strip())
            )
        )
        is_lot, same_lot = trusted_lot_flags(
            triage_by_photo.get(pid),
            caption=cap,
            previous_captioned=prev_has_cap,
            index=i,
        )
        app_pair = appraisals_by_lot.get(lot_tag)
        raw_app = app_pair[1] if app_pair else {}
        if lot_tag in cycle_comps or app_pair:
            raw_fit = raw_app.get("fit_score")
            if isinstance(raw_fit, bool):
                raise ValueError("fit_score must be a finite number")
            fit = 0.50 if raw_fit is None else float(raw_fit)
            if not math.isfinite(fit):
                raise ValueError("fit_score must be finite")
            raw_penalty = raw_app.get("condition_penalty")
            if isinstance(raw_penalty, bool):
                raise ValueError("condition_penalty must be a finite number")
            penalty = 0.0 if raw_penalty is None else float(raw_penalty)
            if not math.isfinite(penalty):
                raise ValueError("condition_penalty must be finite")
            conf_str = str(raw_app.get("confidence") or "low").lower()
            conf = (
                AppConfidence(conf_str)
                if conf_str in AppConfidence._value2member_map_ else AppConfidence.LOW
            )
            if lot_tag in cycle_comps:
                comp_info = cycle_comps[lot_tag]
                ident = raw_app.get("identification") or comp_info["desc"]
                cat = comp_info["cat"]
            else:
                ident = raw_app.get("identification") or cap
                cat = raw_app.get("category") or "general estate"
        else:
            ident = cap
            cat = "general estate"
            fit = 0.20
            penalty = 0.0
            conf = AppConfidence.NONE

        appraised_photos.append(photo_from_raw(
            app_pair[1] if app_pair else None,
            photo_id=lot_tag,
            caption=cap,
            is_lot=is_lot,
            same_lot_as_previous=same_lot,
            identification=ident,
            category=cat,
            condition_penalty=penalty,
            fit_score=fit,
            confidence=conf,
            contents=visible_contents(raw_app.get("container_decomposition")),
        ))
        photo_tags.append((pid, lot_tag))

    comps = {}
    for k, v in cycle_comps.items():
        comp_est = CompEstimate(
            low=v["low"],
            high=v["high"],
            source_count=v["sources"],
            confidence=v["conf"],
        )
        comps[k] = comp_est
        comps[f"seq:{k}"] = comp_est

    sequences = {f"BT-{int(p['sequence']):03d}": int(p["sequence"]) for p in photos}
    zone_by_tag: dict[str, Zone] = {}
    if bundle.get("spatial_observations"):
        obs_by_pid = {obs.photo_id: obs for obs in bundle["spatial_observations"]}
        tagged = []
        for ap, (pid, _lot_tag) in zip(appraised_photos, photo_tags):
            obs = obs_by_pid[pid]
            zone_by_tag[ap.photo_id] = obs.zone
            tagged.append(SpatiallyTaggedPhoto(
                photo_id=ap.photo_id,
                caption=ap.caption,
                summary=obs.summary,
                is_lot=ap.is_lot,
                same_lot_as_previous=ap.same_lot_as_previous,
                surface=obs.surface,
                zone=obs.zone,
                margin_neighbors=obs.margin_neighbors,
            ))
        triaged_photos = [
            replace(tp, sequence=sequences.get(tp.photo_id, 0))
            for tp in apply_trajectory(tagged)
        ]
    else:
        triaged_photos = [
            TriagedPhoto(
                photo_id=p.photo_id,
                caption=p.caption,
                is_lot=p.is_lot,
                same_lot_as_previous=p.same_lot_as_previous,
                sequence=sequences.get(p.photo_id, 0),
            )
            for p in appraised_photos
        ]

    edges = (set(bundle["base_edges"]) | set(desk.walk_approved)) - set(desk.walk_rejected)
    by_id = {p.photo_id: p for p in appraised_photos}

    def identify(pids):
        return {
            pid: (
                (by_id[pid].identification or by_id[pid].caption, by_id[pid].category)
                if pid in by_id else ("", "unsorted")
            )
            for pid in pids
        }

    walk_edges = walk_proposal_edges(triaged_photos) - set(desk.walk_rejected)
    proposal = walk_edges | {
        frozenset(e) if not isinstance(e, frozenset) else e for e in edges
    }
    clusters = puzzle_loop(
        triaged_photos,
        proposal_edges=proposal,
        identify=identify,
    )
    groups = as_lot_groups(clusters)
    lot_groups_clean = [
        replace(g, lot_key=g.primary_photo_id)
        for g in groups
    ]
    lots = assemble_lots(appraised_photos, comps=comps, groups=lot_groups_clean)
    lot_zones = {
        g.lot_key: zone_by_tag.get(g.primary_photo_id, Zone.UNKNOWN)
        for g in lot_groups_clean
    }
    seats = seats_from_groups(lot_groups_clean, sequences, zones=lot_zones)
    captions_map = {lot.lot_id: lot.caption for lot in lots}
    lots = apply_lot_rulings(lots, rulings=rulings, operator_approved={})

    decisions = []
    for lot in lots:
        decision = price_lot(lot)
        if decision.needs_deep_comps:
            decision = replace(
                decision,
                reason=grounded_status_reason(grounded_by_lot.get(lot.lot_id)),
            )
        decisions.append(stamp_coverage_gap(decision, grounded_by_lot))
    pristine = list(decisions)
    decisions = [_apply_human_cap(d, desk.human_caps) for d in decisions]
    decisions = [
        replace(d, priority=Priority.SKIP) if d.lot_id in desk.declined else d
        for d in decisions
    ]
    if desk.declined or desk.human_caps:
        baseline = allocate(
            pristine,
            budget_cap=request.budget_cap,
            auto_send_threshold=request.auto_send_threshold,
        )
        pool = ({d.lot_id for d in baseline if d.allocated}
                - desk.declined) | set(desk.human_caps)
        seated = {d.lot_id: d for d in allocate(
            [d for d in decisions if d.lot_id in pool],
            budget_cap=request.budget_cap,
            auto_send_threshold=request.auto_send_threshold,
        )}
        allocated_decisions = [
            seated.get(d.lot_id, replace(d, allocated=False, auto_send=False))
            for d in decisions
        ]
    else:
        allocated_decisions = allocate(
            decisions,
            budget_cap=request.budget_cap,
            auto_send_threshold=request.auto_send_threshold,
        )
    summary = summarize(allocated_decisions)
    queue_res = build_queue(
        list(emitted_questions),
        current_rules(),
        cap=12,
        lot_rulings=rulings,
        kept_lot_ids=frozenset(),
    )

    return _ActiveCycleContext(
        cycle_id=cycle_id,
        listing_id=request.listing_id,
        auction_title=request.auction_title,
        auction_date=request.auction_date,
        deadline=request.deadline,
        venue=request.venue,
        email_to=request.email_to,
        budget_cap=request.budget_cap,
        auto_send_threshold=request.auto_send_threshold,
        photos=photos,
        seats=seats,
        lots=lots,
        decisions=allocated_decisions,
        summary=summary,
        queue=queue_res,
        captions_map=captions_map,
        manifest_by_seq={int(p["sequence"]): p for p in photos},
        is_published_cycle=True,
    )


def _get_active_cycle_state() -> _ActiveCycleContext:
    with _SERVER_LOCK:
        bundle = _load_published_cycle_bundle()
        if bundle is not None:
            try:
                return _assemble_published_cycle_state(bundle)
            except _CYCLE_METADATA_ERRORS as exc:
                _PUBLISHED_CYCLE_CACHE.clear()
                print(
                    f"[!] Published cycle assembly failed ({type(exc).__name__}: {exc}); "
                    "falling back to Aug-22 state",
                    file=sys.stderr,
                )
        photos, seats, lots, decisions, summary, queue_res, captions_map = get_aug22_state()
        return _ActiveCycleContext(
            cycle_id=STATE["cycle_id"],
            listing_id=STATE["listing_id"],
            auction_title="August 22 Antique & Estate Auction",
            auction_date="Saturday, August 22, 2026",
            deadline="Friday August 21, 8:00 PM CDT",
            venue="200 Elizabeth Lane, Genoa City, WI",
            email_to="info@bluetoadauctions.com",
            budget_cap=STATE["budget_cap"],
            auto_send_threshold=STATE["auto_send_threshold"],
            photos=photos,
            seats=seats,
            lots=lots,
            decisions=decisions,
            summary=summary,
            queue=queue_res,
            captions_map=captions_map,
            manifest_by_seq=_manifest_by_sequence(),
            is_published_cycle=False,
        )


def _question_revision(cycle_id: str, question) -> int:
    kind = question.kind.value
    if kind in ("policy", "appetite"):
        if hasattr(RULES, "rule_revision"):
            return int(RULES.rule_revision(
                SHOP_ID, make_rule_id(SHOP_ID, kind, question.category),
            ))
        return 0
    if kind in ("lot_grouping", "scope"):
        if hasattr(RULES, "ruling_revision"):
            return int(RULES.ruling_revision(
                SHOP_ID,
                make_ruling_id(
                    SHOP_ID, cycle_id, kind, question.lot_ids, question.cluster_id,
                ),
            ))
        return 0
    return 0


@app.get("/health")
@app.get("/healthz")
@app.get("/healthz/")
def healthz():
    return {
        "status": "healthy",
        "service": "blue-toad-fleet",
        "project": os.environ.get("GOOGLE_CLOUD_PROJECT", "threebatdrone-prod-420"),
        "version": "2.0.0",
        "git_commit": os.environ.get("GIT_COMMIT", "unknown"),
        "vertex_client": bool(engine.client),
        "gemma_model": GEMMA_MODEL,
        "gemma_ok": bool(engine.client) and "gemma" in GEMMA_MODEL.lower(),
        "memory_backend": getattr(RULES, "backend_name", "unknown"),
        "memory_durable": bool(getattr(RULES, "durable", False)),
        "answer_auth": (
            "required"
            if (os.environ.get("OPERATOR_TOKEN") or "").strip()
            else "disabled"
        ),
        "python": sys.version.split()[0],
        "cycle_storage": CYCLES.backend_name if CYCLES else "disabled",
        "cycle_job_configured": bool(CYCLE_JOBS and CYCLE_JOBS.configured),
        "google_cost_status": TELEMETRY.aggregate()["summary"]["cost_status"],
    }


@app.get("/", response_class=HTMLResponse)
def get_console():
    ctx = _get_active_cycle_state()
    pitch = build_pitch(ctx.decisions, ctx.captions_map, current_rules())
    # Unit tests must stay credential-free and fast. Cloud Run has no
    # PYTEST_CURRENT_TEST, so Gemma runs there (then caches).
    live_client = None if os.environ.get("PYTEST_CURRENT_TEST") else engine.client
    # A matching-key cache entry wins even with no client, so the cache location
    # must be overridable: a local uvicorn run sharing /tmp with pytest would
    # feed its live voice to the next test run.
    cache = Path(os.environ.get("BTF_VOICE_CACHE", "/tmp/btf_gemma_voice.json"))
    voice = write_pitch_voice(
        pitch, client=live_client, cache_path=cache, telemetry=engine.telemetry,
    )
    audit = _audit_payload()
    if ctx.is_published_cycle:
        clerk_draft = compile_absentee_email(
            to=ctx.email_to,
            subject=(
                f"Absentee Bids - {ctx.auction_title} - {ctx.auction_date} "
                "(Bidder: Richmond General)"
            ),
            auction_date=ctx.auction_date,
            venue=ctx.venue,
            deadline=ctx.deadline,
            lots=ctx.lots,
            decisions=ctx.decisions,
        )
    else:
        clerk_draft = compile_absentee_email(
            to=ctx.email_to,
            subject="Absentee Bids - August 22 Antique & Estate Auction (Bidder: Richmond General)",
            auction_date=ctx.auction_date,
            venue=ctx.venue,
            lots=ctx.lots,
            decisions=ctx.decisions,
        )
    question_revisions = {
        make_question_id(ctx.cycle_id, q): _question_revision(ctx.cycle_id, q)
        for q in ctx.queue.asked
    }
    view = CycleView(
        cycle_id=ctx.cycle_id,
        auction_date=ctx.auction_date,
        photos_ingested=len(ctx.photos),
        queue=ctx.queue,
        decisions=ctx.decisions,
        summary=ctx.summary,
        budget_cap=ctx.budget_cap,
        auto_send_threshold=ctx.auto_send_threshold,
        captions=ctx.captions_map,
        deadline=ctx.deadline,
        illustrative=False,
        lots_total=len(ctx.lots),
        voice=voice,
        seats=ctx.seats,
        cycle_controls=bool(
            CYCLES and CYCLE_JOBS and CYCLE_JOBS.configured
            and (os.environ.get("OPERATOR_TOKEN") or not os.environ.get("K_SERVICE"))
        ),
        clerk_draft=clerk_draft,
        google_cost_status=audit["google"]["process"]["cost_status"],
        google_cost_usd=audit["google"]["process"]["measured_cost_usd"],
        audit_events=audit["events"][-12:],
        question_revisions=question_revisions,
    )
    return render_console(view)


@app.get("/api/audit")
def get_audit():
    return _audit_payload()


def _manifest_by_sequence() -> dict[int, dict]:
    """The gallery manifest indexed by sequence, parsed once per process.

    The walk strip requests up to 462 photos per page load; re-parsing the
    manifest per request (as the per-lot byte helper does) would multiply one
    JSON parse by every tile.
    """
    global _MANIFEST_BY_SEQ
    if _MANIFEST_BY_SEQ is None:
        manifest_path = _resolve_repo_path("data/aug22_gallery_4160518/manifest.json")
        photos = (json.loads(manifest_path.read_text())["photos"]
                  if manifest_path.is_file() else [])
        _MANIFEST_BY_SEQ = {int(p["sequence"]): p for p in photos}
    return _MANIFEST_BY_SEQ


_MANIFEST_BY_SEQ: dict[int, dict] | None = None


@app.get("/walk", response_class=HTMLResponse)
def walk_strip():
    ctx = _get_active_cycle_state()
    # Seats speak in lot ids (BT-<seq>), the manifest in gallery photo ids.
    # Translate each seat member back to the manifest id at its sequence so
    # the strip can join them; a member that is not a BT id passes through.
    pid_by_seq = {int(p["sequence"]): str(p["photo_id"]) for p in ctx.photos}

    def manifest_pid(member: str) -> str:
        if member.startswith("BT-") and member[3:].isdigit():
            return pid_by_seq.get(int(member[3:]), member)
        return member

    translated = [
        replace(s, photo_ids=tuple(manifest_pid(m) for m in s.photo_ids))
        for s in ctx.seats
    ]
    return render_walk_strip(
        ctx.photos, translated,
        cycle_id=ctx.cycle_id, listing_id=ctx.listing_id,
    )


@app.get("/walk/photo/{seq}")
def walk_photo(seq: int):
    """One gallery thumbnail: cached bytes when the container has them, else a
    redirect to the CDN thumb the manifest recorded. A deployed --source build
    carries only the force-added evidence images, so the redirect is the normal
    path on Cloud Run; the 404 is reserved for a sequence the manifest never
    listed."""
    ctx = _get_active_cycle_state()
    entry = (
        ctx.manifest_by_seq.get(seq)
        if ctx.is_published_cycle
        else _manifest_by_sequence().get(seq)
    )
    if entry is None:
        raise HTTPException(status_code=404, detail="no such photo in the manifest")
    manifest_dir = (
        None
        if ctx.is_published_cycle
        else _resolve_repo_path("data/aug22_gallery_4160518/manifest.json").parent
    )
    path = _resolve_local_photo(entry.get("local_path"), manifest_dir=manifest_dir)
    if path is not None:
        payload = path.read_bytes()
        mime = "image/webp" if payload[:4] == b"RIFF" else "image/jpeg"
        return Response(content=payload, media_type=mime)
    if ctx.is_published_cycle and entry.get("source_object") and CYCLES is not None:
        try:
            payload = CYCLES.objects.get_bytes(str(entry["source_object"]))
            mime = "image/webp" if payload[:4] == b"RIFF" else "image/jpeg"
            return Response(content=payload, media_type=mime)
        except CycleNotFound:
            pass
    thumb = str(entry.get("thumb_url") or "")
    if thumb.startswith("//"):
        thumb = "https:" + thumb
    if thumb.startswith("https://"):
        return RedirectResponse(thumb, status_code=302)
    raise HTTPException(status_code=404, detail="no cached bytes and no CDN thumb")


@app.get("/api/lots")
def list_lots():
    ctx = _get_active_cycle_state()
    lots, decisions, summary = ctx.lots, ctx.decisions, ctx.summary
    by_id = {d.lot_id: d for d in decisions}
    out = []
    for l in lots:
        d = by_id.get(l.lot_id)
        out.append({
            "lot_id": l.lot_id,
            "caption": l.caption,
            "category": l.category,
            "fit_score": l.fit_score,
            "labor": (d.labor.value if d else l.labor.value),
            "coverage_gap": (d.coverage_gap.value if d else ""),
            "comp_low": l.comp.low if l.comp.source_count > 0 else None,
            "comp_high": l.comp.high if l.comp.source_count > 0 else None,
            "priority": d.priority.value if d else None,
            "max_bid": d.max_bid if d else None,
            "all_in": d.all_in if d else None,
            "auto_send": d.auto_send if d else False,
            "allocated": d.allocated if d else False,
            "decision": (
                "AUTO-SEND" if d and d.auto_send and d.allocated
                else "NEEDS APPROVAL" if d and d.allocated
                else "NEEDS DEEPER COMPS" if d and d.needs_deep_comps
                and d.reason.startswith("needs deeper comps")
                else "DEEP COMPS RETRY PENDING" if d and d.needs_deep_comps
                and d.reason.startswith("deep comps retry")
                else "PENDING DEEP COMPS" if d and d.needs_deep_comps
                else "PENDING RULING" if d and d.needs_mechanic_ruling
                else "SKIPPED"
            ),
            "reason": d.reason if d else None,
        })
    remainder = [
        opportunity
        for decision in decisions
        if (opportunity := remainder_opportunity(decision)) is not None
    ]
    return {
        "total": len(out),
        "summary": summary.__dict__,
        "lots": out,
        "contingent_remainder_opportunities": [
            {
                "lot_id": decision.lot_id,
                "source_lot_id": decision.lot_id.removesuffix("-R"),
                "committed_max": decision.committed_max,
                "committed_all_in": decision.committed_all_in,
                "directive": clerk_directive(decision),
            }
            for decision in remainder
        ],
    }


@app.get("/api/questions")
def list_questions():
    ctx = _get_active_cycle_state()
    queue_res = ctx.queue
    return {
        "accounting": queue_res.accounting(),
        "asked": [
            {
                "question_id": make_question_id(ctx.cycle_id, q),
                "expected_revision": _question_revision(ctx.cycle_id, q),
                "kind": q.kind.value,
                "category": q.category,
                "prompt": q.prompt,
                "lot_ids": list(q.lot_ids),
                "value_at_stake": q.value_at_stake,
                "confidence_gap": q.confidence_gap,
                "impact": q.impact,
            }
            for q in queue_res.asked
        ],
        "auto_answered_from_memory": [
            {
                "question_id": make_question_id(ctx.cycle_id, q),
                "question": q.prompt,
                "rule": r.answer,
                "learned_cycle": r.learned_cycle,
            }
            for q, r in queue_res.auto_answered
        ],
        "deferred": [
            {"kind": q.kind.value, "lot_ids": list(q.lot_ids), "prompt": q.prompt}
            for q in queue_res.deferred
        ],
        "dropped": [
            {"kind": q.kind.value, "lot_ids": list(q.lot_ids), "prompt": q.prompt}
            for q in queue_res.dropped
        ],
    }


def _apply_human_cap(
    decision: Decision, human_caps: dict[str, float] | None = None,
) -> Decision:
    caps = _read_desk().human_caps if human_caps is None else human_caps
    cap = caps.get(decision.lot_id)
    if cap is None:
        return decision
    if decision.needs_mechanic_ruling or decision.mechanic is BidMechanic.UNKNOWN:
        return decision
    try:
        snapped = snap_to_increment(cap)
    except ValueError:
        return decision
    if snapped < BID_INCREMENT:
        return decision
    priority = decision.priority
    if priority is Priority.SKIP:
        priority = Priority.C
    # A price the operator typed IS a kept decision — it seats before the
    # machine's own picks, evicting the cheapest of them if the cap is full.
    return replace(
        decision,
        operator_kept=True,
        max_bid=snapped,
        all_in=all_in_cost(snapped),
        needs_human_pricing=False,
        reason="operator cap",
        priority=priority,
    )


def _desk_snapshot(decisions, summary, lot_ids=None) -> dict:
    wanted = None if lot_ids is None else set(lot_ids)
    return {
        "allocated": summary.allocated,
        "committed_max": summary.committed_max,
        "committed_all_in": summary.committed_all_in,
        "decisions": {
            d.lot_id: {"allocated": d.allocated, "max_bid": d.max_bid}
            for d in decisions
            if wanted is None or d.lot_id in wanted
        },
    }


def _require_dict_payload(payload: Any) -> dict:
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="request body must be a JSON object")
    return payload


def _req_str(payload: dict, key: str, *, max_len: int = 256, detail: str | None = None) -> str:
    raw = payload.get(key)
    if not isinstance(raw, str):
        raise HTTPException(status_code=400, detail=detail or f"{key} must be a string")
    value = raw.strip()
    if not value:
        raise HTTPException(status_code=400, detail=detail or f"Missing {key}")
    if len(value) > max_len or "\x00" in value:
        raise HTTPException(status_code=400, detail=f"{key} exceeds maximum length or is invalid")
    return value


def _opt_str(
    payload: dict, key: str, *, default: str | None = "", max_len: int = 2000,
) -> str | None:
    raw = payload.get(key)
    if raw is None:
        return default
    if not isinstance(raw, str):
        raise HTTPException(status_code=400, detail=f"{key} must be a string")
    if len(raw) > max_len or "\x00" in raw:
        raise HTTPException(status_code=400, detail=f"{key} exceeds maximum length or is invalid")
    return raw


def _req_bool(payload: dict, key: str, *, detail: str | None = None) -> bool:
    if key not in payload:
        raise HTTPException(status_code=400, detail=detail or f"Missing {key}")
    raw = payload[key]
    if not isinstance(raw, bool):
        raise HTTPException(status_code=400, detail=f"{key} must be a boolean")
    return raw


def _req_finite_float(payload: dict, key: str, *, max_val: float = 1_000_000.0) -> float:
    raw = payload.get(key)
    if isinstance(raw, bool):
        raise HTTPException(status_code=400, detail=f"{key} must be a finite number")
    try:
        val = float(raw)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail=f"{key} must be a number")
    if not math.isfinite(val) or val > max_val:
        raise HTTPException(status_code=400, detail=f"{key} must be a finite number")
    return val


def _opt_revision(payload: dict) -> int | None:
    if "expected_revision" not in payload or payload["expected_revision"] is None:
        return None
    raw = payload["expected_revision"]
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        raise HTTPException(
            status_code=400, detail="expected_revision must be a non-negative integer",
        )
    return raw


def _require_operator(x_operator_token: str | None) -> None:
    expected = (os.environ.get("OPERATOR_TOKEN") or "").strip()
    if os.environ.get("K_SERVICE") and not expected:
        raise HTTPException(
            status_code=503,
            detail="operator actions are disabled until OPERATOR_TOKEN is configured",
        )
    if not expected:
        return
    provided = (x_operator_token or "").strip()
    if not hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8")):
        raise HTTPException(status_code=401, detail="operator token required")


def _verify_oidc_token(token: str, audience: str | None) -> dict:
    from google.auth.transport import requests as google_requests
    from google.oauth2 import id_token

    return id_token.verify_oauth2_token(token, google_requests.Request(), audience=audience)


def _require_eventarc_auth(authorization: str | None) -> None:
    explicit_invoker = (os.environ.get("BTF_EVENTARC_INVOKER_EMAIL") or "").strip()
    in_cloud = bool(os.environ.get("K_SERVICE"))
    if not in_cloud and not explicit_invoker:
        return
    expected_email = explicit_invoker
    if not expected_email:
        project = (os.environ.get("GOOGLE_CLOUD_PROJECT") or "").strip()
        sa_name = (
            os.environ.get("BTF_RUNTIME_ACCOUNT_NAME") or "blue-toad-fleet-runtime"
        ).strip()
        if project:
            expected_email = f"{sa_name}@{project}.iam.gserviceaccount.com"
    if not expected_email:
        raise HTTPException(
            status_code=503,
            detail="Eventarc invoker identity is not configured",
        )
    header = (authorization or "").strip()
    if not header.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Eventarc bearer token required")
    token = header[7:].strip()
    if not token:
        raise HTTPException(status_code=401, detail="Eventarc bearer token required")
    audience = (os.environ.get("BTF_EVENTARC_AUDIENCE") or "").strip() or None
    try:
        claims = _verify_oidc_token(token, audience)
    except Exception as exc:
        raise HTTPException(status_code=401, detail="invalid Eventarc OIDC token") from exc
    claim_email = str((claims or {}).get("email") or "").strip()
    if not (claims or {}).get("email_verified") or not hmac.compare_digest(
        claim_email.encode("utf-8"), expected_email.encode("utf-8"),
    ):
        raise HTTPException(status_code=403, detail="unauthorized Eventarc invoker")


def _operator_actor() -> str:
    return (os.environ.get("OPERATOR_ACTOR") or "authenticated_operator").strip()


def _require_cycle_operator(x_operator_token: str | None) -> None:
    """Keep the cycle boundary explicit even though all mutations share auth."""
    _require_operator(x_operator_token)


def _configured_cycles():
    if CYCLES is None:
        raise HTTPException(
            status_code=503,
            detail="cycle storage is disabled; set BTF_CYCLE_BUCKET",
        )
    return CYCLES


_CYCLE_METADATA_ERRORS = (
    CycleNotFound,
    json.JSONDecodeError,
    UnicodeDecodeError,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
)


def _launch_staged_cycle(request) -> dict:
    repo = _configured_cycles()
    if CYCLE_JOBS is None or not CYCLE_JOBS.configured:
        raise HTTPException(
            status_code=503,
            detail="cycle processor is disabled; set BTF_CYCLE_JOB",
        )
    try:
        claimed = repo.claim_launch(request)
    except CycleNotFound as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if not claimed:
        try:
            status = repo.read_status(request)
        except _CYCLE_METADATA_ERRORS:
            status = CycleStatus.make(
                request,
                "running",
                "launch already claimed; status metadata unavailable",
            )
        return {"launched": False, "deduplicated": True, "status": status.as_dict()}
    try:
        operation = CYCLE_JOBS.launch(request)
    except Exception as exc:
        # Eventarc retries are useful only if a transient launch failure can
        # release the idempotency claim.
        repo.release_launch(request)
        try:
            repo.write_status(CycleStatus.make(request, "failed", str(exc)[:1000]))
        except (CycleConflict, *_CYCLE_METADATA_ERRORS):
            pass
        print(f"[!] Cycle job launch failed for {request.cycle_id}: {exc}", file=sys.stderr)
        raise HTTPException(
            status_code=502, detail="failed to launch Cloud Run cycle processor",
        ) from exc
    status = CycleStatus.make(
        request, "running", "Cloud Run Job accepted the staged cycle",
        operation_name=operation,
    )
    try:
        repo.write_status(status)
    except CycleConflict:
        try:
            status = repo.read_status(request)
        except _CYCLE_METADATA_ERRORS:
            pass
    except _CYCLE_METADATA_ERRORS:
        pass
    return {"launched": True, "deduplicated": False,
            "operation_name": operation, "status": status.as_dict()}


@app.post("/api/cycles/start", status_code=202)
def start_cycle(
    payload: dict = Body(...),
    x_operator_token: str | None = Header(default=None),
):
    """Explicitly start a fully staged cycle; never accepts local file paths."""
    _require_cycle_operator(x_operator_token)
    body = _require_dict_payload(payload)
    cycle_id = _req_str(body, "cycle_id", max_len=64, detail="cycle_id is required")
    shop_raw = _opt_str(body, "shop_id", default=SHOP_ID, max_len=64)
    shop_id = (shop_raw or SHOP_ID).strip() or SHOP_ID
    repo = _configured_cycles()
    try:
        request = repo.read_request(shop_id, cycle_id)
    except _CYCLE_METADATA_ERRORS as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if not repo.is_ready(request):
        try:
            repo.mark_ready(request)
        except CycleConflict:
            # A simultaneous console click or Eventarc delivery won the race.
            if not repo.is_ready(request):
                raise
        except _CYCLE_METADATA_ERRORS as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
    return _launch_staged_cycle(request)


@app.post("/api/events/storage", status_code=202)
def storage_event(
    payload: dict = Body(...),
    authorization: str | None = Header(default=None),
):
    """Eventarc receiver. Only a durable READY marker can launch work."""
    _require_eventarc_auth(authorization)
    body = _require_dict_payload(payload)
    data = body.get("data") if isinstance(body.get("data"), dict) else body
    raw_bucket = data.get("bucket")
    raw_name = data.get("name")
    if raw_bucket is not None and not isinstance(raw_bucket, str):
        raise HTTPException(status_code=400, detail="bucket must be a string")
    if raw_name is not None and not isinstance(raw_name, str):
        raise HTTPException(status_code=400, detail="name must be a string")
    bucket = (raw_bucket or "").removeprefix("gs://").rstrip("/")
    name = raw_name or ""
    expected_bucket = os.environ.get("BTF_CYCLE_BUCKET", "").removeprefix("gs://").rstrip("/")
    if not expected_bucket or bucket != expected_bucket:
        return {"ignored": True, "reason": "unexpected bucket"}
    parts = name.split("/")
    if (len(parts) != 6 or parts[0] != "shops" or parts[2] != "cycles"
            or parts[4:] != ["control", "READY.json"]):
        return {"ignored": True, "reason": "not a cycle READY marker"}
    shop_id, cycle_id = parts[1], parts[3]
    repo = _configured_cycles()
    try:
        request = repo.read_request(shop_id, cycle_id)
    except _CYCLE_METADATA_ERRORS as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return _launch_staged_cycle(request)


@app.get("/api/cycles/current")
def current_cycle():
    repo = _configured_cycles()
    try:
        active = repo.get_json(repo.active_name(SHOP_ID))
        if not isinstance(active, dict) or not isinstance(active.get("cycle_id"), str):
            raise CycleNotFound("no completed cycle")
        request = repo.read_request(SHOP_ID, active["cycle_id"])
        status = repo.read_status(request)
    except _CYCLE_METADATA_ERRORS as exc:
        raise HTTPException(status_code=404, detail="no completed cycle") from exc
    return {
        "active": active,
        "request": request.as_dict(),
        "status": status.as_dict(),
    }


@app.get("/api/cycles/{cycle_id}")
def cycle_status(cycle_id: str):
    repo = _configured_cycles()
    try:
        request = repo.read_request(SHOP_ID, cycle_id)
        status = repo.read_status(request)
        ready = repo.is_ready(request)
    except _CYCLE_METADATA_ERRORS as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {
        "request": request.as_dict(),
        "status": status.as_dict(),
        "ready": ready,
    }


@app.post("/api/sheet/elect")
def elect_sheet_lot(
    payload: dict = Body(...),
    x_operator_token: str | None = Header(default=None),
):
    _require_operator(x_operator_token)
    body = _require_dict_payload(payload)
    if "lot_id" not in body or "want" not in body:
        raise HTTPException(status_code=400, detail="Missing lot_id or want")
    lot_id = _req_str(body, "lot_id", max_len=64, detail="Missing lot_id or want")
    want = _req_bool(body, "want", detail="Missing lot_id or want")
    with _SERVER_LOCK:
        ctx = _get_active_cycle_state()
        cycle_id = ctx.cycle_id
        decisions, summary = ctx.decisions, ctx.summary
        by_id = {d.lot_id: d for d in decisions}
        if lot_id not in by_id:
            raise HTTPException(status_code=404, detail="lot is not on the current sheet")
        before = _desk_snapshot(decisions, summary, [lot_id])
        decision = by_id[lot_id]
        desk = _read_desk(cycle_id)
        declined = set(desk.declined)
        was_declined = lot_id in declined
        if want:
            if decision.needs_mechanic_ruling or decision.mechanic is BidMechanic.UNKNOWN:
                raise HTTPException(
                    status_code=409,
                    detail="lot needs a grouping ruling before it can enter the envelope",
                )
            if decision.max_bid is None and lot_id not in desk.human_caps:
                raise HTTPException(
                    status_code=409,
                    detail="lot needs a number before it can enter the envelope",
                )
            declined.discard(lot_id)
        else:
            declined.add(lot_id)
        _write_desk(cycle_id=cycle_id, declined=declined)
        after_ctx = _get_active_cycle_state()
        after = _desk_snapshot(after_ctx.decisions, after_ctx.summary, [lot_id])
        if want and not after["decisions"][lot_id]["allocated"]:
            if was_declined:
                declined.add(lot_id)
                _write_desk(cycle_id=cycle_id, declined=declined)
            raise HTTPException(
                status_code=409,
                detail=f"allocate refused — over the ${ctx.budget_cap:g} cap",
            )
    AUDIT.record(
        actor="operator",
        kind="sheet_elect",
        detail={"lot_id": lot_id, "want": want},
    )
    return {
        "status": "applied",
        "lot_id": lot_id,
        "want": want,
        "before": before,
        "after": after,
        "money_changed": before["committed_all_in"] != after["committed_all_in"],
    }


@app.post("/api/sheet/price")
def price_sheet_lot(
    payload: dict = Body(...),
    x_operator_token: str | None = Header(default=None),
):
    _require_operator(x_operator_token)
    body = _require_dict_payload(payload)
    cap = _req_finite_float(body, "max_bid")
    lot_id = _req_str(body, "lot_id", max_len=64, detail="Missing lot_id")
    if cap < BID_INCREMENT:
        raise HTTPException(status_code=400, detail="max_bid must be at least $5")
    snapped = snap_to_increment(cap)
    if snapped < BID_INCREMENT:
        raise HTTPException(status_code=400, detail="max_bid must be at least $5")
    with _SERVER_LOCK:
        ctx = _get_active_cycle_state()
        cycle_id = ctx.cycle_id
        decisions, summary = ctx.decisions, ctx.summary
        by_id = {d.lot_id: d for d in decisions}
        if lot_id not in by_id:
            raise HTTPException(status_code=404, detail="lot is not on the current sheet")
        target = by_id[lot_id]
        if target.needs_mechanic_ruling or target.mechanic is BidMechanic.UNKNOWN:
            raise HTTPException(
                status_code=409,
                detail="lot needs a grouping ruling before pricing",
            )
        before = _desk_snapshot(decisions, summary, [lot_id])
        prev_desk = _read_desk(cycle_id)
        new_caps = dict(prev_desk.human_caps)
        new_caps[lot_id] = snapped
        new_declined = set(prev_desk.declined)
        new_declined.discard(lot_id)
        _write_desk(cycle_id=cycle_id, declined=new_declined, human_caps=new_caps)
        after_ctx = _get_active_cycle_state()
        after = _desk_snapshot(after_ctx.decisions, after_ctx.summary, [lot_id])
        if not after["decisions"][lot_id]["allocated"]:
            _write_desk(
                cycle_id=cycle_id,
                declined=prev_desk.declined,
                human_caps=prev_desk.human_caps,
            )
            raise HTTPException(
                status_code=409,
                detail=f"allocate refused — over the ${ctx.budget_cap:g} cap",
            )
    AUDIT.record(
        actor="operator",
        kind="sheet_price",
        detail={"lot_id": lot_id, "max_bid": snapped},
    )
    return {
        "status": "applied",
        "lot_id": lot_id,
        "max_bid": snapped,
        "before": before,
        "after": after,
        "money_changed": (
            before["committed_all_in"] != after["committed_all_in"]
            or before["decisions"][lot_id]["max_bid"] != after["decisions"][lot_id]["max_bid"]
        ),
    }


def _bt_id_for_seq(seq, manifest_by_seq: dict[int, dict] | None = None) -> str:
    if isinstance(seq, (bool, float)):
        raise HTTPException(status_code=400, detail="seq_a and seq_b must be integers")
    if isinstance(seq, int):
        n = seq
    elif isinstance(seq, str):
        try:
            n = int(seq.strip())
        except ValueError:
            raise HTTPException(status_code=400, detail="seq_a and seq_b must be integers")
    else:
        raise HTTPException(status_code=400, detail="seq_a and seq_b must be integers")
    lookup = _manifest_by_sequence() if manifest_by_seq is None else manifest_by_seq
    if lookup.get(n) is None:
        raise HTTPException(status_code=404, detail="no such photo in the manifest")
    return f"BT-{n:03d}"


def _same_lot(seats, photo_a: str, photo_b: str) -> bool:
    lots = {pid: seat.lot_id for seat in seats for pid in seat.photo_ids}
    return lots.get(photo_a) is not None and lots.get(photo_a) == lots.get(photo_b)


@app.post("/api/walk/edge")
def walk_edge(
    payload: dict = Body(...),
    x_operator_token: str | None = Header(default=None),
):
    _require_operator(x_operator_token)
    body = _require_dict_payload(payload)
    status = _req_str(
        body, "status", max_len=32, detail="status must be approved or rejected",
    )
    if status not in {"approved", "rejected"}:
        raise HTTPException(status_code=400, detail="status must be approved or rejected")
    with _SERVER_LOCK:
        ctx = _get_active_cycle_state()
        cycle_id = ctx.cycle_id
        manifest_seq = (
            ctx.manifest_by_seq if ctx.is_published_cycle else _manifest_by_sequence()
        )
        a = _bt_id_for_seq(body.get("seq_a"), manifest_seq)
        b = _bt_id_for_seq(body.get("seq_b"), manifest_seq)
        if a == b:
            raise HTTPException(status_code=400, detail="need two distinct photos")
        pair = frozenset({a, b})
        before = {"same_lot": _same_lot(ctx.seats, a, b), "photo_a": a, "photo_b": b}
        desk = _read_desk(cycle_id)
        approved = set(desk.walk_approved)
        rejected = set(desk.walk_rejected)
        if status == "approved":
            rejected.discard(pair)
            approved.add(pair)
        else:
            approved.discard(pair)
            rejected.add(pair)
        _write_desk(cycle_id=cycle_id, walk_approved=approved, walk_rejected=rejected)
        after_ctx = _get_active_cycle_state()
        after = {"same_lot": _same_lot(after_ctx.seats, a, b), "photo_a": a, "photo_b": b}
    AUDIT.record(
        actor="operator",
        kind="walk_edge",
        detail={
            "seq_a": int(body["seq_a"]),
            "seq_b": int(body["seq_b"]),
            "status": status,
            "before": before,
            "after": after,
        },
    )
    return {
        "status": "applied",
        "seq_a": int(body["seq_a"]),
        "seq_b": int(body["seq_b"]),
        "edge_status": status,
        "before": before,
        "after": after,
    }


@app.post("/api/answer")
def answer_question(
    payload: dict = Body(...),
    x_operator_token: str | None = Header(default=None),
):
    """Record or promote an operator answer on the current desk queue.

    ``appraisal_source="cached_sheet"`` and ``pending_reappraisal=False`` are
    explicitly fail-closed: ``lot_grouping`` rulings recompute allocation
    deterministically in-process, ``scope`` / ``policy`` / ``appetite`` persist
    to ``RULES`` for queue auto-answering and future cycles without invoking
    live Vertex re-appraisal, and object-specific ``mark`` / ``condition``
    answers are audited only (explicit re-appraisal uses ``POST /api/appraise``).
    """
    _require_operator(x_operator_token)
    body = _require_dict_payload(payload)
    qid = _req_str(body, "question_id", max_len=128, detail="Missing question_id or answer")
    ans = _req_str(body, "answer", max_len=4000, detail="Missing question_id or answer")
    expected_rev = _opt_revision(body)

    unpromoted_result = None
    with _SERVER_LOCK:
        ctx = _get_active_cycle_state()
        cycle_id = ctx.cycle_id
        decisions, summary, queue_res = ctx.decisions, ctx.summary, ctx.queue
        by_id = {make_question_id(cycle_id, q): q for q in queue_res.asked}
        question = by_id.get(qid)
        if question is None:
            if expected_rev is not None:
                raise HTTPException(
                    status_code=409,
                    detail="question or authority revision is stale; reload the queue",
                )
            raise HTTPException(
                status_code=404, detail="question is not on the current desk queue",
            )

        before = {
            "asked": len(queue_res.asked),
            "auto_answered": len(queue_res.auto_answered),
            "allocated": [d.lot_id for d in decisions if d.allocated],
            "committed_max": summary.committed_max,
            "committed_all_in": summary.committed_all_in,
            "decisions": {
                decision.lot_id: {
                    "allocated": decision.allocated,
                    "mechanic": decision.mechanic.value,
                    "unit_count": decision.unit_count,
                    "units_wanted": decision.units_wanted,
                    "max_bid": decision.max_bid,
                    "committed_max": decision.committed_max,
                }
                for decision in decisions
                if decision.lot_id in question.lot_ids
            },
        }

        promoted = learn([(question, ans)], cycle=cycle_id)
        learned_rulings = learn_rulings([(question, ans)], cycle=cycle_id)
        stored = None
        authority_type = None
        if not promoted and not learned_rulings:
            unpromoted_result = {
                "status": "recorded",
                "promoted": False,
                "reason": (
                    "object-specific answers are audited only and do not "
                    "re-appraise cached lots or become standing memory"
                ),
                "question_id": qid,
                "affected_lots": list(question.lot_ids),
                "before": before,
                "after": before,
                "appraisal_source": "cached_sheet",
                "pending_reappraisal": False,
            }
        else:
            try:
                if learned_rulings:
                    ruling = learned_rulings[0]
                    stored = RULES.put_ruling(LotRulingRecord(
                        shop_id=SHOP_ID,
                        cycle_id=cycle_id,
                        kind=ruling.kind,
                        lot_ids=ruling.lot_ids,
                        cluster_id=ruling.cluster_id,
                        answer=ruling.answer,
                        source_question_id=qid,
                        actor=_operator_actor(),
                    ), expected_revision=expected_rev)
                    authority_type = "lot_ruling"
                else:
                    new_rule = promoted[0]
                    stored = RULES.put(StandingRuleRecord(
                        shop_id=SHOP_ID,
                        kind=new_rule.kind,
                        category=new_rule.category,
                        answer=new_rule.answer,
                        learned_cycle=new_rule.learned_cycle,
                        source_question_id=qid,
                        actor=_operator_actor(),
                    ), expected_revision=expected_rev)
                    authority_type = "standing_policy"
            except MemoryConflict as e:
                raise HTTPException(status_code=409, detail=str(e)) from e

            after_ctx = _get_active_cycle_state()
            after_decisions = after_ctx.decisions
            after_summary = after_ctx.summary
            after_queue = after_ctx.queue
            after = {
                "asked": len(after_queue.asked),
                "auto_answered": len(after_queue.auto_answered),
                "allocated": [d.lot_id for d in after_decisions if d.allocated],
                "committed_max": after_summary.committed_max,
                "committed_all_in": after_summary.committed_all_in,
                "decisions": {
                    decision.lot_id: {
                        "allocated": decision.allocated,
                        "mechanic": decision.mechanic.value,
                        "unit_count": decision.unit_count,
                        "units_wanted": decision.units_wanted,
                        "max_bid": decision.max_bid,
                        "committed_max": decision.committed_max,
                    }
                    for decision in after_decisions
                    if decision.lot_id in question.lot_ids
                },
            }
            standing_rules_count = len(current_rules())
            lot_rulings_count = len(current_rulings(cycle_id))

    if unpromoted_result is not None:
        AUDIT.record(
            actor="operator",
            kind="answer",
            detail={"question_id": qid, "status": "recorded", "promoted": False},
        )
        return unpromoted_result

    AUDIT.record(
        actor="operator",
        kind="answer",
        detail={
            "question_id": qid,
            "status": "applied",
            "authority_type": authority_type,
        },
    )
    return {
        "status": "applied",
        "promoted": True,
        "question_id": qid,
        "authority_type": authority_type,
        "rule": {
            "rule_id": (stored.ruling_id if authority_type == "lot_ruling"
                        else stored.rule_id),
            "revision": stored.revision,
            "kind": stored.kind.value,
            "category": getattr(stored, "category", question.category),
            "answer": stored.answer,
            "learned_cycle": (stored.cycle_id if authority_type == "lot_ruling"
                              else stored.learned_cycle),
            "source_question_id": stored.source_question_id,
            "lot_ids": list(getattr(stored, "lot_ids", ())),
            "cluster_id": getattr(stored, "cluster_id", None),
        },
        "affected_lots": list(question.lot_ids),
        "before": before,
        "after": after,
        "appraisal_source": "cached_sheet",
        "pending_reappraisal": False,
        # Totals alone cannot see an answer under abundance: the greedy refills
        # a freed envelope with the next-cheapest lots, so a x3 -> straight
        # ruling that frees $57.50 leaves the cap exactly as full as before.
        # Money changed if the totals moved OR any lot's terms or seat did.
        "money_changed": (
            before["committed_max"] != after["committed_max"]
            or before["committed_all_in"] != after["committed_all_in"]
            or before["allocated"] != after["allocated"]
            or before["decisions"] != after["decisions"]
        ),
        "standing_rules_count": standing_rules_count,
        "lot_rulings_count": lot_rulings_count,
    }


@app.get("/api/memory")
def list_memory():
    ctx = _get_active_cycle_state()
    rules = current_rules()
    rulings = current_rulings(ctx.cycle_id)
    return {
        "backend": getattr(RULES, "backend_name", "unknown"),
        "durable": bool(getattr(RULES, "durable", False)),
        "shop_id": SHOP_ID,
        "rules": [
            {
                "kind": r.kind.value,
                "category": r.category,
                "answer": r.answer,
                "learned_cycle": r.learned_cycle,
            }
            for r in rules
        ],
        "lot_rulings": [
            {
                "kind": ruling.kind.value,
                "answer": ruling.answer,
                "learned_cycle": ruling.learned_cycle,
                "lot_ids": list(ruling.lot_ids),
                "cluster_id": ruling.cluster_id,
            }
            for ruling in rulings
        ],
    }


@app.post("/api/appraise")
def appraise_live(
    payload: dict = Body(...),
    x_operator_token: str | None = Header(default=None),
):
    """Run an on-demand live Vertex AI appraisal on a lot."""
    _require_operator(x_operator_token)
    body = _require_dict_payload(payload)
    lot_id = _req_str(body, "lot_id", max_len=64, detail="Missing lot_id")
    caption = _opt_str(body, "caption", default="", max_len=2000) or ""
    category_hint = _opt_str(body, "category_hint", default=None, max_len=200)

    photo_bytes = cached_photo_bytes(lot_id)
    if photo_bytes is None:
        raise HTTPException(
            status_code=404,
            detail=f"No cached photo for {lot_id}; cannot appraise from a caption alone.",
        )

    try:
        raw_result = engine.appraise_lot(
            lot_id=lot_id,
            caption=caption,
            image_bytes=photo_bytes,
            category_hint=category_hint,
            standing_rules=current_rules(),
        )
        appraisal, questions = engine.parse_appraisal_to_domain(raw_result)
        return {
            "status": "success",
            "model_used": raw_result.get("model_used"),
            "appraisal": {
                "lot_id": appraisal.lot_id,
                "category": appraisal.category,
                "identification": appraisal.identification,
                "confidence": appraisal.confidence.value,
                "est_value_hint": appraisal.est_value_hint,
            },
            "questions": [
                {
                    "kind": q.kind.value,
                    "prompt": q.prompt,
                    "wants_photo": q.wants_photo,
                    "confidence_gap": q.confidence_gap,
                }
                for q in questions
            ],
        }
    except Exception as e:
        print(f"[!] Vertex AI appraisal failed for {lot_id}: {e}", file=sys.stderr)
        raise HTTPException(status_code=500, detail="Vertex AI appraisal failed")


@app.post("/api/decompose")
def decompose_live(
    payload: dict = Body(...),
    x_operator_token: str | None = Header(default=None),
):
    """Spatially isolate and itemize one cached gallery photo."""
    _require_operator(x_operator_token)
    body = _require_dict_payload(payload)
    lot_id = _req_str(body, "lot_id", max_len=64, detail="Missing lot_id")
    caption = _opt_str(body, "caption", default="", max_len=2000) or ""
    spatial_context = _opt_str(body, "spatial_context", default=None, max_len=2000)
    container_type = _opt_str(body, "container_type", default=None, max_len=64)
    spatial_boundary = body.get("spatial_boundary")
    if spatial_boundary is not None and not isinstance(spatial_boundary, dict):
        raise HTTPException(status_code=400, detail="spatial_boundary must be an object")
    photo_bytes = cached_photo_bytes(lot_id)
    if photo_bytes is None:
        raise HTTPException(
            status_code=404,
            detail=f"No cached photo for {lot_id}; cannot decompose from a caption alone.",
        )
    try:
        result = engine.decompose_container(
            lot_id=lot_id,
            caption=caption,
            image_bytes=photo_bytes,
            spatial_boundary=spatial_boundary,
            spatial_context=spatial_context,
            container_type=container_type,
        )
        return {"status": "success", "decomposition": result}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        print(f"[!] Vertex AI decomposition failed for {lot_id}: {e}", file=sys.stderr)
        raise HTTPException(status_code=500, detail="Vertex AI decomposition failed")


@app.get("/api/email", response_class=PlainTextResponse)
def get_absentee_email():
    ctx = _get_active_cycle_state()
    if ctx.is_published_cycle:
        return compile_absentee_email(
            to=ctx.email_to,
            subject=(
                f"Absentee Bids - {ctx.auction_title} - {ctx.auction_date} "
                "(Bidder: Richmond General)"
            ),
            auction_date=ctx.auction_date,
            venue=ctx.venue,
            deadline=ctx.deadline,
            lots=ctx.lots,
            decisions=ctx.decisions,
        )
    return compile_absentee_email(
        to=ctx.email_to,
        subject="Absentee Bids - August 22 Antique & Estate Auction (Bidder: Richmond General)",
        auction_date=ctx.auction_date,
        venue=ctx.venue,
        lots=ctx.lots,
        decisions=ctx.decisions,
    )


if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("PORT", 8080))
    uvicorn.run(app, host="0.0.0.0", port=port)
