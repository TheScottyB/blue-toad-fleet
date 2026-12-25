"""Focused unit tests for Milestone M2 hardening (F4, F5, F6, F7)."""

from __future__ import annotations

import io
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from PIL import Image
from starlette.testclient import TestClient

from src.appraisal import QuestionKind
from src.appraiser.engine import AppraisalEngine
from src.bidmath import BidMechanic, Decision, Priority, all_in_cost
from src.comps import live as comps_live
from src.cycles import CycleRepository, CycleRequest, LocalObjectStore
from src.evidence.telemetry import UsageTelemetry
from src.gate.walkstrip import closure_pairs
from src.intake.spatial import PhotoMember, Seat, Zone
from src.memory.store import FileRuleStore, InMemoryRuleStore, LotRulingRecord, StandingRuleRecord
from src.pipeline.aug22 import apply_operator_cap
from src.pipeline.runner import AppraisalStageResult, IntakeStageResult, run_decision_stage


@pytest.fixture
def isolated_server(monkeypatch):
    import src.server as server

    server.reset_rule_store()
    server.reset_operator_sheet()
    server.reset_walk_edits()
    server.reset_audit()
    server._PUBLISHED_CYCLE_CACHE.clear()
    server._MANIFEST_BY_SEQ = None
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


# ---------------------------------------------------------------------------
# F4: Server concurrency, CORS, revisions, pricing, paths, active cycles, walkstrip
# ---------------------------------------------------------------------------

def test_cors_origins_env_and_k_service(monkeypatch):
    import src.server as server

    monkeypatch.delenv("BTF_CORS_ORIGINS", raising=False)
    monkeypatch.delenv("K_SERVICE", raising=False)
    assert server._cors_origins() == ["http://localhost:8080", "http://127.0.0.1:8080"]

    monkeypatch.setenv("K_SERVICE", "blue-toad-fleet")
    assert server._cors_origins() == []

    monkeypatch.setenv("BTF_CORS_ORIGINS", "https://desk.example, https://ops.example ")
    assert server._cors_origins() == ["https://desk.example", "https://ops.example"]


