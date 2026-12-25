"""Opaque-box, requirement-driven 4-tier E2E test suite for blue-toad-fleet (F11)."""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import pytest
from PIL import Image
from starlette.testclient import TestClient

from src.appraiser.engine import AppraisalEngine
from src.appraiser.pricing import GroundedPrice
from src.cycles import CycleConflict, CycleRepository, CycleRequest, CycleStatus, LocalObjectStore
from src.memory.store import FileRuleStore, seed_rules


REPO_ROOT = Path(__file__).resolve().parent.parent

ARGPARSE_SCRIPT_MODULES = (
    "scripts.cache_estatesales",
    "scripts.cache_gallery",
    "scripts.cdp_capture",
    "scripts.comps_cli",
    "scripts.dry_run_single_photo",
    "scripts.embed_gallery",
    "scripts.import_ebay_absorption",
    "scripts.recache_full_size",
    "scripts.run_grounded_pricing",
    "scripts.run_grounded_search_remaining",
    "scripts.run_vertex_pipeline",
    "scripts.seal_aug22_artifacts",
    "scripts.stage_cycle",
    "scripts.test_vertex_live",
)

EXPECTED_HEALTH_KEYS = {
    "status",
    "service",
    "project",
    "version",
    "git_commit",
    "vertex_client",
    "gemma_model",
    "gemma_ok",
    "memory_backend",
    "memory_durable",
    "answer_auth",
    "python",
    "cycle_storage",
    "cycle_job_configured",
    "google_cost_status",
}


def _strip_ansi(text: str) -> str:
    return re.sub(r"\x1b\[[0-9;]*m", "", text)


def _jpeg_bytes(color: tuple[int, int, int] = (40, 80, 120)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (560, 420), color).save(buf, format="JPEG")
    return buf.getvalue()


def _make_gallery(
    root: Path,
    *,
    listing_id: str = "55001",
    photos_spec: list[dict] | None = None,
    include_auction_meta: bool = False,
) -> Path:
    source = root / "gallery"
    images = source / "images"
    images.mkdir(parents=True, exist_ok=True)
    specs = photos_spec or [
        {"sequence": 1, "photo_id": "p101", "caption": "Vintage brass telescope"},
        {"sequence": 2, "photo_id": "p102", "caption": "Box of assorted estate hardware"},
    ]
    photos = []
    for idx, spec in enumerate(specs, start=1):
        seq = int(spec["sequence"])
        pid = str(spec["photo_id"])
        filename = f"{seq:03d}_{pid}.jpg"
        (images / filename).write_bytes(_jpeg_bytes((30 + idx * 10, 70, 110)))
        photos.append({
            "sequence": seq,
            "photo_id": pid,
            "filename": filename,
            "caption": spec["caption"],
            "has_caption": bool(spec["caption"]),
            "thumb_url": f"//content.auctionzip.com/listing/{listing_id}/{pid}_th",
            "full_url": f"//content.auctionzip.com/listing/{listing_id}/{pid}_fl",
            "local_path": f"images/{filename}",
        })
    manifest: dict = {
        "listing_id": listing_id,
        "total_photos": len(photos),
        "captioned_photos": sum(1 for p in photos if p["has_caption"]),
        "photos": photos,
    }
    if include_auction_meta:
        manifest["auction"] = {
            "title": "October Estate Sale",
            "date": "2026-10-10",
            "timezone": "America/Chicago",
            "venue": "300 Oak St, Genoa City, WI",
            "deadline": "2026-10-09T20:00:00-05:00",
        }
    (source / "manifest.json").write_text(json.dumps(manifest))
    return source


def _make_request(**overrides) -> CycleRequest:
    values = {
        "cycle_id": "2026-09-19",
        "listing_id": "55001",
        "auction_title": "September Estate Sale",
        "auction_date": "2026-09-19",
        "timezone_name": "America/Chicago",
        "venue": "100 Main St, Genoa City, WI",
        "deadline": "2026-09-18T20:00:00-05:00",
        "budget_cap": 600.0,
        "auto_send_threshold": 35.0,
    }
    values.update(overrides)
    return CycleRequest(**values)


def _stub_worker_appraisals(
    monkeypatch,
    *,
    category: str = "nautical",
    identification: str = "Vintage brass spyglass telescope",
    question_on_seq2: dict | None = None,
    question_on_seq1: dict | None = None,
    seq1_fit: float = 0.90,
    seq2_fit: float = 0.45,
) -> None:
    """Stub only AppraisalEngine network RPCs so execute_pipeline runs end-to-end."""
    monkeypatch.setattr(AppraisalEngine, "client", property(lambda _self: object()))

    def fake_triage(self, photo_id, caption, image_bytes=None, previous_summary=None):
        is_first = photo_id.endswith("1") or photo_id == "p101"
        return {
            "photo_id": photo_id,
            "is_lot": True,
            "same_lot_as_previous": False,
            "category": category if is_first else "hardware",
            "summary": caption or "Estate item",
            "fit_score": seq1_fit if is_first else seq2_fit,
            "worth_appraising": bool(is_first),
            "needs_decomposition": False,
            "model_used": "gemini-test-triage",
        }

    def fake_appraise(
        self,
        lot_id,
        caption,
        image_bytes=None,
        category_hint=None,
        standing_rules=None,
        container_decomposition=None,
    ):
        is_first = lot_id == "BT-001"
        questions = []
        if is_first and question_on_seq1 is not None:
            questions.append(question_on_seq1)
        if not is_first and question_on_seq2 is not None:
            questions.append(question_on_seq2)
        return {
            "lot_id": lot_id,
            "identification": identification if is_first else f"Assorted lot ({caption})",
            "maker": "Unknown",
            "period": "Vintage",
            "marks_observed": [],
            "category": category,
            "condition_notes": ["Clean"],
            "condition_penalty": 0.0,
            "fit_score": seq1_fit if is_first else seq2_fit,
            "confidence": "high" if is_first else "low",
            "value_magnitude_hint": 95.0 if is_first else 18.0,
            "questions": questions,
            "is_container": False,
            "contents": [],
            "model_used": "gemini-test-appraisal",
        }

    def fake_grounded_search(self, ident, cat=""):
        return {
            "prose": f"Completed eBay sales for {ident} range $80-$110.",
            "sources": ["https://www.ebay.com/itm/999001"],
            "price": GroundedPrice(
                low=80.0,
                high=110.0,
                sold_comp_count=4,
                sources=["https://www.ebay.com/itm/999001"],
            ),
        }

    monkeypatch.setattr(AppraisalEngine, "triage_photo", fake_triage)
    monkeypatch.setattr(AppraisalEngine, "appraise_lot", fake_appraise)
    monkeypatch.setattr(AppraisalEngine, "grounded_search", fake_grounded_search)


def _free_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _subprocess_server_env(tmp_path: Path, **overrides: str | None) -> dict[str, str]:
    env = os.environ.copy()
    for key in (
        "K_SERVICE",
        "OPERATOR_TOKEN",
        "BTF_CORS_ORIGINS",
        "BTF_CYCLE_BUCKET",
        "BTF_CYCLE_LOCAL_ROOT",
        "BTF_EVENTARC_INVOKER_EMAIL",
        "BTF_MEMORY_PATH",
    ):
        env.pop(key, None)
    env["BTF_MEMORY_BACKEND"] = "memory"
    env["BTF_VOICE_CACHE"] = str(tmp_path / "voice_cache.json")
    env["PYTEST_CURRENT_TEST"] = "1"
    env["GOOGLE_APPLICATION_CREDENTIALS"] = str(tmp_path / "missing_adc.json")
    for k, v in overrides.items():
        if v is None:
            env.pop(k, None)
        else:
            env[k] = v
    return env


def _start_uvicorn(tmp_path: Path, **env_overrides: str | None):
    port = _free_tcp_port()
    base_url = f"http://127.0.0.1:{port}"
    env = _subprocess_server_env(tmp_path, **env_overrides)
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "src.server:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--log-level",
            "warning",
        ],
        cwd=REPO_ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    deadline = time.monotonic() + 10.0
    last_err = None
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            out, err = proc.communicate(timeout=2)
            raise RuntimeError(f"uvicorn exited early ({proc.returncode}): {err or out}")
        try:
            with urllib.request.urlopen(f"{base_url}/health", timeout=0.5) as resp:
                if resp.status == 200:
                    return proc, base_url
        except (OSError, urllib.error.URLError) as exc:
            last_err = exc
            time.sleep(0.1)
    proc.terminate()
    proc.wait(timeout=5)
    raise RuntimeError(f"uvicorn failed to become healthy: {last_err}")


