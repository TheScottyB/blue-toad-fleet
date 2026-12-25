"""Tier-5 adversarial hardening regression tests (G1–G6)."""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest
from PIL import Image
from starlette.testclient import TestClient

from src.appraisal import Confidence as AppConfidence, QuestionKind
from src.appraiser.engine import AppraisalEngine
from src.bidmath import snap_to_increment
from src.cycles import CycleRepository, CycleRequest, CycleStatus, LocalObjectStore
from src.memory.store import DeskStateRecord, LotRulingRecord, StandingRuleRecord
from src.pipeline.aug22 import operator_lot_inputs


@pytest.fixture
def isolated_server(monkeypatch):
    import src.server as server

    server.reset_rule_store()
    server.reset_operator_sheet()
    server.reset_walk_edits()
    server.reset_audit()
    server._PUBLISHED_CYCLE_CACHE.clear()
    server._MANIFEST_BY_SEQ = None
    monkeypatch.delenv("K_SERVICE", raising=False)
    monkeypatch.delenv("OPERATOR_TOKEN", raising=False)
    yield server
    server.reset_rule_store()
    server.reset_operator_sheet()
    server.reset_walk_edits()
    server.reset_audit()
    server._PUBLISHED_CYCLE_CACHE.clear()
    server._MANIFEST_BY_SEQ = None


def _jpeg_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (560, 420), (40, 80, 120)).save(buf, format="JPEG")
    return buf.getvalue()


def _cycle_request(**overrides) -> CycleRequest:
    values = {
        "cycle_id": "2026-10-10",
        "listing_id": "778899",
        "auction_title": "October Estate Sale",
        "auction_date": "2026-10-10",
        "timezone_name": "America/Chicago",
        "venue": "200 Test Lane, Genoa City, WI",
        "deadline": "2026-10-09T20:00:00-05:00",
        "budget_cap": 600.0,
        "auto_send_threshold": 35.0,
    }
    values.update(overrides)
    return CycleRequest(**values)


def _stage_gallery(
    tmp_path: Path,
    *,
    request: CycleRequest | None = None,
    captions: tuple[str, ...] = ("Lot 1 - Vintage brass telescope", "#42 - Brass pocket compass"),
    ready: bool = True,
):
    req = request or _cycle_request()
    source = tmp_path / "gallery"
    images = source / "images"
    images.mkdir(parents=True, exist_ok=True)
    img_bytes = _jpeg_bytes()
    photos = []
    for seq, caption in enumerate(captions, start=1):
        pid = f"p{seq:03d}"
        filename = f"{seq:03d}_{pid}.jpg"
        (images / filename).write_bytes(img_bytes)
        photos.append({
            "sequence": seq,
            "photo_id": pid,
            "filename": filename,
            "caption": caption,
            "has_caption": bool(caption.strip()),
            "thumb_url": f"//example/{pid}_th",
            "full_url": f"//example/{pid}_fl",
            "local_path": f"images/{filename}",
        })
    (source / "manifest.json").write_text(json.dumps({
        "listing_id": req.listing_id,
        "total_photos": len(photos),
        "captioned_photos": sum(1 for p in photos if p["has_caption"]),
        "photos": photos,
    }))
    objects = LocalObjectStore(tmp_path / "objects")
    repo = CycleRepository(objects)
    repo.stage_directory(req, source, ready=ready)
    return repo, req, objects


# ---------------------------------------------------------------------------
# G1: Published cycle lot ID alignment with caption lot numbers
# ---------------------------------------------------------------------------