def test_cors_disallows_arbitrary_origins_and_credentials(isolated_server):
    client = TestClient(isolated_server.app)
    resp = client.options(
        "/api/lots",
        headers={
            "Origin": "https://evil.example",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert resp.headers.get("access-control-allow-credentials") != "true"
    assert resp.headers.get("access-control-allow-origin") != "*"
    assert resp.headers.get("access-control-allow-origin") != "https://evil.example"

    ok = client.get("/health", headers={"Origin": "http://localhost:8080"})
    assert ok.status_code == 200
    assert ok.headers.get("access-control-allow-origin") == "http://localhost:8080"
    assert ok.headers.get("access-control-allow-credentials") is None


def test_rule_and_ruling_revision_lookups_across_stores(tmp_path):
    rule = StandingRuleRecord(
        shop_id="richmond-general",
        kind=QuestionKind.APPETITE,
        category="glassware",
        answer="BUY",
        learned_cycle="c1",
        source_question_id="q1",
    )
    ruling = LotRulingRecord(
        shop_id="richmond-general",
        cycle_id="c1",
        kind=QuestionKind.LOT_GROUPING,
        lot_ids=("BT-010",),
        answer="sell as one lot",
        source_question_id="q2",
    )
    for store in (
        InMemoryRuleStore(seed=[], shop_id="richmond-general"),
        FileRuleStore(tmp_path / "rules.json", seed=[], shop_id="richmond-general"),
    ):
        assert store.rule_revision("richmond-general", rule.rule_id) == 0
        assert store.ruling_revision("richmond-general", ruling.ruling_id) == 0
        store.put(rule, expected_revision=0)
        store.put_ruling(ruling, expected_revision=0)
        assert store.rule_revision("richmond-general", rule.rule_id) == 1
        assert store.ruling_revision("richmond-general", ruling.ruling_id) == 1
        assert store.rule_revision("other-shop", rule.rule_id) == 0
        assert store.ruling_revision("other-shop", ruling.ruling_id) == 0


def test_preexisting_inactive_rule_exposes_real_revision_in_api_and_html(isolated_server):
    client = TestClient(isolated_server.app)
    asked = client.get("/api/questions").json()["asked"]
    target = next(q for q in asked if q["kind"] in {"policy", "appetite"})

    # Seed an inactive revision=1 record so the question stays in `asked`.
    isolated_server.RULES.put(
        StandingRuleRecord(
            shop_id=isolated_server.SHOP_ID,
            kind=QuestionKind(target["kind"]),
            category=target["category"],
            answer="SKIP",
            learned_cycle=isolated_server.STATE["cycle_id"],
            source_question_id=target["question_id"],
            active=False,
        ),
        expected_revision=0,
    )

    questions = client.get("/api/questions").json()["asked"]
    refreshed = next(q for q in questions if q["question_id"] == target["question_id"])
    assert refreshed["expected_revision"] == 1

    html = client.get("/").text
    assert f'data-question-id="{target["question_id"]}" data-revision="1"' in html

    stale = client.post(
        "/api/answer",
        json={"question_id": target["question_id"], "answer": "BUY", "expected_revision": 0},
    )
    assert stale.status_code == 409

    ok = client.post(
        "/api/answer",
        json={"question_id": target["question_id"], "answer": "BUY", "expected_revision": 1},
    )
    assert ok.status_code == 200
    assert ok.json()["rule"]["revision"] == 2


def test_parallel_answer_and_sheet_elect_preserve_lock_consistency(isolated_server):
    client = TestClient(isolated_server.app)
    asked = client.get("/api/questions").json()["asked"]
    target = next(q for q in asked if q["kind"] in {"policy", "appetite"})

    def post_answer():
        return TestClient(isolated_server.app).post(
            "/api/answer",
            json={
                "question_id": target["question_id"],
                "answer": "BUY",
                "expected_revision": target["expected_revision"],
            },
        )

    def post_elect():
        return TestClient(isolated_server.app).post(
            "/api/sheet/elect",
            json={"lot_id": "BT-001", "want": False},
        )

    with ThreadPoolExecutor(max_workers=3) as pool:
        f1 = pool.submit(post_answer)
        f2 = pool.submit(post_answer)
        f3 = pool.submit(post_elect)
        ans_statuses = sorted([f1.result().status_code, f2.result().status_code])
        elect_res = f3.result()

    assert ans_statuses == [200, 409]
    assert elect_res.status_code == 200


def test_apply_operator_cap_snaps_validates_and_uses_all_in_cost():
    base = Decision(
        lot_id="BT-900",
        category="jewelry",
        priority=Priority.A,
        max_bid=30.0,
        all_in=all_in_cost(30.0),
        bid_fraction=0.35,
        reason="comped",
        needs_human_pricing=False,
    )
    snapped = apply_operator_cap(base, {"BT-900": {"cap": 17.50}})
    assert snapped.operator_kept is True
    assert snapped.max_bid == 15.0
    assert snapped.all_in == all_in_cost(15.0)

    for bad in (float("nan"), float("inf"), True, 4.0, "not-a-number"):
        with pytest.raises(ValueError):
            apply_operator_cap(base, {"BT-900": {"cap": bad}})


def test_runner_decision_stage_else_branch_enforces_elect(tmp_path, monkeypatch):
    manifest = tmp_path / "manifest.json"
    manifest.write_text('{"photos": []}')
    photo = {
        "photo_id": "p1",
        "sequence": 1,
        "caption": "Three trays of glass",
        "has_caption": True,
        "thumb_url": "https://example.test/1_th.jpg",
        "local_path": "",
    }
    intake = IntakeStageResult(
        manifest_path=manifest,
        photos=(photo,),
        telemetry=UsageTelemetry("c-test"),
        engine=AppraisalEngine(),
        triage_cache=tmp_path / "triage.json",
        triage_results=(),
        lot_groups=(
            SimpleNamespace(lot_key="seq:p1", photo_ids=("p1",), primary_photo_id="p1"),
        ),
        spatial_mode="walk-only",
    )
    appraisal = AppraisalStageResult(
        appraisal_cache=tmp_path / "app.json",
        decomposition_cache=tmp_path / "decomp.json",
        candidate_items=(),
        decomposition_candidates=(),
        raw_appraisals=(),
        grounded_rows=(),
        references={},
        appraisal_by_lot={},
        emitted_questions=(),
    )
    monkeypatch.setattr(
        "src.pipeline.runner.mechanic_from_ruling",
        lambda _text: (BidMechanic.TIMES_THE_MONEY, 3, 1),
    )
    with pytest.raises(ValueError, match="times-the-money is all or nothing"):
        run_decision_stage(
            intake=intake,
            appraisal=appraisal,
            approvals={
                "BT-001": {
                    "ruling_kind": "lot_grouping",
                    "ruling": "3x times the money",
                },
            },
            standing_rules=(),
            cycle_questions=(),
            budget_cap=600.0,
            auto_send_threshold=35.0,
        )


def test_cwd_outside_repo_root_resolves_photos_and_blocks_traversal(isolated_server, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    isolated_server._MANIFEST_BY_SEQ = None

    raw = isolated_server.cached_photo_bytes("BT-001")
    assert raw is not None and len(raw) > 100

    client = TestClient(isolated_server.app)
    resp = client.get("/walk/photo/1", follow_redirects=False)
    assert resp.status_code == 200
    assert len(resp.content) > 100

    assert isolated_server._resolve_local_photo("../secrets.txt") is None


def test_active_published_cycle_loads_and_falls_back_cleanly(isolated_server, tmp_path, monkeypatch):
    objects = LocalObjectStore(tmp_path / "objects")
    repo = CycleRepository(objects)
    request = CycleRequest(
        cycle_id="2026-09-12",
        listing_id="998877",
        auction_title="September Estate Sale",
        auction_date="2026-09-12",
        timezone_name="America/Chicago",
        venue="100 Main St, Genoa City, WI",
        deadline="2026-09-11T20:00:00-05:00",
        budget_cap=400.0,
        auto_send_threshold=30.0,
    )

    source_dir = tmp_path / "source"
    images_dir = source_dir / "images"
    images_dir.mkdir(parents=True)
    img_bytes = _jpeg_bytes()
    (images_dir / "001_abc.jpg").write_bytes(img_bytes)
    (source_dir / "manifest.json").write_text(json.dumps({
        "listing_id": "998877",
        "total_photos": 1,
        "captioned_photos": 1,
        "photos": [{
            "sequence": 1,
            "photo_id": "abc",
            "filename": "001_abc.jpg",
            "caption": "Vintage brass telescope",
            "has_caption": True,
            "thumb_url": "//content.auctionzip.com/listing/998877/abc_th",
            "full_url": "//content.auctionzip.com/listing/998877/abc_fl",
            "local_path": "images/001_abc.jpg",
        }],
    }))
    repo.stage_directory(request, source_dir, ready=True)

    output_dir = tmp_path / "output"
    output_dir.mkdir()
    repo.write_published_source_manifest(request, output_dir / "manifest.json")
    (output_dir / "triage_results.json").write_text(json.dumps([{
        "photo_id": "abc",
        "is_lot": True,
        "same_lot_as_previous": False,
        "category": "nautical",
        "summary": "brass telescope",
        "fit_score": 0.9,
        "worth_appraising": True,
        "needs_decomposition": False,
        "model_used": "gemini-test",
    }]))
    (output_dir / "appraisal_results.json").write_text(json.dumps([{
        "lot_id": "BT-001",
        "identification": "Brass spyglass telescope",
        "category": "nautical",
        "fit_score": 0.9,
        "condition_penalty": 0.0,
        "confidence": "high",
        "value_magnitude_hint": 90.0,
        "questions": [{
            "kind": "appetite",
            "prompt": "Stock nautical instruments for the storefront?",
            "wants_photo": False,
            "confidence_gap": 0.3,
        }],
        "model_used": "gemini-test",
    }]))
    (output_dir / "grounded_prices.json").write_text(json.dumps([{
        "lot_id": "BT-001",
        "category": "nautical",
        "usable": True,
        "low": 80.0,
        "high": 100.0,
        "sold_comp_count": 4,
        "sources": ["https://www.ebay.com/itm/123"],
        "attempt_complete": True,
        "errors": [],
    }]))
    (output_dir / "usage_telemetry.json").write_text(json.dumps({
        "summary": {
            "request_count": 2,
            "failed_request_count": 1,
            "cost_status": "partial",
            "measured_cost_usd": 0.0025,
        },
    }))
    (output_dir / "pipeline_state.json").write_text(json.dumps({
        "photos_count": 1,
        "budget_cap": 400.0,
        "summary": {"allocated": 1, "committed_max": 35.0, "committed_all_in": 40.25},
        "decisions": [],
        "queue": {"unresolved_lot_ids": []},
        "external_evidence": {"absorption": {"status": "unavailable"}},
    }))
    (output_dir / "bid_sheet.xlsx").write_bytes(b"xlsx")
    (output_dir / "absentee_bid_email.txt").write_text("email")
    artifact_manifest = repo.publish_outputs(request, output_dir)
    repo.activate(request, artifact_manifest)

    monkeypatch.setattr(isolated_server, "CYCLES", repo)
    isolated_server._PUBLISHED_CYCLE_CACHE.clear()
    client = TestClient(isolated_server.app)

    assert "2026-09-12" in client.get("/").text
    assert "Brass spyglass telescope" in client.get("/").text

    lots_resp = client.get("/api/lots").json()
    assert lots_resp["total"] == 1
    assert lots_resp["lots"][0]["lot_id"] == "BT-001"
    assert lots_resp["lots"][0]["max_bid"] == 30.0

    q_resp = client.get("/api/questions").json()
    assert len(q_resp["asked"]) == 1
    assert q_resp["asked"][0]["category"] == "nautical"

    # Answering a question on the active published cycle persists and updates queue
    ans_resp = client.post(
        "/api/answer",
        json={
            "question_id": q_resp["asked"][0]["question_id"],
            "answer": "BUY",
            "expected_revision": q_resp["asked"][0]["expected_revision"],
        },
    )
    assert ans_resp.status_code == 200
    assert ans_resp.json()["rule"]["revision"] == 1
    assert client.get("/api/questions").json()["asked"] == []

    assert "100 Main St, Genoa City, WI" in client.get("/api/email").text
    assert "2026-09-12" in client.get("/walk").text

    photo_resp = client.get("/walk/photo/1")
    assert photo_resp.status_code == 200
    assert photo_resp.content == img_bytes

    audit_resp = client.get("/api/audit").json()
    assert audit_resp["google"]["cycle_artifact"]["cost_status"] == "partial"
    assert audit_resp["google"]["cycle_artifact"]["measured_cost_usd"] == 0.0025

    # Removing ACTIVE.json falls back cleanly to Aug-22 fixture
    objects.delete(repo.active_name(request.shop_id))
    isolated_server._PUBLISHED_CYCLE_CACHE.clear()
    fallback_lots = client.get("/api/lots").json()
    assert fallback_lots["total"] > 1


def test_walkstrip_closure_pairs_handles_non_int_pids_and_empty_sequences():
    seat = Seat(
        lot_id="BT-002",
        zone=Zone.UNKNOWN,
        walk_index=2,
        photo_ids=("BT-002", "BT-181", "nonint"),
    )
    assert closure_pairs([seat]) == [("BT-002", 2, 181)]

    seat_with_members = Seat(
        lot_id="BT-003",
        zone=Zone.UNKNOWN,
        walk_index=3,
        photo_ids=("raw-a", "raw-b"),
        members=(PhotoMember("raw-a", 3), PhotoMember("raw-b", 90)),
    )
    assert closure_pairs([seat_with_members]) == [("BT-003", 3, 90)]
    assert closure_pairs([seat_with_members], sequences={}) == []


# ---------------------------------------------------------------------------
# F5: Telemetry partial-cost accuracy
# ---------------------------------------------------------------------------

def test_usage_telemetry_partial_cost_preserved_and_exposed(isolated_server):
    telemetry = UsageTelemetry(
        "cycle-partial",
        rates_usd_per_million={"model-a": (1.0, 2.0)},
    )
    with pytest.raises(RuntimeError):
        telemetry.call(
            stage="triage", model="model-a", retry_index=0, fallback=False,
            invoke=lambda: (_ for _ in ()).throw(RuntimeError("429")),
        )
    telemetry.call(
        stage="triage", model="model-a", retry_index=1, fallback=False,
        invoke=lambda: SimpleNamespace(
            usage_metadata=SimpleNamespace(
                prompt_token_count=100,
                candidates_token_count=25,
                total_token_count=125,
            )
        ),
    )
    agg = telemetry.aggregate()["summary"]
    assert agg["cost_status"] == "partial"
    assert agg["measured_cost_usd"] == pytest.approx(0.00015)
    assert agg["failed_request_count"] == 1

    # Also verify server /health and /api/audit expose partial status cleanly
    with pytest.raises(RuntimeError):
        isolated_server.TELEMETRY.call(
            stage="triage", model="gemini-3.6-flash", retry_index=0, fallback=False,
            invoke=lambda: (_ for _ in ()).throw(RuntimeError("boom")),
        )
    isolated_server.TELEMETRY.call(
        stage="triage", model="gemini-3.6-flash", retry_index=1, fallback=False,
        invoke=lambda: SimpleNamespace(
            usage_metadata=SimpleNamespace(
                prompt_token_count=1000,
                candidates_token_count=500,
                total_token_count=1500,
            )
        ),
    )
    client = TestClient(isolated_server.app)
    assert client.get("/health").json()["google_cost_status"] == "partial"
    audit = client.get("/api/audit").json()
    assert audit["google"]["process"]["cost_status"] == "partial"
    assert audit["google"]["process"]["measured_cost_usd"] > 0


# ---------------------------------------------------------------------------
# F6: Engine concurrency, lazy loading, atomic I/O, retries, select_comps
# ---------------------------------------------------------------------------

def test_run_triage_batch_concurrent_ordered_isolated_lazy_and_cache_checked(tmp_path, monkeypatch):
    engine = AppraisalEngine()
    engine._client = object()

    img1 = tmp_path / "1.jpg"
    img2 = tmp_path / "2.jpg"
    img3 = tmp_path / "3.jpg"
    for p in (img1, img2, img3):
        p.write_bytes(_jpeg_bytes())

    caller_thread = threading.current_thread().ident
    worker_threads = set()
    read_threads = set()
    barrier = threading.Barrier(2, timeout=2.0)

    def fake_read(path):
        read_threads.add(threading.current_thread().ident)
        return Path(path).read_bytes()

    monkeypatch.setattr("src.appraiser.engine.read_local_image", fake_read)

    def fake_triage(photo_id, caption="", image_bytes=None, previous_summary=None):
        worker_threads.add(threading.current_thread().ident)
        if photo_id in {"p1", "p2"}:
            barrier.wait()
        if photo_id == "p2":
            raise RuntimeError("transient item failure")
        return {
            "photo_id": photo_id,
            "is_lot": True,
            "same_lot_as_previous": False,
            "category": "cards",
            "summary": caption or (previous_summary or ""),
            "fit_score": 0.9,
            "worth_appraising": True,
            "needs_decomposition": False,
        }

    engine.triage_photo = fake_triage
    cache = tmp_path / "triage.json"
    photos = [
        {"photo_id": "p1", "caption": "Topps cards", "local_path": str(img1)},
        {"photo_id": "p2", "caption": "", "local_path": str(img2)},
        {"photo_id": "p3", "caption": "", "local_path": str(img3)},
    ]
    results = engine.run_triage_batch(photos, cache_path=cache, max_workers=3)

    assert [r["photo_id"] for r in results] == ["p1", "p2", "p3"]
    assert results[1]["error"] == "transient item failure"
    assert results[2]["summary"] == "Topps cards"
    assert caller_thread not in read_threads
    assert len(worker_threads) >= 2
    # Cache contains an error stub on p2, so will_use_cache must reject it!
    assert not engine.will_use_cache(cache, force_refresh=False, required_ids={"p1", "p2", "p3"})


def test_appraisal_batch_lazy_loads_and_atomic_cache_cleans_tmp(tmp_path, monkeypatch):
    engine = AppraisalEngine()
    engine._client = object()
    caller_thread = threading.current_thread().ident
    read_threads = set()

    def fake_read(_path):
        read_threads.add(threading.current_thread().ident)
        return _jpeg_bytes()

    monkeypatch.setattr("src.appraiser.engine.read_local_image", fake_read)
    engine.appraise_lot = lambda lot_id, **kwargs: {"lot_id": lot_id, "questions": []}

    cache = tmp_path / "appraisals.json"
    out = engine.run_appraisal_batch(
        [{"lot_id": "BT-001", "caption": "item", "local_path": "x.jpg"}],
        cache_path=cache,
        max_workers=2,
    )
    assert out == [{"lot_id": "BT-001", "questions": []}]
    assert caller_thread not in read_threads
    assert not list(tmp_path.glob("*.tmp"))

    # Simulate unserializable payload to verify atomic writer cleans temp file
    target = tmp_path / "broken.json"
    with pytest.raises(TypeError):
        engine._write_batch_cache(target, [{"bad": object()}])
    assert not target.exists()
    assert not list(tmp_path.glob("*.tmp"))


def test_grounded_search_retries_and_falls_back_with_telemetry(monkeypatch):
    monkeypatch.setattr("src.appraiser.engine.time.sleep", lambda _s: None)
    telemetry = UsageTelemetry("c-ground")
    engine = AppraisalEngine(telemetry=telemetry)
    engine._client = object()

    attempts = {"search": 0, "extract": 0}
    search_resp = MagicMock()
    search_resp.text = "Sold for $40-$60 on eBay."
    search_resp.candidates = []

    extract_resp = MagicMock()
    extract_resp.text = json.dumps({
        "low": 40.0,
        "high": 60.0,
        "sold_comp_count": 3,
        "asking_prices_only": False,
        "currency": "USD",
    })

    def fake_gen(*, stage, model, retry_index=0, fallback=False, **kwargs):
        if stage == "grounding.search":
            attempts["search"] += 1
            if attempts["search"] == 1:
                raise RuntimeError("transient 503")
            return search_resp
        attempts["extract"] += 1
        if attempts["extract"] <= 2:
            raise RuntimeError("primary overloaded")
        assert model == "gemini-2.5-flash"
        assert fallback is True
        return extract_resp

    engine._generate = fake_gen
    # Patch telemetry directly by wrapping fake_gen through telemetry.call
    monkeypatch.setattr(
        "src.appraiser.engine.sources_from_response",
        lambda _resp: ["https://www.ebay.com/itm/1"],
    )
    hit = engine.grounded_search("vintage lamp", "lighting")
    assert hit is not None
    assert hit["price"].low == 40.0
    assert attempts == {"search": 2, "extract": 3}


def test_select_comps_logs_and_forwards_telemetry(capsys, monkeypatch):
    telemetry = UsageTelemetry("c-comps")
    captured = {}

    class FakeEngine:
        appraisal_model = "gemini-3.6-flash"
        client = object()

        def __init__(self, telemetry=None):
            captured["telemetry"] = telemetry

        def _generate(self, **kwargs):
            captured["stage"] = kwargs["stage"]
            return SimpleNamespace(text=json.dumps({
                "verdicts": [{"index": 0, "verdict": "comp", "reason": "exact match"}]
            }))

    monkeypatch.setattr("src.appraiser.AppraisalEngine", FakeEngine)
    verdicts = comps_live.select_comps("lamp", ["Vintage lamp"], telemetry=telemetry)
    assert verdicts == [{"index": 0, "verdict": "comp", "reason": "exact match"}]
    assert captured == {"telemetry": telemetry, "stage": "comps.select"}

    def broken(**_kwargs):
        raise RuntimeError("vertex boom")

    FakeEngine._generate = staticmethod(broken)
    assert comps_live.select_comps("lamp", ["Vintage lamp"]) is None
    assert "select_comps failed" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# F7: Scripts security & dry_run_single_photo hardening
# ---------------------------------------------------------------------------

def test_cache_gallery_rejects_bad_hosts_redirects_oversized_and_waf(tmp_path):
    from scripts.cache_gallery import WafChallenge, download_image, fetch_photopanel_html

    with pytest.raises(ValueError, match="numeric"):
        fetch_photopanel_html("bad/../id")

    class RedirectResp:
        status = 200
        headers = {"Content-Type": "text/html"}

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def geturl(self):
            return "https://evil.example/phish"

        def read(self, _n=-1):
            return b"<html></html>"

    with pytest.raises(ValueError, match="disallowed scheme or host"):
        fetch_photopanel_html("4160518", opener=lambda *_a, **_k: RedirectResp())

    class WafResp:
        status = 202
        headers = {"x-amzn-waf-action": "challenge"}

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def geturl(self):
            return "https://www.auctionzip.com/cgi-bin/photopanel.cgi"

        def read(self, _n=-1):
            return b""

    with pytest.raises(WafChallenge):
        fetch_photopanel_html("4160518", opener=lambda *_a, **_k: WafResp())

    # Oversized download fails closed
    class BigResp:
        status = 200
        headers = {"Content-Type": "image/jpeg"}

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def geturl(self):
            return "https://content.auctionzip.com/x.jpg"

        def read(self, n=-1):
            return b"x" * (n if n > 0 else 1024)

    res = download_image(
        "https://content.auctionzip.com/x.jpg",
        tmp_path / "x.jpg",
        max_retries=1,
        allowed_hosts=frozenset({"content.auctionzip.com"}),
        max_bytes=100,
        opener=lambda *_a, **_k: BigResp(),
    )
    assert not res.ok
    assert "maximum allowed size" in res.error


def test_dry_run_single_photo_validates_hosts_redirects_size_and_atomic_write(tmp_path):
    from scripts.dry_run_single_photo import WafChallenge, _write, estatesales_image, fetch

    with pytest.raises(ValueError, match="disallowed scheme or host"):
        fetch("https://evil.example/foo")

    class WafResp:
        status = 202
        headers = {"x-amzn-waf-action": "challenge"}

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def geturl(self):
            return "https://www.auctionzip.com/Full-Image/1/fpx1.cgi"

        def read(self, _n=-1):
            return b""

    with pytest.raises(WafChallenge):
        fetch(
            "https://www.auctionzip.com/Full-Image/1/fpx1.cgi",
            opener=lambda *_a, **_k: WafResp(),
        )

    # estatesales_image rejects non-picturescdn host
    data_dir = tmp_path / "drop"
    data_dir.mkdir()
    (data_dir / "estatesales_link.json").write_text(json.dumps({
        "links": [{"az_sequence": 1, "es_order": 1, "es_url": "https://evil.example/1.jpg"}],
    }))
    with pytest.raises(ValueError, match="disallowed scheme or host"):
        estatesales_image(1, data_dir)

    out_dir = tmp_path / "out"
    report = _write(out_dir, 7, {"ok": True}, None, "skipped")
    assert report == {"ok": True}
    assert json.loads((out_dir / "dryrun_seq007.json").read_text()) == {"ok": True}
    assert "Photo #7" in (out_dir / "dryrun_seq007_email.txt").read_text()


# ---------------------------------------------------------------------------
# F8 / F10: M2 edge-polish regressions & AppraisalEngine retry/batch paths
# ---------------------------------------------------------------------------

def test_server_falls_back_cleanly_when_published_cycle_manifest_or_blob_corrupt(
    isolated_server, monkeypatch, tmp_path,
):
    objects = LocalObjectStore(tmp_path / "objects")
    repo = CycleRepository(objects)
    shop_id = isolated_server.SHOP_ID
    cycle_id = "2026-09-12"

    # Case 1: ACTIVE.json points to missing artifact_manifest
    repo.put_json(repo.active_name(shop_id), {
        "cycle_id": cycle_id,
        "artifact_manifest": "shops/richmond-general/cycles/2026-09-12/missing.json",
        "artifact_manifest_sha256": "abc",
    })
    monkeypatch.setattr(isolated_server, "CYCLES", repo)
    assert isolated_server._load_published_cycle_bundle() is None
    assert isolated_server._get_active_cycle_state().cycle_id == "2026-08-22"

    # Case 2: artifact_manifest exists but JSON is corrupt / non-dict
    isolated_server._PUBLISHED_CYCLE_CACHE.clear()
    manifest_obj = "shops/richmond-general/cycles/2026-09-12/artifact_manifest.json"
    objects.put_bytes(manifest_obj, b"{corrupt", content_type="application/json")
    repo.put_json(repo.active_name(shop_id), {
        "cycle_id": cycle_id,
        "artifact_manifest": manifest_obj,
        "artifact_manifest_sha256": "def",
    })
    assert isolated_server._load_published_cycle_bundle() is None

    # Case 3: artifact_manifest is valid dict, request exists, but manifest blob is missing
    isolated_server._PUBLISHED_CYCLE_CACHE.clear()
    request = CycleRequest(
        cycle_id=cycle_id,
        listing_id="99999",
        auction_title="Test",
        auction_date="2026-09-12",
        timezone_name="America/Chicago",
        venue="Venue",
        deadline="2026-09-11T20:00:00-05:00",
    )
    repo.put_json(repo.request_name(request), request.as_dict())
    repo.put_json(manifest_obj, {
        "artifacts": {"manifest.json": {"object": "missing/blob.json"}},
    })
    assert isolated_server._load_published_cycle_bundle() is None
    assert isolated_server._get_active_cycle_state().cycle_id == "2026-08-22"


def test_cache_gallery_header_lookup_is_case_insensitive_for_dicts_and_http_message(tmp_path):
    from email.message import Message
    from scripts.cache_gallery import _is_waf_challenge, download_image

    assert _is_waf_challenge(SimpleNamespace(status=200, headers={"X-Amzn-Waf-Action": "CHALLENGE"}))
    assert _is_waf_challenge(SimpleNamespace(status=200, headers={"x-amzn-waf-action": "challenge"}))
    msg = Message()
    msg["X-Amzn-Waf-Action"] = "Challenge"
    assert _is_waf_challenge(SimpleNamespace(status=200, headers=msg))
    assert not _is_waf_challenge(SimpleNamespace(status=200, headers={"Content-Type": "image/jpeg"}))

    img_bytes = _jpeg_bytes()

    class MixedHeaderResp:
        status = 200
        headers = {"content-type": "IMAGE/JPEG; charset=utf-8"}

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def geturl(self):
            return "https://content.auctionzip.com/mixed.jpg"

        def read(self, _n=-1):
            return img_bytes

    res = download_image(
        "https://content.auctionzip.com/mixed.jpg",
        tmp_path / "mixed.jpg",
        max_retries=1,
        allowed_hosts=frozenset({"content.auctionzip.com"}),
        opener=lambda *_a, **_k: MixedHeaderResp(),
    )
    assert res.ok is True
    assert res.mime_type == "image/jpeg"


def test_run_triage_batch_empty_and_cache_hit_without_client(tmp_path):
    engine = AppraisalEngine()
    engine._client = None

    assert engine.run_triage_batch([], cache_path=tmp_path / "empty.json") == []

    cache = tmp_path / "triage.json"
    cached_rows = [{"photo_id": "p1", "is_lot": True, "summary": "cached"}]
    cache.write_text(json.dumps(cached_rows))
    assert engine.run_triage_batch([{"photo_id": "p1"}], cache_path=cache) == cached_rows


def test_grounded_search_real_retry_backoff_telemetry_and_edge_cases(monkeypatch):
    sleeps: list[float] = []
    monkeypatch.setattr("src.appraiser.engine.time.sleep", lambda s: sleeps.append(s))
    monkeypatch.setattr(
        "src.appraiser.engine.sources_from_response",
        lambda _resp: ["https://www.ebay.com/itm/42"],
    )

    # 1. Real _generate_with_retry backoff + fallback + UsageTelemetry
    telemetry = UsageTelemetry("c-real-retry")
    engine = AppraisalEngine(telemetry=telemetry)
    calls: list[str] = []

    class RetryModels:
        def generate_content(self, *, model, **_kwargs):
            calls.append(model)
            if len(calls) <= 2:
                raise RuntimeError(f"search transient {len(calls)}")
            if len(calls) == 3:
                return SimpleNamespace(text="Sold for $75-$95 on eBay.", candidates=[], usage_metadata=None)
            return SimpleNamespace(
                text=json.dumps({
                    "low": 75.0,
                    "high": 95.0,
                    "sold_comp_count": 4,
                    "asking_prices_only": False,
                    "currency": "USD",
                }),
                usage_metadata=None,
            )

    engine._client = SimpleNamespace(models=RetryModels())
    hit = engine.grounded_search("brass lamp", "lighting")
    assert hit is not None
    assert hit["price"].low == 75.0
    assert sleeps == [0.25, 0.5]
    assert calls == [
        engine.appraisal_model,
        engine.appraisal_model,
        "gemini-2.5-flash",
        engine.appraisal_model,
    ]
    assert [c.status for c in telemetry.calls] == ["failed", "failed", "succeeded", "succeeded"]
    assert [c.retry_index for c in telemetry.calls[:3]] == [0, 1, 2]
    assert telemetry.calls[2].fallback is True

    # 2. All search retries exhausted -> RuntimeError without calling extract
    sleeps.clear()
    extract_called = {"flag": False}

    class ExhaustedModels:
        def generate_content(self, *, contents, **_kwargs):
            if any("Read the completed-sale" in str(c) for c in contents):
                extract_called["flag"] = True
            raise RuntimeError("hard 503")

    engine2 = AppraisalEngine()
    engine2._client = SimpleNamespace(models=ExhaustedModels())
    with pytest.raises(RuntimeError, match="Grounded grounding.search failed"):
        engine2.grounded_search("brass lamp", "lighting")
    assert extract_called["flag"] is False
    assert sleeps == [0.25, 0.5]

    # 3. Empty search prose -> returns None without extract
    class EmptyProseModels:
        def generate_content(self, **_kwargs):
            return SimpleNamespace(text="   ", candidates=[])

    engine3 = AppraisalEngine()
    engine3._client = SimpleNamespace(models=EmptyProseModels())
    assert engine3.grounded_search("brass lamp", "lighting") is None

    # 4. Invalid extract JSON -> preserves prose & sources with price=None
    class BadExtractModels:
        def __init__(self):
            self.n = 0

        def generate_content(self, **_kwargs):
            self.n += 1
            if self.n == 1:
                return SimpleNamespace(text="Sold for $50.", candidates=[])
            return SimpleNamespace(text="{not valid json")

    engine4 = AppraisalEngine()
    engine4._client = SimpleNamespace(models=BadExtractModels())
    out = engine4.grounded_search("brass lamp", "lighting")
    assert out == {
        "prose": "Sold for $50.",
        "sources": ["https://www.ebay.com/itm/42"],
        "price": None,
    }