def _stop_uvicorn(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
    if proc.stdout:
        proc.stdout.close()
    if proc.stderr:
        proc.stderr.close()


@pytest.fixture
def isolated_server(monkeypatch):
    import src.server as server

    orig_cycles = server.CYCLES
    orig_jobs = server.CYCLE_JOBS
    server.reset_rule_store()
    server.reset_operator_sheet()
    server.reset_walk_edits()
    server.reset_audit()
    server._FALLBACK_DESKS.clear()
    server._PUBLISHED_CYCLE_CACHE.clear()
    server._MANIFEST_BY_SEQ = None
    monkeypatch.delenv("OPERATOR_TOKEN", raising=False)
    monkeypatch.delenv("K_SERVICE", raising=False)
    monkeypatch.delenv("BTF_EVENTARC_INVOKER_EMAIL", raising=False)
    monkeypatch.delenv("BTF_CYCLE_BUCKET", raising=False)
    monkeypatch.delenv("BTF_CYCLE_LOCAL_ROOT", raising=False)
    yield server
    server.CYCLES = orig_cycles
    server.CYCLE_JOBS = orig_jobs
    server.reset_rule_store()
    server.reset_operator_sheet()
    server.reset_walk_edits()
    server.reset_audit()
    server._FALLBACK_DESKS.clear()
    server._PUBLISHED_CYCLE_CACHE.clear()
    server._MANIFEST_BY_SEQ = None


# ---------------------------------------------------------------------------
# Tier 1 — Feature Coverage (E1–E5, >= 5 cases per feature)
# ---------------------------------------------------------------------------


class TestTier1FeatureCoverage:
    # --- E1: Offline Demos & Build Console ---

    def test_e1_make_demo_subprocess_succeeds_with_expected_totals(self):
        proc = subprocess.run(
            ["make", "demo"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, proc.stderr
        assert "lots appraised        12" in proc.stdout
        assert "bids allocated        9" in proc.stdout
        assert "$400.00" in proc.stdout
        assert "$460.00" in proc.stdout

    def test_e1_make_cycles_subprocess_succeeds_with_memory_reduction(self):
        proc = subprocess.run(
            ["make", "cycles"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, proc.stderr
        clean = _strip_ansi(proc.stdout)
        assert "cycle 1 asked   7" in clean
        assert "cycle 2 asked   5" in clean

    def test_e1_python_module_run_demo_executes_cleanly(self):
        proc = subprocess.run(
            [sys.executable, "-m", "demo.run_demo"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, proc.stderr
        assert "BLUE TOAD FLEET" in proc.stdout
        assert "SHEET" in proc.stdout
        assert "$460.00" in proc.stdout

    def test_e1_python_module_run_cycles_executes_cleanly(self):
        proc = subprocess.run(
            [sys.executable, "-m", "demo.run_cycles"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, proc.stderr
        assert "CYCLE 1" in proc.stdout
        assert "CYCLE 2" in proc.stdout
        assert "RESULT" in proc.stdout

    def test_e1_build_console_isolated_writes_valid_html(self, monkeypatch, tmp_path):
        from demo import build_console

        monkeypatch.setattr(build_console, "OUT", tmp_path)
        assert build_console.main() == 0
        out_file = tmp_path / "console.html"
        assert out_file.is_file()
        html = out_file.read_text(encoding="utf-8")
        assert "Blue Toad" in html
        assert "428" in html
        assert "2026-08-22" in html

    # --- E2: FastAPI UI & Read API Endpoints ---

    def test_e2_health_endpoints_return_complete_contract(self, isolated_server):
        client = TestClient(isolated_server.app)
        for path in ("/health", "/healthz", "/healthz/"):
            resp = client.get(path)
            assert resp.status_code == 200
            data = resp.json()
            assert EXPECTED_HEALTH_KEYS <= set(data.keys())
            assert data["status"] == "healthy"
            assert data["service"] == "blue-toad-fleet"
            assert data["version"] == "2.0.0"

    def test_e2_root_console_renders_four_friday_desk_stages(self, isolated_server):
        client = TestClient(isolated_server.app)
        resp = client.get("/")
        assert resp.status_code == 200
        assert "text/html" in resp.headers["content-type"]
        html = resp.text
        pos_walk = html.find('id="stage-walk"')
        pos_q = html.find('id="stage-questions"')
        pos_env = html.find('id="stage-envelope"')
        pos_clerk = html.find('id="stage-clerk"')
        assert 0 < pos_walk < pos_q < pos_env < pos_clerk
        assert "Curator&rsquo;s read" in html
        assert "template fallback" in html

    def test_e2_walk_strip_renders_serpentine_tiles_and_controls(self, isolated_server):
        client = TestClient(isolated_server.app)
        resp = client.get("/walk")
        assert resp.status_code == 200
        html = resp.text
        assert "The Walk" in html
        assert '<figure class="tile' in html
        assert 'src="/walk/photo/' in html
        assert 'data-act="same"' in html
        assert 'data-act="not-same"' in html

    def test_e2_walk_photo_serves_cached_bytes_and_cdn_redirect(
        self, isolated_server, monkeypatch,
    ):
        client = TestClient(isolated_server.app)
        cached = client.get("/walk/photo/1", follow_redirects=False)
        assert cached.status_code == 200
        assert cached.headers["content-type"].startswith("image/")
        assert len(cached.content) > 100

        monkeypatch.setattr(isolated_server, "_resolve_local_photo", lambda *_a, **_k: None)
        redirect = client.get("/walk/photo/1", follow_redirects=False)
        assert redirect.status_code == 302
        assert redirect.headers["location"].startswith("https://")

    def test_e2_api_lots_and_email_contracts(self, isolated_server):
        client = TestClient(isolated_server.app)
        lots_resp = client.get("/api/lots")
        assert lots_resp.status_code == 200
        payload = lots_resp.json()
        assert payload["total"] == len(payload["lots"]) > 0
        assert payload["summary"]["committed_all_in"] <= 600.0
        assert "contingent_remainder_opportunities" in payload

        email_resp = client.get("/api/email")
        assert email_resp.status_code == 200
        assert email_resp.headers["content-type"].startswith("text/plain")
        assert "TO:" in email_resp.text
        assert "SUBJECT:" in email_resp.text
        assert "TOTAL COMMITTED PROXY BIDS:" in email_resp.text

    def test_e2_api_questions_memory_and_audit_contracts(self, isolated_server):
        client = TestClient(isolated_server.app)
        q_data = client.get("/api/questions").json()
        assert {"accounting", "asked", "auto_answered_from_memory", "deferred", "dropped"} <= set(
            q_data.keys()
        )
        assert len(q_data["asked"]) > 0

        mem_data = client.get("/api/memory").json()
        assert {"backend", "durable", "shop_id", "rules", "lot_rulings"} <= set(mem_data.keys())
        assert mem_data["backend"] == "memory"

        audit_data = client.get("/api/audit").json()
        assert {"google", "events"} <= set(audit_data.keys())
        assert {"process", "cycle_artifact"} <= set(audit_data["google"].keys())

    # --- E3: Authenticated Operator Mutation APIs ---

    def test_e3_authenticated_post_answer_promotes_rule(self, isolated_server, monkeypatch):
        monkeypatch.setenv("OPERATOR_TOKEN", "op-secret-1")
        client = TestClient(isolated_server.app)
        target = next(
            q for q in client.get("/api/questions").json()["asked"]
            if q["kind"] in {"policy", "appetite"}
        )
        resp = client.post(
            "/api/answer",
            headers={"X-Operator-Token": "op-secret-1"},
            json={
                "question_id": target["question_id"],
                "answer": "BUY — steady storefront turnover",
                "expected_revision": target["expected_revision"],
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "applied"
        assert body["promoted"] is True
        assert body["rule"]["revision"] == target["expected_revision"] + 1

    def test_e3_authenticated_sheet_elect_decline_and_re_elect(
        self, isolated_server, monkeypatch,
    ):
        monkeypatch.setenv("OPERATOR_TOKEN", "op-secret-2")
        client = TestClient(isolated_server.app)
        target = next(lot for lot in client.get("/api/lots").json()["lots"] if lot["allocated"])
        headers = {"X-Operator-Token": "op-secret-2"}

        decline = client.post(
            "/api/sheet/elect",
            headers=headers,
            json={"lot_id": target["lot_id"], "want": False},
        )
        assert decline.status_code == 200
        assert decline.json()["after"]["decisions"][target["lot_id"]]["allocated"] is False

        re_elect = client.post(
            "/api/sheet/elect",
            headers=headers,
            json={"lot_id": target["lot_id"], "want": True},
        )
        assert re_elect.status_code == 200
        assert re_elect.json()["after"]["decisions"][target["lot_id"]]["allocated"] is True

    def test_e3_authenticated_sheet_price_snaps_to_five_dollar_grid(
        self, isolated_server, monkeypatch,
    ):
        monkeypatch.setenv("OPERATOR_TOKEN", "op-secret-3")
        client = TestClient(isolated_server.app)
        headers = {"X-Operator-Token": "op-secret-3"}
        lots = client.get("/api/lots").json()["lots"]
        expensive = max(
            (lot for lot in lots if lot["allocated"]),
            key=lambda lot: lot["all_in"] or 0.0,
        )
        assert client.post(
            "/api/sheet/elect",
            headers=headers,
            json={"lot_id": expensive["lot_id"], "want": False},
        ).status_code == 200

        pending = next(
            lot for lot in lots if lot["decision"] == "PENDING DEEP COMPS"
        )
        resp = client.post(
            "/api/sheet/price",
            headers=headers,
            json={"lot_id": pending["lot_id"], "max_bid": 17.5},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["max_bid"] == 15.0
        assert body["after"]["decisions"][pending["lot_id"]]["allocated"] is True

    def test_e3_authenticated_walk_edge_reject_and_approve(self, isolated_server, monkeypatch):
        monkeypatch.setenv("OPERATOR_TOKEN", "op-secret-4")
        client = TestClient(isolated_server.app)
        headers = {"X-Operator-Token": "op-secret-4"}

        rejected = client.post(
            "/api/walk/edge",
            headers=headers,
            json={"seq_a": 2, "seq_b": 181, "status": "rejected"},
        )
        assert rejected.status_code == 200
        assert rejected.json()["after"]["same_lot"] is False

        approved = client.post(
            "/api/walk/edge",
            headers=headers,
            json={"seq_a": 2, "seq_b": 181, "status": "approved"},
        )
        assert approved.status_code == 200
        assert approved.json()["after"]["same_lot"] is True

    def test_e3_cycles_current_and_by_id_against_local_repo(
        self, isolated_server, monkeypatch, tmp_path,
    ):
        from src.cycles import worker

        objects = LocalObjectStore(tmp_path / "objects")
        repo = CycleRepository(objects)
        req = _make_request(cycle_id="2026-09-19", listing_id="55001")
        repo.stage_directory(req, _make_gallery(tmp_path, listing_id="55001"), ready=True)
        _stub_worker_appraisals(monkeypatch)
        monkeypatch.setenv("BTF_CYCLE_LOCAL_ROOT", str(objects.root))
        monkeypatch.setenv("BTF_CYCLE_ID", req.cycle_id)
        monkeypatch.setenv("BTF_SHOP_ID", req.shop_id)
        monkeypatch.setenv("BTF_MEMORY_BACKEND", "memory")
        assert worker.run_cycle() == 0

        monkeypatch.setattr(isolated_server, "CYCLES", repo)
        client = TestClient(isolated_server.app)

        cur = client.get("/api/cycles/current")
        assert cur.status_code == 200
        assert cur.json()["active"]["cycle_id"] == "2026-09-19"
        assert cur.json()["status"]["state"] == "published"

        by_id = client.get("/api/cycles/2026-09-19")
        assert by_id.status_code == 200
        assert by_id.json()["request"]["listing_id"] == "55001"
        assert by_id.json()["ready"] is True

    # --- E4: Local Cycle Store, Worker & ACTIVE.json Serving ---

    def test_e4_worker_full_offline_pipeline_publishes_and_activates(self, monkeypatch, tmp_path):
        from src.cycles import worker

        objects = LocalObjectStore(tmp_path / "objects")
        repo = CycleRepository(objects)
        req = _make_request(cycle_id="2026-09-20", listing_id="55002")
        repo.stage_directory(req, _make_gallery(tmp_path, listing_id="55002"), ready=True)

        _stub_worker_appraisals(monkeypatch)
        monkeypatch.setenv("BTF_CYCLE_LOCAL_ROOT", str(objects.root))
        monkeypatch.setenv("BTF_CYCLE_ID", req.cycle_id)
        monkeypatch.setenv("BTF_SHOP_ID", req.shop_id)
        monkeypatch.setenv("BTF_MEMORY_BACKEND", "memory")

        assert worker.run_cycle() == 0
        status = repo.read_status(req)
        assert status.state == "published"
        assert {
            "absentee_bid_email.txt",
            "appraisal_results.json",
            "bid_sheet.xlsx",
            "grounded_prices.json",
            "manifest.json",
            "pipeline_state.json",
            "triage_results.json",
            "usage_telemetry.json",
        } <= set(status.artifacts)

        active = repo.get_json(repo.active_name(req.shop_id))
        assert active["cycle_id"] == "2026-09-20"
        artifact_manifest = repo.get_json(active["artifact_manifest"])
        assert artifact_manifest["schema_version"] == 2
        for meta in artifact_manifest["artifacts"].values():
            assert objects.exists(meta["object"])

    def test_e4_stage_cycle_cli_subprocess_stages_into_local_root(self, tmp_path):
        source = _make_gallery(tmp_path, listing_id="55003", include_auction_meta=True)
        local_root = tmp_path / "cycles_root"
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "scripts.stage_cycle",
                "--source-dir",
                str(source),
                "--cycle-id",
                "2026-10-10",
                "--local-root",
                str(local_root),
                "--start",
            ],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, proc.stderr
        out = json.loads(proc.stdout)
        assert out["state"] == "ready"
        assert out["storage_backend"] == "local"
        assert out["photo_count"] == 2

        repo = CycleRepository(LocalObjectStore(local_root))
        req = repo.read_request("richmond-general", "2026-10-10")
        assert repo.is_ready(req) is True
        assert repo.read_status(req).state == "staged"

    def test_e4_cycle_status_lifecycle_transitions_and_guards(self, tmp_path):
        repo = CycleRepository(LocalObjectStore(tmp_path / "objects"))
        req = _make_request(cycle_id="2026-09-21", listing_id="55004")
        repo.stage_directory(req, _make_gallery(tmp_path, listing_id="55004"), ready=True)
        assert repo.read_status(req).state == "staged"

        repo.write_status(CycleStatus.make(req, "running", "Started"))
        assert repo.read_status(req).state == "running"
        repo.write_status(CycleStatus.make(req, "validated", "Validated"))
        assert repo.read_status(req).state == "validated"
        repo.write_status(CycleStatus.make(req, "published", "Published", artifacts=["m.json"]))
        assert repo.read_status(req).state == "published"

        with pytest.raises(CycleConflict, match="illegal cycle transition"):
            repo.write_status(CycleStatus.make(req, "running", "Cannot regress"))

    def test_e4_worker_published_cycle_retry_is_idempotent_noop(self, monkeypatch, tmp_path):
        from src.cycles import worker
        from src.pipeline import runner as pipeline_runner

        objects = LocalObjectStore(tmp_path / "objects")
        repo = CycleRepository(objects)
        req = _make_request(cycle_id="2026-09-22", listing_id="55005")
        repo.stage_directory(req, _make_gallery(tmp_path, listing_id="55005"), ready=True)
        _stub_worker_appraisals(monkeypatch)
        monkeypatch.setenv("BTF_CYCLE_LOCAL_ROOT", str(objects.root))
        monkeypatch.setenv("BTF_CYCLE_ID", req.cycle_id)
        monkeypatch.setenv("BTF_SHOP_ID", req.shop_id)
        monkeypatch.setenv("BTF_MEMORY_BACKEND", "memory")
        assert worker.run_cycle() == 0

        def fail_if_called(*_a, **_k):
            raise AssertionError("execute_pipeline must not re-run on published cycle")

        monkeypatch.setattr(pipeline_runner, "run_pipeline", fail_if_called)
        assert worker.run_cycle() == 0
        assert repo.read_status(req).state == "published"

    def test_e4_active_json_resolution_switches_server_view(
        self, isolated_server, monkeypatch, tmp_path,
    ):
        from src.cycles import worker

        objects = LocalObjectStore(tmp_path / "objects")
        repo = CycleRepository(objects)
        req1 = _make_request(
            cycle_id="2026-09-23", listing_id="55006", auction_title="First Sale",
        )
        repo.stage_directory(req1, _make_gallery(tmp_path / "g1", listing_id="55006"), ready=True)
        _stub_worker_appraisals(monkeypatch, identification="First Sale Brass Compass")
        monkeypatch.setenv("BTF_CYCLE_LOCAL_ROOT", str(objects.root))
        monkeypatch.setenv("BTF_CYCLE_ID", req1.cycle_id)
        monkeypatch.setenv("BTF_SHOP_ID", req1.shop_id)
        monkeypatch.setenv("BTF_MEMORY_BACKEND", "memory")
        assert worker.run_cycle() == 0

        monkeypatch.setattr(isolated_server, "CYCLES", repo)
        client = TestClient(isolated_server.app)
        assert "First Sale Brass Compass" in client.get("/").text
        assert client.get("/api/cycles/current").json()["active"]["cycle_id"] == "2026-09-23"

    # --- E5: CLI --help, Refusal Stubs & Node Syntax Verification ---

    @pytest.mark.parametrize("module_name", ARGPARSE_SCRIPT_MODULES)
    def test_e5_argparse_script_help_exits_zero(self, module_name):
        proc = subprocess.run(
            [sys.executable, "-m", module_name, "--help"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, f"{module_name} --help failed: {proc.stderr}"
        assert "usage:" in proc.stdout.lower()

    def test_e5_refusal_stub_run_aug22_cycle_exits_two(self):
        proc = subprocess.run(
            [sys.executable, "-m", "scripts.run_aug22_cycle"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 2
        assert "[REFUSED]" in proc.stderr

    def test_e5_refusal_stub_run_july11_benchmark_exits_two(self):
        proc = subprocess.run(
            [sys.executable, "-m", "scripts.run_july11_benchmark"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 2
        assert "[REFUSED]" in proc.stderr

    def test_e5_capture_screenshots_mjs_passes_node_syntax_check(self):
        node = shutil.which("node")
        assert node is not None, "node executable is required for syntax check"
        target = REPO_ROOT / "scripts" / "capture_screenshots.mjs"
        proc = subprocess.run([node, "--check", str(target)], capture_output=True, text=True)
        assert proc.returncode == 0, proc.stderr or proc.stdout


# ---------------------------------------------------------------------------
# Tier 2 — Boundary & Corner Cases (E1–E5, >= 5 cases per feature)
# ---------------------------------------------------------------------------


class TestTier2BoundaryAndCornerCases:
    # --- E1 Boundaries ---

    def test_t2_e1_build_console_prior_rules_delta(self, monkeypatch, tmp_path, capsys):
        from demo import build_console

        no_prior_dir = tmp_path / "no_prior"
        with_prior_dir = tmp_path / "with_prior"

        monkeypatch.setattr(build_console, "OUT", no_prior_dir)
        assert build_console.main(prior_rules=False) == 0
        out_no_prior = capsys.readouterr().out

        monkeypatch.setattr(build_console, "OUT", with_prior_dir)
        assert build_console.main(prior_rules=True) == 0
        out_with_prior = capsys.readouterr().out

        assert "0 answered from memory" in out_no_prior
        assert "0 answered from memory" not in out_with_prior
        assert "answered from memory" in out_with_prior

    def test_t2_e1_demo_out_console_html_remains_untouched(self, monkeypatch, tmp_path):
        from demo import build_console

        target = REPO_ROOT / "demo" / "out" / "console.html"
        existed = target.exists()
        before_stat = target.stat().st_mtime_ns if existed else None
        before_sha = hashlib.sha256(target.read_bytes()).hexdigest() if existed else None

        monkeypatch.setattr(build_console, "OUT", tmp_path)
        assert build_console.main(prior_rules=True) == 0
        assert (tmp_path / "console.html").is_file()

        assert target.exists() == existed
        if existed:
            assert target.stat().st_mtime_ns == before_stat
            assert hashlib.sha256(target.read_bytes()).hexdigest() == before_sha

    def test_t2_e1_make_demo_and_cycles_produce_empty_stderr(self):
        for target in ("demo", "cycles"):
            proc = subprocess.run(
                ["make", target],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
            )
            assert proc.returncode == 0
            assert proc.stderr == ""

    def test_t2_e1_build_console_custom_cycle_id_appears_in_html(self, monkeypatch, tmp_path):
        from demo import build_console

        monkeypatch.setattr(build_console, "OUT", tmp_path)
        assert build_console.main(cycle="2026-10-31", prior_rules=True) == 0
        html = (tmp_path / "console.html").read_text(encoding="utf-8")
        assert "2026-10-31" in html

    def test_t2_e1_demo_runners_do_not_create_files_in_demo_out(self):
        out_dir = REPO_ROOT / "demo" / "out"
        before = sorted(p.name for p in out_dir.iterdir()) if out_dir.exists() else []
        for module in ("demo.run_demo", "demo.run_cycles"):
            proc = subprocess.run(
                [sys.executable, "-m", module],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
            )
            assert proc.returncode == 0
        after = sorted(p.name for p in out_dir.iterdir()) if out_dir.exists() else []
        assert after == before

    # --- E2 Boundaries ---

    def test_t2_e2_walk_photo_non_int_seq_returns_422(self, isolated_server):
        resp = TestClient(isolated_server.app).get("/walk/photo/abc")
        assert resp.status_code == 422

    def test_t2_e2_walk_photo_unknown_seq_returns_404(self, isolated_server):
        resp = TestClient(isolated_server.app).get("/walk/photo/99999")
        assert resp.status_code == 404
        assert "no such photo" in resp.json()["detail"].lower()

    def test_t2_e2_walk_photo_thumb_url_scheme_boundaries(self, isolated_server, monkeypatch):
        monkeypatch.setattr(isolated_server, "_resolve_local_photo", lambda *_a, **_k: None)
        fake_manifest = {
            1: {"sequence": 1, "thumb_url": "//cdn.example/1_th.jpg"},
            2: {"sequence": 2, "thumb_url": "http://insecure.example/2_th.jpg"},
            3: {"sequence": 3, "thumb_url": ""},
        }
        monkeypatch.setattr(isolated_server, "_manifest_by_sequence", lambda: fake_manifest)
        client = TestClient(isolated_server.app)

        ok = client.get("/walk/photo/1", follow_redirects=False)
        assert ok.status_code == 302
        assert ok.headers["location"] == "https://cdn.example/1_th.jpg"

        insecure = client.get("/walk/photo/2", follow_redirects=False)
        assert insecure.status_code == 404

        empty = client.get("/walk/photo/3", follow_redirects=False)
        assert empty.status_code == 404

    def test_t2_e2_walk_photo_rejects_relative_path_traversal(
        self, isolated_server, monkeypatch, tmp_path,
    ):
        secret = tmp_path / "secret.txt"
        secret.write_text("sensitive")
        manifest_dir = tmp_path / "gallery"
        manifest_dir.mkdir()
        assert isolated_server._resolve_local_photo(
            "../secret.txt", manifest_dir=manifest_dir,
        ) is None

        fake_manifest = {
            1: {"sequence": 1, "local_path": "../secret.txt", "thumb_url": ""},
        }
        monkeypatch.setattr(isolated_server, "_manifest_by_sequence", lambda: fake_manifest)
        resp = TestClient(isolated_server.app).get("/walk/photo/1", follow_redirects=False)
        assert resp.status_code == 404

    def test_t2_e2_audit_reports_unavailable_for_corrupt_cycle_telemetry(
        self, isolated_server, monkeypatch, tmp_path,
    ):
        objects = LocalObjectStore(tmp_path / "objects")
        repo = CycleRepository(objects)
        req = _make_request(cycle_id="2026-09-24", listing_id="55007")
        repo.stage_directory(req, _make_gallery(tmp_path, listing_id="55007"), ready=True)

        out_dir = tmp_path / "output"
        out_dir.mkdir()
        repo.write_published_source_manifest(req, out_dir / "manifest.json")
        (out_dir / "triage_results.json").write_text("[]")
        (out_dir / "appraisal_results.json").write_text("[]")
        (out_dir / "grounded_prices.json").write_text("[]")
        (out_dir / "pipeline_state.json").write_text(json.dumps({
            "photos_count": 2,
            "budget_cap": 600.0,
            "summary": {"allocated": 0, "committed_max": 0, "committed_all_in": 0},
            "decisions": [],
            "queue": {"unresolved_lot_ids": []},
            "external_evidence": {"absorption": {"status": "unavailable"}},
        }))
        (out_dir / "usage_telemetry.json").write_text(json.dumps({
            "summary": {"request_count": 2, "cost_status": "unavailable"},
        }))
        (out_dir / "bid_sheet.xlsx").write_bytes(b"xlsx")
        (out_dir / "absentee_bid_email.txt").write_text("draft")
        artifact_manifest = repo.publish_outputs(req, out_dir)
        repo.activate(req, artifact_manifest)

        monkeypatch.setattr(isolated_server, "CYCLES", repo)
        audit = TestClient(isolated_server.app).get("/api/audit").json()
        assert audit["google"]["cycle_artifact"]["cost_status"] == "unavailable"

    # --- E3 Boundaries ---

    def test_t2_e3_operator_auth_401_on_missing_or_wrong_token(
        self, isolated_server, monkeypatch,
    ):
        monkeypatch.setenv("OPERATOR_TOKEN", "expected-secret")
        client = TestClient(isolated_server.app)
        endpoints = [
            ("/api/answer", {"question_id": "x", "answer": "BUY"}),
            ("/api/sheet/elect", {"lot_id": "BT-001", "want": False}),
            ("/api/sheet/price", {"lot_id": "BT-001", "max_bid": 15}),
            ("/api/walk/edge", {"seq_a": 2, "seq_b": 181, "status": "approved"}),
        ]
        for path, body in endpoints:
            assert client.post(path, json=body).status_code == 401
            assert client.post(
                path, json=body, headers={"X-Operator-Token": "wrong-secret"},
            ).status_code == 401
            assert client.post(
                path, json=body, headers={"Authorization": "Bearer expected-secret"},
            ).status_code == 401

    def test_t2_e3_operator_auth_503_when_k_service_set_without_token(
        self, isolated_server, monkeypatch,
    ):
        monkeypatch.setenv("K_SERVICE", "blue-toad-fleet")
        monkeypatch.delenv("OPERATOR_TOKEN", raising=False)
        client = TestClient(isolated_server.app)
        for path, body in (
            ("/api/answer", {"question_id": "x", "answer": "BUY"}),
            ("/api/sheet/elect", {"lot_id": "BT-001", "want": False}),
            ("/api/sheet/price", {"lot_id": "BT-001", "max_bid": 15}),
            ("/api/walk/edge", {"seq_a": 2, "seq_b": 181, "status": "approved"}),
        ):
            assert client.post(path, json=body).status_code == 503

    def test_t2_e3_eventarc_storage_401_and_403_boundaries(
        self, isolated_server, monkeypatch,
    ):
        monkeypatch.setenv(
            "BTF_EVENTARC_INVOKER_EMAIL", "invoker@example.iam.gserviceaccount.com",
        )
        client = TestClient(isolated_server.app)
        event = {"data": {"bucket": "b", "name": "n"}}

        assert client.post("/api/events/storage", json=event).status_code == 401
        assert client.post(
            "/api/events/storage",
            headers={"Authorization": "Basic abc"},
            json=event,
        ).status_code == 401

        monkeypatch.setattr(
            isolated_server,
            "_verify_oidc_token",
            lambda _tok, _aud: {"email": "attacker@example.com", "email_verified": True},
        )
        forbidden = client.post(
            "/api/events/storage",
            headers={"Authorization": "Bearer fake-oidc-jwt"},
            json=event,
        )
        assert forbidden.status_code == 403
        assert "unauthorized" in forbidden.json()["detail"].lower()

    def test_t2_e3_answer_stale_revision_and_reanswered_409_vs_404(self, isolated_server):
        client = TestClient(isolated_server.app)
        target = next(
            q for q in client.get("/api/questions").json()["asked"]
            if q["kind"] in {"policy", "appetite"}
        )
        stale = client.post(
            "/api/answer",
            json={
                "question_id": target["question_id"],
                "answer": "BUY",
                "expected_revision": target["expected_revision"] + 5,
            },
        )
        assert stale.status_code == 409

        ok = client.post(
            "/api/answer",
            json={
                "question_id": target["question_id"],
                "answer": "BUY",
                "expected_revision": target["expected_revision"],
            },
        )
        assert ok.status_code == 200

        with_rev = client.post(
            "/api/answer",
            json={
                "question_id": target["question_id"],
                "answer": "SKIP",
                "expected_revision": target["expected_revision"],
            },
        )
        assert with_rev.status_code == 409

        without_rev = client.post(
            "/api/answer",
            json={"question_id": target["question_id"], "answer": "SKIP"},
        )
        assert without_rev.status_code == 404

    def test_t2_e3_sheet_price_invalid_inputs_and_types(self, isolated_server):
        client = TestClient(isolated_server.app)
        for bad_bid in (4.99, True, 1e7, "abc"):
            resp = client.post(
                "/api/sheet/price",
                json={"lot_id": "BT-001", "max_bid": bad_bid},
            )
            assert resp.status_code == 400

        nan_resp = client.post(
            "/api/sheet/price",
            content='{"lot_id": "BT-001", "max_bid": NaN}',
            headers={"Content-Type": "application/json"},
        )
        assert nan_resp.status_code == 400

        unknown = client.post(
            "/api/sheet/price",
            json={"lot_id": "BT-99999", "max_bid": 25},
        )
        assert unknown.status_code == 404

        non_dict = client.post("/api/sheet/price", json=["bad"])
        assert non_dict.status_code == 422

    def test_t2_e3_sheet_price_over_cap_409_rolls_back_cleanly(self, isolated_server):
        client = TestClient(isolated_server.app)
        before_lots = client.get("/api/lots").json()
        before_email = client.get("/api/email").text
        target = next(
            lot for lot in before_lots["lots"] if lot["decision"] == "PENDING DEEP COMPS"
        )
        resp = client.post(
            "/api/sheet/price",
            json={"lot_id": target["lot_id"], "max_bid": 5000},
        )
        assert resp.status_code == 409
        assert "cap" in resp.json()["detail"].lower()
        assert client.get("/api/lots").json() == before_lots
        assert client.get("/api/email").text == before_email

    def test_t2_e3_sheet_elect_invalid_types_unknown_and_unpriced(self, isolated_server):
        client = TestClient(isolated_server.app)
        assert client.post(
            "/api/sheet/elect", json={"lot_id": "BT-001", "want": "yes"},
        ).status_code == 400
        assert client.post(
            "/api/sheet/elect", json={"lot_id": "BT-99999", "want": False},
        ).status_code == 404

        pending = next(
            lot for lot in client.get("/api/lots").json()["lots"]
            if lot["decision"] == "PENDING DEEP COMPS"
        )
        refused = client.post(
            "/api/sheet/elect", json={"lot_id": pending["lot_id"], "want": True},
        )
        assert refused.status_code == 409
        assert "number" in refused.json()["detail"].lower()

    def test_t2_e3_walk_edge_invalid_inputs_400_404_422(self, isolated_server):
        client = TestClient(isolated_server.app)
        assert client.post(
            "/api/walk/edge", json={"seq_a": True, "seq_b": 2, "status": "approved"},
        ).status_code == 400
        assert client.post(
            "/api/walk/edge", json={"seq_a": "x", "seq_b": 2, "status": "approved"},
        ).status_code == 400
        assert client.post(
            "/api/walk/edge", json={"seq_a": 2, "seq_b": 2, "status": "approved"},
        ).status_code == 400
        assert client.post(
            "/api/walk/edge", json={"seq_a": 2, "seq_b": 181, "status": "maybe"},
        ).status_code == 400
        assert client.post(
            "/api/walk/edge", json={"seq_a": 2, "seq_b": 99999, "status": "approved"},
        ).status_code == 404
        assert client.post("/api/walk/edge", json=["bad"]).status_code == 422

    def test_t2_e3_cors_enforced_in_isolated_uvicorn_subprocess(self, tmp_path):
        proc, base_url = _start_uvicorn(tmp_path, BTF_CORS_ORIGINS="https://desk.example")
        try:
            with httpx.Client(base_url=base_url, timeout=5.0) as http:
                allowed = http.options(
                    "/api/lots",
                    headers={
                        "Origin": "https://desk.example",
                        "Access-Control-Request-Method": "GET",
                    },
                )
                assert allowed.status_code == 200
                assert allowed.headers.get("access-control-allow-origin") == "https://desk.example"
                assert allowed.headers.get("access-control-allow-credentials") != "true"

                disallowed = http.options(
                    "/api/lots",
                    headers={
                        "Origin": "https://evil.example",
                        "Access-Control-Request-Method": "GET",
                    },
                )
                assert disallowed.headers.get("access-control-allow-origin") not in {
                    "*",
                    "https://evil.example",
                }
                assert disallowed.headers.get("access-control-allow-credentials") != "true"
        finally:
            _stop_uvicorn(proc)

    def test_t2_e3_mark_question_defers_and_answer_returns_404(
        self, isolated_server, monkeypatch, tmp_path,
    ):
        from src.cycles import worker

        objects = LocalObjectStore(tmp_path / "objects")
        repo = CycleRepository(objects)
        req = _make_request(cycle_id="2026-09-25", listing_id="55008")
        repo.stage_directory(req, _make_gallery(tmp_path, listing_id="55008"), ready=True)
        _stub_worker_appraisals(
            monkeypatch,
            question_on_seq2={
                "kind": "mark",
                "prompt": "Is there an impressed maker mark on the base?",
                "wants_photo": False,
                "confidence_gap": 0.4,
            },
        )
        monkeypatch.setenv("BTF_CYCLE_LOCAL_ROOT", str(objects.root))
        monkeypatch.setenv("BTF_CYCLE_ID", req.cycle_id)
        monkeypatch.setenv("BTF_SHOP_ID", req.shop_id)
        monkeypatch.setenv("BTF_MEMORY_BACKEND", "memory")
        assert worker.run_cycle() == 0

        monkeypatch.setattr(isolated_server, "CYCLES", repo)
        client = TestClient(isolated_server.app)
        before_rules = len(client.get("/api/memory").json()["rules"])
        q_payload = client.get("/api/questions").json()
        assert q_payload["asked"] == []
        assert any(q["kind"] == "mark" for q in q_payload["deferred"])

        resp = client.post(
            "/api/answer",
            json={"question_id": "deferred-mark-question", "answer": "Impressed stamp visible"},
        )
        assert resp.status_code == 404
        assert len(client.get("/api/memory").json()["rules"]) == before_rules

    # --- E4 Boundaries ---

    def test_t2_e4_missing_or_corrupt_active_json_falls_back_to_aug22(
        self, isolated_server, monkeypatch, tmp_path,
    ):
        objects = LocalObjectStore(tmp_path / "objects")
        repo = CycleRepository(objects)
        monkeypatch.setattr(isolated_server, "CYCLES", repo)
        client = TestClient(isolated_server.app)

        # Missing ACTIVE.json
        assert client.get("/api/cycles/current").status_code == 404
        assert "2026-08-22" in client.get("/").text
        assert "2026-08-22" in client.get("/walk").text
        assert client.get("/api/lots").json()["total"] > 10
        assert client.get("/api/audit").status_code == 200

        # Corrupt ACTIVE.json
        objects.put_bytes(
            repo.active_name(isolated_server.SHOP_ID),
            b"{not-valid-json",
            content_type="application/json",
        )
        assert client.get("/api/cycles/current").status_code == 404
        assert "2026-08-22" in client.get("/").text
        assert client.get("/api/lots").json()["total"] > 10

    def test_t2_e4_corrupt_artifact_manifest_or_missing_blob_falls_back(
        self, isolated_server, monkeypatch, tmp_path,
    ):
        objects = LocalObjectStore(tmp_path / "objects")
        repo = CycleRepository(objects)
        req = _make_request(cycle_id="2026-09-26", listing_id="55009")
        repo.put_json(repo.request_name(req), req.as_dict())
        manifest_obj = f"{req.prefix}/output/artifact_manifest.json"
        objects.put_bytes(manifest_obj, b"{bad-json", content_type="application/json")
        repo.put_json(repo.active_name(req.shop_id), {
            "cycle_id": req.cycle_id,
            "artifact_manifest": manifest_obj,
            "artifact_manifest_sha256": "deadbeef",
        })

        monkeypatch.setattr(isolated_server, "CYCLES", repo)
        client = TestClient(isolated_server.app)
        assert "2026-08-22" in client.get("/").text
        assert client.get("/api/lots").json()["total"] > 10
        assert "August 22" in client.get("/api/email").text

    def test_t2_e4_duplicate_stage_directory_raises_cycle_conflict(self, tmp_path):
        repo = CycleRepository(LocalObjectStore(tmp_path / "objects"))
        req = _make_request(cycle_id="2026-09-27", listing_id="55010")
        repo.stage_directory(req, _make_gallery(tmp_path / "g1", listing_id="55010"), ready=True)
        with pytest.raises(CycleConflict):
            repo.stage_directory(
                req, _make_gallery(tmp_path / "g2", listing_id="55010"), ready=True,
            )

    def test_t2_e4_worker_fails_without_ready_marker_and_never_writes_active(
        self, monkeypatch, tmp_path,
    ):
        from src.cycles import worker

        objects = LocalObjectStore(tmp_path / "objects")
        repo = CycleRepository(objects)
        req = _make_request(cycle_id="2026-09-28", listing_id="55011")
        repo.stage_directory(req, _make_gallery(tmp_path, listing_id="55011"), ready=False)
        monkeypatch.setenv("BTF_CYCLE_LOCAL_ROOT", str(objects.root))
        monkeypatch.setenv("BTF_CYCLE_ID", req.cycle_id)
        monkeypatch.setenv("BTF_SHOP_ID", req.shop_id)

        with pytest.raises(RuntimeError, match="no READY marker"):
            worker.run_cycle()
        assert not objects.exists(repo.active_name(req.shop_id))

    def test_t2_e4_stage_directory_rejects_local_path_traversal(self, tmp_path):
        outside = tmp_path / "outside.jpg"
        outside.write_bytes(_jpeg_bytes())
        source = tmp_path / "gallery"
        source.mkdir()
        (source / "manifest.json").write_text(json.dumps({
            "listing_id": "55012",
            "total_photos": 1,
            "captioned_photos": 1,
            "photos": [{
                "sequence": 1,
                "photo_id": "p1",
                "filename": "outside.jpg",
                "caption": "Traversal attempt",
                "has_caption": True,
                "thumb_url": "//example/1_th",
                "local_path": "../outside.jpg",
            }],
        }))
        repo = CycleRepository(LocalObjectStore(tmp_path / "objects"))
        req = _make_request(cycle_id="2026-09-29", listing_id="55012")
        with pytest.raises(ValueError, match="unsafe image local_path"):
            repo.stage_directory(req, source, ready=True)

    # --- E5 Boundaries ---

    def test_t2_e5_nonexistent_script_module_fails(self):
        proc = subprocess.run(
            [sys.executable, "-m", "scripts.definitely_nonexistent_module"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
        )
        assert proc.returncode != 0

    def test_t2_e5_invalid_cli_flag_fails_on_stage_cycle(self):
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "scripts.stage_cycle",
                "--cycle-id",
                "c1",
                "--definitely-invalid-flag",
            ],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
        )
        assert proc.returncode != 0
        assert "unrecognized arguments" in proc.stderr

    def test_t2_e5_refusal_stubs_emit_explanation_and_empty_stdout(self):
        for mod, expected_phrase in (
            ("scripts.run_aug22_cycle", "cannot write bid artifacts"),
            ("scripts.run_july11_benchmark", "historical/unverified"),
        ):
            proc = subprocess.run(
                [sys.executable, "-m", mod],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
            )
            assert proc.returncode == 2
            assert proc.stdout == ""
            assert expected_phrase in proc.stderr

    def test_t2_e5_stage_cycle_cli_fails_on_listing_mismatch_and_duplicate(self, tmp_path):
        source = _make_gallery(tmp_path, listing_id="55013", include_auction_meta=True)
        local_root = tmp_path / "cycles_root"
        mismatch = subprocess.run(
            [
                sys.executable,
                "-m",
                "scripts.stage_cycle",
                "--source-dir",
                str(source),
                "--cycle-id",
                "2026-10-11",
                "--listing-id",
                "wrong-id",
                "--local-root",
                str(local_root),
            ],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
        )
        assert mismatch.returncode != 0

        ok = subprocess.run(
            [
                sys.executable,
                "-m",
                "scripts.stage_cycle",
                "--source-dir",
                str(source),
                "--cycle-id",
                "2026-10-11",
                "--local-root",
                str(local_root),
            ],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
        )
        assert ok.returncode == 0

        dup = subprocess.run(
            [
                sys.executable,
                "-m",
                "scripts.stage_cycle",
                "--source-dir",
                str(source),
                "--cycle-id",
                "2026-10-11",
                "--local-root",
                str(local_root),
            ],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
        )
        assert dup.returncode != 0

    def test_t2_e5_stage_cycle_cli_requires_source_dir_or_ready_only(self, tmp_path):
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "scripts.stage_cycle",
                "--cycle-id",
                "2026-10-12",
                "--local-root",
                str(tmp_path / "root"),
            ],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
        )
        assert proc.returncode != 0
        assert "--source-dir is required" in proc.stderr


# ---------------------------------------------------------------------------
# Tier 3 — Cross-Feature Combinations
# ---------------------------------------------------------------------------


class TestTier3CrossFeatureCombinations:
    def test_t3_policy_answer_promotes_memory_updates_questions_html_and_audit(
        self, isolated_server,
    ):
        client = TestClient(isolated_server.app)
        target = next(
            q for q in client.get("/api/questions").json()["asked"]
            if q["kind"] in {"policy", "appetite"}
        )
        answer_text = "BUY — unique cross-feature test policy"
        resp = client.post(
            "/api/answer",
            json={
                "question_id": target["question_id"],
                "answer": answer_text,
                "expected_revision": target["expected_revision"],
            },
        )
        assert resp.status_code == 200
        assert resp.json()["rule"]["revision"] == target["expected_revision"] + 1

        memory = client.get("/api/memory").json()
        assert any(
            r["category"] == target["category"] and r["answer"] == answer_text
            for r in memory["rules"]
        )

        q_after = client.get("/api/questions").json()
        assert all(q["question_id"] != target["question_id"] for q in q_after["asked"])
        assert any(
            a["question_id"] == target["question_id"] and a["rule"] == answer_text
            for a in q_after["auto_answered_from_memory"]
        )

        html = client.get("/").text
        assert "Answered from memory" in html
        assert answer_text in html

        audit = client.get("/api/audit").json()
        assert any(
            ev["kind"] == "answer" and ev["detail"].get("question_id") == target["question_id"]
            for ev in audit["events"]
        )

    def test_t3_lot_grouping_answer_promotes_ruling_updates_lots_and_email(
        self, isolated_server,
    ):
        client = TestClient(isolated_server.app)
        target = next(
            q for q in client.get("/api/questions").json()["asked"]
            if q["kind"] == "lot_grouping"
        )
        ruling_text = "sell as one single lot, one bid"
        resp = client.post(
            "/api/answer",
            json={
                "question_id": target["question_id"],
                "answer": ruling_text,
                "expected_revision": target["expected_revision"],
            },
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["authority_type"] == "lot_ruling"
        assert data["rule"]["lot_ids"] == target["lot_ids"]

        memory = client.get("/api/memory").json()
        assert len(memory["lot_rulings"]) == 1
        assert memory["lot_rulings"][0]["answer"] == ruling_text
        assert memory["lot_rulings"][0]["lot_ids"] == target["lot_ids"]

        lots_by_id = {row["lot_id"]: row for row in client.get("/api/lots").json()["lots"]}
        for lid in target["lot_ids"]:
            assert lots_by_id[lid]["decision"] != "PENDING RULING"

        assert client.get("/api/email").status_code == 200

    def test_t3_worker_publish_switches_server_and_second_cycle_invalidates_cache(
        self, isolated_server, monkeypatch, tmp_path,
    ):
        from src.cycles import worker

        objects = LocalObjectStore(tmp_path / "objects")
        repo = CycleRepository(objects)
        monkeypatch.setenv("BTF_CYCLE_LOCAL_ROOT", str(objects.root))
        monkeypatch.setenv("BTF_MEMORY_BACKEND", "memory")
        monkeypatch.setattr(isolated_server, "CYCLES", repo)
        client = TestClient(isolated_server.app)

        req1 = _make_request(
            cycle_id="2026-10-01",
            listing_id="66001",
            auction_title="Cycle One Showcase",
        )
        repo.stage_directory(req1, _make_gallery(tmp_path / "g1", listing_id="66001"), ready=True)
        _stub_worker_appraisals(monkeypatch, identification="Cycle One Sextant")
        monkeypatch.setenv("BTF_CYCLE_ID", req1.cycle_id)
        monkeypatch.setenv("BTF_SHOP_ID", req1.shop_id)
        assert worker.run_cycle() == 0

        assert "Cycle One Sextant" in client.get("/").text
        assert "2026-10-01" in client.get("/walk").text
        assert client.get("/walk/photo/1").status_code == 200
        assert client.get("/api/lots").json()["total"] == 2
        assert client.get("/api/audit").json()["google"]["cycle_artifact"]["cost_status"]
        assert "Cycle One Showcase" in client.get("/api/email").text

        req2 = _make_request(
            cycle_id="2026-10-08",
            listing_id="66002",
            auction_title="Cycle Two Showcase",
        )
        repo.stage_directory(req2, _make_gallery(tmp_path / "g2", listing_id="66002"), ready=True)
        _stub_worker_appraisals(monkeypatch, identification="Cycle Two Chronometer")
        monkeypatch.setenv("BTF_CYCLE_ID", req2.cycle_id)
        assert worker.run_cycle() == 0

        html2 = client.get("/").text
        assert "Cycle Two Chronometer" in html2
        assert "Cycle One Sextant" not in html2
        assert "Cycle Two Showcase" in client.get("/api/email").text

    def test_t3_concurrent_mutations_serialize_under_server_lock(self, isolated_server):
        client = TestClient(isolated_server.app)
        target_q = next(
            q for q in client.get("/api/questions").json()["asked"]
            if q["kind"] in {"policy", "appetite"}
        )
        target_lot = next(
            lot for lot in client.get("/api/lots").json()["lots"] if lot["allocated"]
        )

        def do_answer():
            return TestClient(isolated_server.app).post(
                "/api/answer",
                json={
                    "question_id": target_q["question_id"],
                    "answer": "BUY — concurrent test",
                    "expected_revision": target_q["expected_revision"],
                },
            )

        def do_elect():
            return TestClient(isolated_server.app).post(
                "/api/sheet/elect",
                json={"lot_id": target_lot["lot_id"], "want": False},
            )

        def do_walk():
            return TestClient(isolated_server.app).post(
                "/api/walk/edge",
                json={"seq_a": 2, "seq_b": 181, "status": "rejected"},
            )

        with ThreadPoolExecutor(max_workers=4) as pool:
            f_ans_1 = pool.submit(do_answer)
            f_ans_2 = pool.submit(do_answer)
            f_elect = pool.submit(do_elect)
            f_walk = pool.submit(do_walk)

            ans_codes = sorted([f_ans_1.result().status_code, f_ans_2.result().status_code])
            assert ans_codes == [200, 409]
            assert f_elect.result().status_code == 200
            assert f_walk.result().status_code == 200

        lots_after = {row["lot_id"]: row for row in client.get("/api/lots").json()["lots"]}
        assert lots_after[target_lot["lot_id"]]["allocated"] is False
        assert any(
            a["question_id"] == target_q["question_id"]
            for a in client.get("/api/questions").json()["auto_answered_from_memory"]
        )
        assert any(
            r["category"] == target_q["category"]
            for r in client.get("/api/memory").json()["rules"]
        )
        assert client.get("/walk").status_code == 200

    def test_t3_uvicorn_subprocess_file_memory_persists_across_restart(self, tmp_path):
        rules_file = tmp_path / "rules.json"
        env_args = {
            "BTF_MEMORY_BACKEND": "file",
            "BTF_MEMORY_PATH": str(rules_file),
            "OPERATOR_TOKEN": "restart-tok",
        }
        proc1, base1 = _start_uvicorn(tmp_path, **env_args)
        try:
            with httpx.Client(base_url=base1, timeout=5.0) as http:
                target = next(
                    q for q in http.get("/api/questions").json()["asked"]
                    if q["kind"] in {"policy", "appetite"}
                )
                ans = http.post(
                    "/api/answer",
                    headers={"X-Operator-Token": "restart-tok"},
                    json={
                        "question_id": target["question_id"],
                        "answer": "BUY — persisted across restart",
                        "expected_revision": target["expected_revision"],
                    },
                )
                assert ans.status_code == 200
        finally:
            _stop_uvicorn(proc1)

        assert rules_file.is_file()
        proc2, base2 = _start_uvicorn(tmp_path, **env_args)
        try:
            with httpx.Client(base_url=base2, timeout=5.0) as http:
                mem = http.get("/api/memory").json()
                assert mem["backend"] == "file"
                assert any(
                    r["category"] == target["category"]
                    and r["answer"] == "BUY — persisted across restart"
                    for r in mem["rules"]
                )
                q_after = http.get("/api/questions").json()
                assert all(q["question_id"] != target["question_id"] for q in q_after["asked"])
                assert any(
                    a["question_id"] == target["question_id"]
                    for a in q_after["auto_answered_from_memory"]
                )
        finally:
            _stop_uvicorn(proc2)


# ---------------------------------------------------------------------------
# Tier 4 — Real-World Application Scenarios
# ---------------------------------------------------------------------------


class TestTier4RealWorldScenarios:
    def test_t4_scenario1_complete_operator_friday_desk_review_workflow(
        self, isolated_server, monkeypatch,
    ):
        monkeypatch.setenv("OPERATOR_TOKEN", "friday-desk-token")
        headers = {"X-Operator-Token": "friday-desk-token"}
        client = TestClient(isolated_server.app)

        # Stage 1: Load console and question queue
        console = client.get("/")
        assert console.status_code == 200
        assert "id=\"stage-walk\"" in console.text
        asked = client.get("/api/questions").json()["asked"]
        policy_q = next(q for q in asked if q["kind"] in {"policy", "appetite"})

        # Stage 2: Promote standing policy answer
        ans_resp = client.post(
            "/api/answer",
            headers=headers,
            json={
                "question_id": policy_q["question_id"],
                "answer": "BUY — Friday desk verified category",
                "expected_revision": policy_q["expected_revision"],
            },
        )
        assert ans_resp.status_code == 200

        # Stage 3: Decline an expensive allocated lot and price a pending lot
        lots = client.get("/api/lots").json()["lots"]
        allocated_lot = max(
            (row for row in lots if row["allocated"]),
            key=lambda row: row["all_in"] or 0.0,
        )
        pending_lot = next(row for row in lots if row["decision"] == "PENDING DEEP COMPS")

        assert client.post(
            "/api/sheet/elect",
            headers=headers,
            json={"lot_id": allocated_lot["lot_id"], "want": False},
        ).status_code == 200

        price_resp = client.post(
            "/api/sheet/price",
            headers=headers,
            json={"lot_id": pending_lot["lot_id"], "max_bid": 20},
        )
        assert price_resp.status_code == 200
        assert price_resp.json()["after"]["decisions"][pending_lot["lot_id"]]["allocated"] is True

        # Stage 4: Split a walk return edge
        assert client.post(
            "/api/walk/edge",
            headers=headers,
            json={"seq_a": 2, "seq_b": 181, "status": "rejected"},
        ).status_code == 200

        # Verify clerk email, audit trail, rendered HTML, and frozen sent snapshot
        email_text = client.get("/api/email").text
        assert f"[{pending_lot['lot_id']}]" in email_text
        assert f"[{allocated_lot['lot_id']}]" not in email_text

        audit_kinds = {ev["kind"] for ev in client.get("/api/audit").json()["events"]}
        assert {"answer", "sheet_elect", "sheet_price", "walk_edge"} <= audit_kinds
        assert "Answered from memory" in client.get("/").text

        _, _, _, _, sent, _, _ = isolated_server.get_aug22_state(sheet="sent")
        assert sent.allocated == 9
        assert sent.committed_max == 275.0
        assert sent.committed_all_in == 316.25

    def test_t4_scenario2_offline_demos_and_worker_publish_to_server_view(
        self, isolated_server, monkeypatch, tmp_path,
    ):
        from src.cycles import worker

        demo_proc = subprocess.run(
            [sys.executable, "-m", "demo.run_demo"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
        )
        assert demo_proc.returncode == 0
        assert "bids allocated        9" in demo_proc.stdout

        cycles_proc = subprocess.run(
            [sys.executable, "-m", "demo.run_cycles"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
        )
        assert cycles_proc.returncode == 0
        assert "cycle 2 asked   5" in _strip_ansi(cycles_proc.stdout)

        objects = LocalObjectStore(tmp_path / "objects")
        repo = CycleRepository(objects)
        req = _make_request(
            cycle_id="2026-10-17",
            listing_id="77001",
            auction_title="Autumn Country Estate",
        )
        repo.stage_directory(req, _make_gallery(tmp_path, listing_id="77001"), ready=True)
        _stub_worker_appraisals(monkeypatch, identification="Brass Barometer & Nautical Lot")
        monkeypatch.setenv("BTF_CYCLE_LOCAL_ROOT", str(objects.root))
        monkeypatch.setenv("BTF_CYCLE_ID", req.cycle_id)
        monkeypatch.setenv("BTF_SHOP_ID", req.shop_id)
        monkeypatch.setenv("BTF_MEMORY_BACKEND", "memory")
        assert worker.run_cycle() == 0

        monkeypatch.setattr(isolated_server, "CYCLES", repo)
        client = TestClient(isolated_server.app)
        assert "Autumn Country Estate" in client.get("/api/email").text
        assert "Brass Barometer &amp; Nautical Lot" in client.get("/").text
        assert "2026-10-17" in client.get("/walk").text
        photo = client.get("/walk/photo/1")
        assert photo.status_code == 200
        assert photo.content[:2] == b"\xff\xd8"
        lots = client.get("/api/lots").json()
        assert lots["summary"]["allocated"] == 1
        assert client.get("/api/audit").json()["google"]["cycle_artifact"]["cost_status"]

    def test_t4_scenario3_budget_cap_conflict_rollback_and_recovery(self, isolated_server):
        client = TestClient(isolated_server.app)
        baseline_email = client.get("/api/email").text
        baseline_lots = client.get("/api/lots").json()
        pending = next(
            row for row in baseline_lots["lots"] if row["decision"] == "PENDING DEEP COMPS"
        )

        # Over-budget bid fails closed and rolls back completely
        over_cap = client.post(
            "/api/sheet/price",
            json={"lot_id": pending["lot_id"], "max_bid": 5000},
        )
        assert over_cap.status_code == 409
        assert client.get("/api/email").text == baseline_email
        assert client.get("/api/lots").json() == baseline_lots

        # Valid bid within remaining budget succeeds (snaps 7.5 -> 5.0)
        valid = client.post(
            "/api/sheet/price",
            json={"lot_id": pending["lot_id"], "max_bid": 7.5},
        )
        assert valid.status_code == 200
        assert valid.json()["max_bid"] == 5.0

        # Reject and then re-approve walk edge
        assert client.post(
            "/api/walk/edge", json={"seq_a": 2, "seq_b": 181, "status": "rejected"},
        ).status_code == 200
        assert client.post(
            "/api/walk/edge", json={"seq_a": 2, "seq_b": 181, "status": "approved"},
        ).status_code == 200

        final_lots = client.get("/api/lots").json()
        assert final_lots["summary"]["committed_all_in"] <= 600.0
        assert f"[{pending['lot_id']}]" in client.get("/api/email").text
        audit_events = client.get("/api/audit").json()["events"]
        assert [ev["kind"] for ev in audit_events] == ["sheet_price", "walk_edge", "walk_edge"]

    def test_t4_scenario4_live_cycle_degradation_and_aug22_continuity(
        self, isolated_server, monkeypatch, tmp_path,
    ):
        from src.cycles import worker

        objects = LocalObjectStore(tmp_path / "objects")
        repo = CycleRepository(objects)
        req = _make_request(
            cycle_id="2026-10-24",
            listing_id="88001",
            auction_title="Live Cycle Before Corruption",
        )
        repo.stage_directory(req, _make_gallery(tmp_path, listing_id="88001"), ready=True)
        _stub_worker_appraisals(monkeypatch, identification="Live Cycle Telescope")
        monkeypatch.setenv("BTF_CYCLE_LOCAL_ROOT", str(objects.root))
        monkeypatch.setenv("BTF_CYCLE_ID", req.cycle_id)
        monkeypatch.setenv("BTF_SHOP_ID", req.shop_id)
        monkeypatch.setenv("BTF_MEMORY_BACKEND", "memory")
        assert worker.run_cycle() == 0

        monkeypatch.setattr(isolated_server, "CYCLES", repo)
        client = TestClient(isolated_server.app)
        assert client.get("/api/cycles/current").status_code == 200
        assert "Live Cycle Telescope" in client.get("/").text
        assert client.get("/api/lots").json()["total"] == 2
        assert "Live Cycle Before Corruption" in client.get("/api/email").text

        # Corrupt ACTIVE.json on disk -> graceful degradation back to Aug-22
        objects.put_bytes(
            repo.active_name(req.shop_id),
            b"{corrupt-active-json",
            content_type="application/json",
        )
        assert client.get("/api/cycles/current").status_code == 404
        assert "2026-08-22" in client.get("/").text
        assert client.get("/api/lots").json()["total"] > 10
        assert "August 22" in client.get("/api/email").text

        # Missing ACTIVE.json -> /api/cycles/current returns 404 while UI stays Aug-22
        objects.delete(repo.active_name(req.shop_id))
        assert client.get("/api/cycles/current").status_code == 404
        assert "2026-08-22" in client.get("/").text

    def test_t4_scenario5_multi_cycle_standing_policy_carryover(
        self, isolated_server, monkeypatch, tmp_path,
    ):
        from src.cycles import worker

        rules_path = tmp_path / "durable_rules.json"
        objects = LocalObjectStore(tmp_path / "objects")
        repo = CycleRepository(objects)

        monkeypatch.setenv("BTF_CYCLE_LOCAL_ROOT", str(objects.root))
        monkeypatch.setenv("BTF_MEMORY_BACKEND", "file")
        monkeypatch.setenv("BTF_MEMORY_PATH", str(rules_path))

        shared_store = FileRuleStore(
            rules_path, seed=seed_rules(), shop_id=isolated_server.SHOP_ID,
        )
        monkeypatch.setattr(isolated_server, "RULES", shared_store)
        monkeypatch.setattr(isolated_server, "CYCLES", repo)
        client = TestClient(isolated_server.app)

        question_spec = {
            "kind": "appetite",
            "prompt": "Stock antique French mantel clocks for the storefront?",
            "wants_photo": False,
            "confidence_gap": 0.4,
        }

        # Cycle A: BT-002 (low-fit unallocated) raises appetite question in "antique clocks"
        req_a = _make_request(
            cycle_id="2026-11-01",
            listing_id="91001",
            auction_title="Early November Clock Sale",
        )
        repo.stage_directory(
            req_a,
            _make_gallery(
                tmp_path / "gal_a",
                listing_id="91001",
                photos_spec=[
                    {"sequence": 1, "photo_id": "a1", "caption": "Brass ship barometer"},
                    {"sequence": 2, "photo_id": "a2", "caption": "French mantel clock"},
                ],
            ),
            ready=True,
        )
        _stub_worker_appraisals(
            monkeypatch,
            category="antique clocks",
            identification="Brass barometer",
            question_on_seq2=question_spec,
        )
        monkeypatch.setenv("BTF_CYCLE_ID", req_a.cycle_id)
        monkeypatch.setenv("BTF_SHOP_ID", req_a.shop_id)
        assert worker.run_cycle() == 0

        q_a = client.get("/api/questions").json()
        assert len(q_a["asked"]) == 1
        clock_q = q_a["asked"][0]
        assert clock_q["category"] == "antique clocks"

        # Operator promotes standing policy rule in Cycle A
        ans_resp = client.post(
            "/api/answer",
            json={
                "question_id": clock_q["question_id"],
                "answer": "BUY — French mantel clocks sell quickly",
                "expected_revision": clock_q["expected_revision"],
            },
        )
        assert ans_resp.status_code == 200
        assert ans_resp.json()["authority_type"] == "standing_policy"

        # Cycle B: Same category emits the question on an allocated lot, and worker
        # auto-answers it from durable FileRuleStore memory learned in Cycle A.
        req_b = _make_request(
            cycle_id="2026-11-08",
            listing_id="91002",
            auction_title="Mid November Estate Sale",
        )
        repo.stage_directory(
            req_b,
            _make_gallery(
                tmp_path / "gal_b",
                listing_id="91002",
                photos_spec=[
                    {"sequence": 1, "photo_id": "b1", "caption": "Gilt bronze mantel clock"},
                    {"sequence": 2, "photo_id": "b2", "caption": "Assorted clock keys"},
                ],
            ),
            ready=True,
        )
        _stub_worker_appraisals(
            monkeypatch,
            category="antique clocks",
            identification="Gilt bronze French mantel clock",
            question_on_seq1=question_spec,
        )
        monkeypatch.setenv("BTF_CYCLE_ID", req_b.cycle_id)
        assert worker.run_cycle() == 0

        assert client.get("/api/cycles/current").json()["active"]["cycle_id"] == "2026-11-08"
        q_b = client.get("/api/questions").json()
        assert q_b["asked"] == []
        assert any(
            row["learned_cycle"] == "2026-11-01"
            and row["rule"] == "BUY — French mantel clocks sell quickly"
            for row in q_b["auto_answered_from_memory"]
        )