def test_g1_published_cycle_with_caption_lot_number_aligns_bt_id(
    isolated_server, tmp_path, monkeypatch,
):
    from src.cycles import worker

    repo, req, objects = _stage_gallery(
        tmp_path,
        captions=(
            "Lot 1 - Vintage brass telescope",
            "#42 - Brass pocket compass",
        ),
        ready=True,
    )

    monkeypatch.setenv("BTF_CYCLE_LOCAL_ROOT", str(objects.root))
    monkeypatch.setenv("BTF_CYCLE_ID", req.cycle_id)
    monkeypatch.setenv("BTF_SHOP_ID", req.shop_id)
    monkeypatch.setattr(worker, "_load_standing_rules", lambda _shop_id: ())

    def fake_triage(self, photos, cache_path=None, **_kwargs):
        rows = [
            {
                "photo_id": p["photo_id"],
                "is_lot": True,
                "same_lot_as_previous": False,
                "category": "nautical",
                "summary": p["caption"],
                "fit_score": 0.9,
                "worth_appraising": True,
                "needs_decomposition": False,
                "model_used": "gemini-test",
            }
            for p in photos
        ]
        if cache_path:
            Path(cache_path).write_text(json.dumps(rows))
        return rows

    def fake_enrichment(
        self,
        candidates,
        decomposition_candidates=(),
        appraisal_cache_path=None,
        decomposition_cache_path=None,
        appraisal_result_callback=None,
        **_kwargs,
    ):
        rows = [
            {
                "lot_id": c["lot_id"],
                "identification": c["caption"],
                "category": "nautical",
                "fit_score": 0.9,
                "condition_penalty": 0.0,
                "confidence": "high",
                "value_magnitude_hint": 90.0,
                "is_container": False,
                "contents": [],
                "questions": [],
                "model_used": "gemini-test",
            }
            for c in candidates
        ]
        if appraisal_result_callback is not None:
            for row in rows:
                appraisal_result_callback(row)
        if appraisal_cache_path:
            Path(appraisal_cache_path).write_text(json.dumps(rows))
        if decomposition_cache_path:
            Path(decomposition_cache_path).write_text("[]")
        return rows, []

    from src.appraiser.pricing import GroundedPrice

    def fake_price_lot_grounded(self, identification, category, **_kwargs):
        return GroundedPrice(
            low=80.0,
            high=100.0,
            sold_comp_count=4,
            sources=["https://www.ebay.com/itm/123"],
        )

    monkeypatch.setattr(AppraisalEngine, "run_triage_batch", fake_triage)
    monkeypatch.setattr(
        AppraisalEngine, "run_enrichment_appraisal_pipeline", fake_enrichment,
    )
    monkeypatch.setattr(
        AppraisalEngine, "price_lot_grounded", fake_price_lot_grounded,
    )

    assert worker.run_cycle() == 0

    monkeypatch.setattr(isolated_server, "CYCLES", repo)
    isolated_server._PUBLISHED_CYCLE_CACHE.clear()
    client = TestClient(isolated_server.app)

    lots_resp = client.get("/api/lots").json()
    assert lots_resp["total"] == 2
    assert [row["lot_id"] for row in lots_resp["lots"]] == ["BT-001", "BT-002"]
    assert all(row["allocated"] is True for row in lots_resp["lots"])
    assert all(row["max_bid"] == 30.0 for row in lots_resp["lots"])
    assert lots_resp["summary"]["allocated"] == 2
    assert lots_resp["summary"]["committed_max"] == 60.0

    email_resp = client.get("/api/email")
    assert email_resp.status_code == 200
    assert "BT-001" in email_resp.text
    assert "BT-002" in email_resp.text
    assert client.get("/walk").status_code == 200
    assert client.get("/").status_code == 200


# ---------------------------------------------------------------------------
# G2: _launch_staged_cycle() guards missing/corrupt status/status.json
# ---------------------------------------------------------------------------

def test_g2_launch_staged_cycle_handles_missing_and_corrupt_status_json(
    isolated_server, tmp_path, monkeypatch,
):
    class GoodLauncher:
        configured = True

        def __init__(self):
            self.calls = 0

        def launch(self, _request):
            self.calls += 1
            return "operations/good-123"

    class FailingLauncher:
        configured = True

        def launch(self, _request):
            raise RuntimeError("cloud run unreachable")

    repo, req, objects = _stage_gallery(tmp_path, ready=True)
    monkeypatch.setattr(isolated_server, "CYCLES", repo)
    monkeypatch.setenv("BTF_CYCLE_BUCKET", "test-cycle-bucket")
    client = TestClient(isolated_server.app, raise_server_exceptions=False)

    # 1 & 2. Deduplicated launch when status.json is missing or corrupt -> 202 (no 500)
    launcher = GoodLauncher()
    monkeypatch.setattr(isolated_server, "CYCLE_JOBS", launcher)
    assert repo.claim_launch(req) is True

    objects.delete(repo.status_name(req))
    resp_missing = client.post("/api/cycles/start", json={"cycle_id": req.cycle_id})
    assert resp_missing.status_code == 202
    assert resp_missing.json()["deduplicated"] is True
    assert resp_missing.json()["launched"] is False
    assert launcher.calls == 0

    objects.put_bytes(
        repo.status_name(req), b"{corrupt", content_type="application/json",
    )
    resp_corrupt_dedup = client.post("/api/events/storage", json={
        "data": {"bucket": "test-cycle-bucket", "name": repo.ready_name(req)},
    })
    assert resp_corrupt_dedup.status_code == 202
    assert resp_corrupt_dedup.json()["deduplicated"] is True
    assert launcher.calls == 0

    # 3. FailingLauncher + corrupt status.json -> preserves 502 and releases claim
    repo.release_launch(req)
    monkeypatch.setattr(isolated_server, "CYCLE_JOBS", FailingLauncher())
    resp_fail = client.post("/api/cycles/start", json={"cycle_id": req.cycle_id})
    assert resp_fail.status_code == 502
    assert not objects.exists(repo.launch_name(req))

    # 4. GoodLauncher + corrupt status.json -> 202 (no 500 masking accepted job)
    monkeypatch.setattr(isolated_server, "CYCLE_JOBS", launcher)
    resp_ok = client.post("/api/cycles/start", json={"cycle_id": req.cycle_id})
    assert resp_ok.status_code == 202
    assert resp_ok.json()["launched"] is True
    assert resp_ok.json()["operation_name"] == "operations/good-123"
    assert resp_ok.json()["status"]["state"] == "running"


# ---------------------------------------------------------------------------
# G3: Strict pre-coercion types in from_dict()
# ---------------------------------------------------------------------------

def _valid_request_dict() -> dict:
    return _cycle_request().as_dict()


@pytest.mark.parametrize("bad_listing", [None, True, False, 123, ["a"]])
def test_g3_cycle_request_from_dict_rejects_non_string_listing_id(bad_listing):
    raw = _valid_request_dict()
    raw["listing_id"] = bad_listing
    with pytest.raises((ValueError, TypeError)):
        CycleRequest.from_dict(raw)


def test_g3_cycle_request_from_dict_rejects_booleans_and_bad_optional_strings():
    raw = _valid_request_dict()
    raw["budget_cap"] = True
    raw["auto_send_threshold"] = 0.0
    with pytest.raises((ValueError, TypeError)):
        CycleRequest.from_dict(raw)

    for bad_thresh in (False, True):
        raw = _valid_request_dict()
        raw["auto_send_threshold"] = bad_thresh
        with pytest.raises((ValueError, TypeError)):
            CycleRequest.from_dict(raw)

    for field in ("shop_id", "email_to", "created_at", "source"):
        for bad_val in (False, 123, ["x"]):
            raw = _valid_request_dict()
            raw[field] = bad_val
            with pytest.raises((ValueError, TypeError)):
                CycleRequest.from_dict(raw)


@pytest.mark.parametrize("bad_artifacts", ["manifest.json", "", 123, ["ok", 123], {"a": "b"}])
def test_g3_cycle_status_from_dict_rejects_invalid_artifacts(bad_artifacts):
    raw = {
        "state": "staged",
        "cycle_id": "2026-10-10",
        "shop_id": "richmond-general",
        "updated_at": "2026-10-10T00:00:00+00:00",
        "artifacts": bad_artifacts,
    }
    with pytest.raises((ValueError, TypeError)):
        CycleStatus.from_dict(raw)


@pytest.mark.parametrize("field", ["cycle_id", "shop_id", "updated_at"])
@pytest.mark.parametrize("bad_val", [None, 123, True, ""])
def test_g3_cycle_status_from_dict_rejects_invalid_required_strings(field, bad_val):
    raw = {
        "state": "staged",
        "cycle_id": "2026-10-10",
        "shop_id": "richmond-general",
        "updated_at": "2026-10-10T00:00:00+00:00",
    }
    raw[field] = bad_val
    with pytest.raises((ValueError, TypeError)):
        CycleStatus.from_dict(raw)


def test_g3_memory_records_from_dict_reject_coercion_bypasses():
    for bad_cap in (True, False, "25", None, [25]):
        with pytest.raises((ValueError, TypeError)):
            DeskStateRecord.from_dict({
                "shop_id": "richmond-general",
                "cycle_id": "2026-10-10",
                "human_caps": {"BT-001": bad_cap},
            })

    with pytest.raises((ValueError, TypeError)):
        DeskStateRecord.from_dict({
            "shop_id": "richmond-general",
            "cycle_id": "2026-10-10",
            "declined": "BT-001",
        })

    with pytest.raises((ValueError, TypeError)):
        StandingRuleRecord.from_dict({
            "shop_id": "richmond-general",
            "kind": "appetite",
            "category": "jewelry",
            "answer": "BUY",
            "learned_cycle": "2026-10-10",
            "revision": True,
        })

    with pytest.raises((ValueError, TypeError)):
        LotRulingRecord.from_dict({
            "shop_id": "richmond-general",
            "cycle_id": "2026-10-10",
            "kind": "scope",
            "lot_ids": "BT-001",
            "answer": "single tray",
        })


# ---------------------------------------------------------------------------
# G4: worker.run_cycle() releases LAUNCHED.json on corrupt status/status.json
# ---------------------------------------------------------------------------

def test_g4_worker_releases_launch_claim_on_corrupt_status_json(
    tmp_path, monkeypatch,
):
    from src.cycles import worker

    repo, req, objects = _stage_gallery(tmp_path, ready=True)
    assert repo.claim_launch(req) is True
    objects.put_bytes(
        repo.status_name(req), b"{corrupt", content_type="application/json",
    )
    monkeypatch.setenv("BTF_CYCLE_LOCAL_ROOT", str(objects.root))
    monkeypatch.setenv("BTF_CYCLE_ID", req.cycle_id)
    monkeypatch.setenv("BTF_SHOP_ID", req.shop_id)

    with pytest.raises(json.JSONDecodeError):
        worker.run_cycle()
    assert not objects.exists(repo.launch_name(req))


# ---------------------------------------------------------------------------
# G5: _load_published_cycle_bundle() & explicit None appraisal fields
# ---------------------------------------------------------------------------

def test_g5_active_json_non_string_cycle_id_is_rejected_consistently(
    isolated_server, tmp_path, monkeypatch,
):
    repo, req, objects = _stage_gallery(tmp_path, ready=True)
    # Write a valid artifact_manifest under numeric cycle path just in case,
    # and set ACTIVE.json cycle_id to int 123.
    manifest_obj = f"{req.prefix}/output/artifact_manifest.json"
    repo.put_json(manifest_obj, {"schema_version": 2, "artifacts": {}})
    repo.put_json(repo.active_name(req.shop_id), {
        "cycle_id": 123,
        "shop_id": req.shop_id,
        "artifact_manifest": manifest_obj,
        "artifact_manifest_sha256": "abc",
    })
    monkeypatch.setattr(isolated_server, "CYCLES", repo)
    isolated_server._PUBLISHED_CYCLE_CACHE.clear()
    client = TestClient(isolated_server.app)

    assert client.get("/api/cycles/current").status_code == 404
    lots = client.get("/api/lots").json()
    assert lots["total"] > 10  # Aug-22 fallback


def test_g5_malformed_published_appraisal_falls_back_cleanly_to_aug22(
    isolated_server, tmp_path, monkeypatch,
):
    repo, req, objects = _stage_gallery(tmp_path, ready=True)
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    repo.write_published_source_manifest(req, output_dir / "manifest.json")
    (output_dir / "triage_results.json").write_text("[]")
    (output_dir / "appraisal_results.json").write_text(json.dumps([{
        "lot_id": "BT-001",
        "identification": "Brass telescope",
        "fit_score": "not-a-float",
        "confidence": "high",
        "questions": [],
        "model_used": "gemini-test",
    }]))
    (output_dir / "grounded_prices.json").write_text("[]")
    (output_dir / "pipeline_state.json").write_text(json.dumps({
        "photos_count": 2,
        "budget_cap": 600.0,
        "summary": {"allocated": 0, "committed_max": 0, "committed_all_in": 0},
        "decisions": [],
        "queue": {"unresolved_lot_ids": []},
        "external_evidence": {"absorption": {"status": "unavailable"}},
    }))
    (output_dir / "bid_sheet.xlsx").write_bytes(b"xlsx")
    (output_dir / "absentee_bid_email.txt").write_text("email")
    artifact_manifest = repo.publish_outputs(req, output_dir)
    repo.activate(req, artifact_manifest)

    monkeypatch.setattr(isolated_server, "CYCLES", repo)
    isolated_server._PUBLISHED_CYCLE_CACHE.clear()
    client = TestClient(isolated_server.app)

    for path in ("/api/lots", "/api/questions", "/api/email", "/walk", "/"):
        resp = client.get(path)
        assert resp.status_code == 200, f"{path} returned {resp.status_code}"
    assert client.get("/api/lots").json()["total"] > 10
    assert isolated_server._PUBLISHED_CYCLE_CACHE == {}


def test_g5_explicit_none_appraisal_fields_are_handled_cleanly(
    isolated_server, tmp_path, monkeypatch,
):
    appraisal, questions = AppraisalEngine.parse_appraisal_to_domain({
        "lot_id": "BT-001",
        "category": None,
        "identification": None,
        "confidence": None,
        "condition_penalty": None,
        "value_magnitude_hint": None,
        "questions": [{
            "kind": None,
            "prompt": None,
            "confidence_gap": None,
            "wants_photo": None,
        }],
    })
    assert appraisal.lot_id == "BT-001"
    assert appraisal.confidence == AppConfidence.MEDIUM
    assert appraisal.est_value_hint == 0.0
    assert questions[0].kind == QuestionKind.MARK
    assert questions[0].confidence_gap == 0.5

    # Explicit 0.0 is preserved rather than overwritten by defaults
    _, q_zero = AppraisalEngine.parse_appraisal_to_domain({
        "lot_id": "BT-001",
        "questions": [{"kind": "mark", "prompt": "p", "confidence_gap": 0.0}],
    })
    assert q_zero[0].confidence_gap == 0.0

    assert operator_lot_inputs(
        "BT-999",
        {"fit_score": None, "condition_penalty": None},
        operator_approved={},
    ) == (0.5, 0.0)
    assert operator_lot_inputs(
        "BT-999",
        {"fit_score": 0.0, "condition_penalty": 0.0},
        operator_approved={},
    ) == (0.0, 0.0)
    assert operator_lot_inputs(
        "BT-016",
        {"fit_score": None, "condition_penalty": None},
    ) == (0.0, 0.0)

    # Published cycle with explicit None fields in appraisal_results.json renders cleanly
    repo, req, _ = _stage_gallery(
        tmp_path, captions=("Vintage brass telescope",), ready=True,
    )
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    repo.write_published_source_manifest(req, output_dir / "manifest.json")
    (output_dir / "triage_results.json").write_text("[]")
    (output_dir / "appraisal_results.json").write_text(json.dumps([{
        "lot_id": "BT-001",
        "identification": None,
        "category": None,
        "fit_score": None,
        "condition_penalty": None,
        "confidence": None,
        "value_magnitude_hint": None,
        "questions": None,
        "model_used": "gemini-test",
    }]))
    (output_dir / "grounded_prices.json").write_text("[]")
    (output_dir / "pipeline_state.json").write_text(json.dumps({
        "photos_count": 1,
        "budget_cap": 600.0,
        "summary": {"allocated": 0, "committed_max": 0, "committed_all_in": 0},
        "decisions": [],
        "queue": {"unresolved_lot_ids": []},
        "external_evidence": {"absorption": {"status": "unavailable"}},
    }))
    (output_dir / "bid_sheet.xlsx").write_bytes(b"xlsx")
    (output_dir / "absentee_bid_email.txt").write_text("email")
    artifact_manifest = repo.publish_outputs(req, output_dir)
    repo.activate(req, artifact_manifest)

    monkeypatch.setattr(isolated_server, "CYCLES", repo)
    isolated_server._PUBLISHED_CYCLE_CACHE.clear()
    client = TestClient(isolated_server.app)
    lots = client.get("/api/lots").json()
    assert lots["total"] == 1
    assert lots["lots"][0]["lot_id"] == "BT-001"


# ---------------------------------------------------------------------------
# G6: Walk edge float rejection & negative snap_to_increment
# ---------------------------------------------------------------------------

def test_g6_walk_edge_rejects_floats_and_snap_to_increment_rejects_negatives(
    isolated_server,
):
    client = TestClient(isolated_server.app)

    for bad_seq in (1.9, 1.0, True, "1.9", None):
        resp = client.post("/api/walk/edge", json={
            "seq_a": bad_seq,
            "seq_b": 2,
            "status": "approved",
        })
        assert resp.status_code == 400, f"accepted seq_a={bad_seq!r}: {resp.text}"

    # String integer (walkstrip.py data-seq attribute) remains valid
    ok = client.post("/api/walk/edge", json={
        "seq_a": "1",
        "seq_b": 2,
        "status": "approved",
    })
    assert ok.status_code == 200

    assert snap_to_increment(0.0) == 0.0
    for neg in (-5.0, -0.01):
        with pytest.raises(ValueError):
            snap_to_increment(neg)

    neg_price = client.post("/api/sheet/price", json={
        "lot_id": "BT-001",
        "max_bid": -5.0,
    })
    assert neg_price.status_code == 400
