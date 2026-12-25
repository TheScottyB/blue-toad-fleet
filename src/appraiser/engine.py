"""
src/appraiser/engine.py — Live Vertex AI Triage and Appraisal Engine.

Executes real structured model inference via google-genai on Vertex AI:
- Stage 1: Triage using gemini-3.5-flash-lite / gemini-2.5-flash (routing, not a drop gate)
- Stage 2: Structured Appraisal using gemini-3.6-flash / gemini-2.5-flash

Includes persistent caching to JSON for reproducibility, cost control,
and seamless offline operation.
"""

import json
import os
import sys
import tempfile
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, as_completed, wait
from pathlib import Path
from typing import Optional, Any, Callable

try:
    from google import genai
    from google.genai import types
    GENAI_AVAILABLE = True
except ImportError:
    GENAI_AVAILABLE = False

from src.appraisal import Appraisal, Confidence, Question, QuestionKind, StandingRule
from src.appraiser.images import assert_appraisal_grade, image_mime_type, read_local_image
from src.appraiser.containers import CONTAINER_TYPES, NormalizedBox, crop_to_container
from src.appraiser.routing import TRIAGE_MODEL, APPRAISAL_MODEL
from src.evidence.telemetry import UsageTelemetry
from src.appraiser.pricing import (
    PRICE_SCHEMA, PRICING_SYSTEM, build_pricing_prompt,
    sources_from_response, parse_price_payload,
)
from src.appraiser.schema import (
    TRIAGE_SCHEMA, APPRAISAL_SCHEMA, CONTAINER_LOCATION_SCHEMA,
    CONTAINER_DECOMPOSITION_SCHEMA, to_vertex,
)
from src.appraiser.prompts import (
    TRIAGE_SYSTEM,
    APPRAISAL_SYSTEM,
    CONTAINER_LOCATION_SYSTEM,
    CONTAINER_DECOMPOSITION_SYSTEM,
    build_triage_prompt,
    build_appraisal_prompt,
    build_container_location_prompt,
    build_container_decomposition_prompt,
)


class AppraisalEngine:
    def __init__(
        self,
        project: Optional[str] = None,
        location: Optional[str] = None,
        triage_model: str = TRIAGE_MODEL,
        appraisal_model: str = APPRAISAL_MODEL,
        telemetry: UsageTelemetry | None = None,
    ):
        self.project = project or os.environ.get("GOOGLE_CLOUD_PROJECT", "threebatdrone-prod-420")
        self.location = location or os.environ.get("VERTEX_LOCATION", "global")
        self.triage_model = triage_model
        self.appraisal_model = appraisal_model
        self.telemetry = telemetry
        self._client: Optional[Any] = None

    def _generate(
        self,
        *,
        stage: str,
        model: str,
        contents: Any,
        config: Any,
        retry_index: int = 0,
        fallback: bool = False,
    ) -> Any:
        invoke = lambda: self.client.models.generate_content(
            model=model, contents=contents, config=config,
        )
        if self.telemetry is None:
            return invoke()
        return self.telemetry.call(
            stage=stage,
            model=model,
            retry_index=retry_index,
            fallback=fallback,
            invoke=invoke,
        )

    @property
    def client(self):
        if self._client is None and GENAI_AVAILABLE:
            try:
                self._client = genai.Client(
                    vertexai=True,
                    project=self.project,
                    location=self.location,
                )
            except Exception as e:
                print(f"[!] Warning: Could not initialize Vertex AI client: {e}", file=sys.stderr)
                self._client = None
        return self._client

    @staticmethod
    def will_use_cache(cache_path: Optional[Path | str], force_refresh: bool,
                       required_ids: Optional[set[str]] = None,
                       required_fields: Optional[set[str]] = None) -> bool:
        """
        Whether a batch with these arguments will serve from cache.

        Exists so callers can report what actually happened instead of guessing
        from whether the file is on disk — those are different questions, and
        conflating them made a --live run announce itself as cached.

        `required_ids` is the coverage check. "Non-empty list" is not the same
        as "has what I asked for": when the candidate set grew from 214 to 228
        the cache answered yes and fourteen lots were never appraised, one of
        them carrying a live bid. A cache that is missing anything requested is
        not a cache, it is a partial run wearing one.
        """
        if not cache_path or force_refresh:
            return False
        p = Path(cache_path)
        if not p.is_file():
            return False
        try:
            cached = json.loads(p.read_text())
        except Exception:
            return False
        if not isinstance(cached, list) or not cached:
            return False
        if required_ids:
            by_id = {
                (r.get("lot_id") or r.get("photo_id")): r
                for r in cached if isinstance(r, dict)
            }
            if required_ids - set(by_id):
                return False
            if any(by_id[rid].get("error") for rid in required_ids):
                return False
        elif any(isinstance(r, dict) and r.get("error") for r in cached):
            return False
        if required_fields:
            for row in cached:
                if not isinstance(row, dict):
                    return False
                if any(row.get(f) in (None, "") for f in required_fields):
                    return False
        return True

    def triage_photo(
        self,
        photo_id: str,
        caption: str,
        image_bytes: Optional[bytes] = None,
        previous_summary: Optional[str] = None,
    ) -> dict:
        """Execute Stage 1 fast triage on a single photo."""
        if not self.client:
            raise RuntimeError("Vertex AI client is not available.")

        prompt_text = build_triage_prompt(caption=caption, previous_summary=previous_summary)
        contents = [prompt_text]
        if image_bytes:
            contents.append(types.Part.from_bytes(
                data=image_bytes, mime_type=image_mime_type(image_bytes) or "image/jpeg"))

        vertex_schema = to_vertex(TRIAGE_SCHEMA)
        models_to_try = [self.triage_model, "gemini-2.5-flash"]

        last_err = None
        for retry_index, model in enumerate(models_to_try):
            try:
                resp = self._generate(
                    stage="triage",
                    model=model,
                    contents=contents,
                    config=types.GenerateContentConfig(
                        system_instruction=TRIAGE_SYSTEM,
                        response_mime_type="application/json",
                        response_schema=vertex_schema,
                        temperature=0.1,
                    ),
                    retry_index=retry_index,
                    fallback=model != self.triage_model,
                )
                data = json.loads(resp.text)
                data["photo_id"] = photo_id
                data["model_used"] = model
                return data
            except Exception as e:
                last_err = e
                continue

        raise RuntimeError(f"Triage failed for photo {photo_id}: {last_err}")

    def appraise_lot(
        self,
        lot_id: str,
        caption: str,
        image_bytes: Optional[bytes] = None,
        category_hint: Optional[str] = None,
        standing_rules: Optional[list[StandingRule]] = None,
        container_decomposition: Optional[dict] = None,
    ) -> dict:
        """
        Execute Stage 2 detailed structured appraisal on a candidate lot.

        The photo is checked before anything else — before the credential check,
        so that a thumbnail fails as a thumbnail rather than as a missing client
        when this runs offline.
        """
        assert_appraisal_grade(image_bytes, lot_id=lot_id)

        if not self.client:
            raise RuntimeError("Vertex AI client is not available.")

        prompt_text = build_appraisal_prompt(
            caption=caption,
            category_hint=category_hint,
            standing_rules=standing_rules,
            container_decomposition=container_decomposition,
        )
        contents = [prompt_text]
        if image_bytes:
            contents.append(types.Part.from_bytes(
                data=image_bytes, mime_type=image_mime_type(image_bytes) or "image/jpeg"))

        vertex_schema = to_vertex(APPRAISAL_SCHEMA)
        models_to_try = [self.appraisal_model, "gemini-2.5-flash"]

        last_err = None
        for retry_index, model in enumerate(models_to_try):
            try:
                resp = self._generate(
                    stage="appraisal",
                    model=model,
                    contents=contents,
                    config=types.GenerateContentConfig(
                        system_instruction=APPRAISAL_SYSTEM,
                        response_mime_type="application/json",
                        response_schema=vertex_schema,
                        temperature=0.1,
                    ),
                    retry_index=retry_index,
                    fallback=model != self.appraisal_model,
                )
                data = json.loads(resp.text)
                data["lot_id"] = lot_id
                data["model_used"] = model
                if container_decomposition and container_decomposition.get("is_container_lot"):
                    # This is evidence supplied to the appraisal, not model output
                    # from APPRAISAL_SCHEMA, so preserve it beside the response.
                    data["container_decomposition"] = container_decomposition
                return data
            except Exception as e:
                last_err = e
                continue

        raise RuntimeError(f"Appraisal failed for lot {lot_id}: {last_err}")

    def locate_container(
        self,
        lot_id: str,
        caption: str,
        image_bytes: Optional[bytes] = None,
        spatial_context: Optional[str] = None,
    ) -> dict:
        """Find one defensible physical inclusion boundary in the full photo."""
        assert_appraisal_grade(image_bytes, lot_id=lot_id)
        if not self.client:
            raise RuntimeError("Vertex AI client is not available.")

        contents = [build_container_location_prompt(caption, spatial_context)]
        contents.append(types.Part.from_bytes(
            data=image_bytes, mime_type=image_mime_type(image_bytes) or "image/jpeg"))
        last_err = None
        for retry_index, model in enumerate([self.appraisal_model, "gemini-2.5-flash"]):
            try:
                resp = self._generate(
                    stage="decomposition.locate",
                    model=model,
                    contents=contents,
                    config=types.GenerateContentConfig(
                        system_instruction=CONTAINER_LOCATION_SYSTEM,
                        response_mime_type="application/json",
                        response_schema=to_vertex(CONTAINER_LOCATION_SCHEMA),
                        temperature=0.0,
                    ),
                    retry_index=retry_index,
                    fallback=model != self.appraisal_model,
                )
                data = json.loads(resp.text)
                if not data.get("is_container_lot"):
                    data.update(container_type="none", boundary=None)
                elif NormalizedBox.from_mapping(data.get("boundary")) is None:
                    raise ValueError("model returned an invalid container boundary")
                elif data.get("container_type") not in set(CONTAINER_TYPES) - {"none"}:
                    raise ValueError("model returned an invalid container type")
                data["lot_id"] = lot_id
                data["model_used"] = model
                return data
            except Exception as e:
                last_err = e
        raise RuntimeError(f"Container location failed for lot {lot_id}: {last_err}")

    def decompose_container(
        self,
        lot_id: str,
        caption: str,
        image_bytes: Optional[bytes] = None,
        spatial_boundary: Optional[dict | NormalizedBox] = None,
        spatial_context: Optional[str] = None,
        container_type: Optional[str] = None,
    ) -> dict:
        """Crop one container out of room clutter, then itemize only that crop.

        ``spatial_boundary`` is the handoff from a Spatial Room Graph when one
        exists.  With no handoff, the locator pass derives it from the photo.
        The return value describes one auction lot; its ``contents`` are not
        independently priceable lots.
        """
        assert_appraisal_grade(image_bytes, lot_id=lot_id)

        supplied = (spatial_boundary if isinstance(spatial_boundary, NormalizedBox)
                    else NormalizedBox.from_mapping(spatial_boundary))
        if spatial_boundary is not None and supplied is None:
            raise ValueError(f"{lot_id}: supplied spatial boundary is invalid")
        if (supplied is not None and container_type is not None
                and container_type not in set(CONTAINER_TYPES) - {"none"}):
            raise ValueError(f"{lot_id}: supplied container type is invalid")

        if supplied is None:
            location = self.locate_container(
                lot_id=lot_id,
                caption=caption,
                image_bytes=image_bytes,
                spatial_context=spatial_context,
            )
            if not location.get("is_container_lot"):
                return {
                    **location,
                    "contents": [],
                    "background_exclusions": [],
                    "hidden_extent": "none",
                    "questions": [],
                }
            boundary = NormalizedBox.from_mapping(location["boundary"])
            resolved_type = location.get("container_type") or "other"
        else:
            boundary = supplied
            resolved_type = container_type or "other"
            location = {
                "lot_id": lot_id,
                "is_container_lot": True,
                "container_type": resolved_type,
                "boundary": boundary.as_dict(),
                "confidence": "high",
                "reason": spatial_context or "Boundary supplied by Spatial Room Graph.",
                "model_used": "spatial-room-graph",
            }

        cropped = crop_to_container(image_bytes, boundary)
        if not self.client:
            raise RuntimeError("Vertex AI client is not available.")

        contents = [build_container_decomposition_prompt(caption, resolved_type)]
        contents.append(types.Part.from_bytes(data=cropped, mime_type="image/jpeg"))
        last_err = None
        for retry_index, model in enumerate([self.appraisal_model, "gemini-2.5-flash"]):
            try:
                resp = self._generate(
                    stage="decomposition.itemize",
                    model=model,
                    contents=contents,
                    config=types.GenerateContentConfig(
                        system_instruction=CONTAINER_DECOMPOSITION_SYSTEM,
                        response_mime_type="application/json",
                        response_schema=to_vertex(CONTAINER_DECOMPOSITION_SCHEMA),
                        temperature=0.1,
                    ),
                    retry_index=retry_index,
                    fallback=model != self.appraisal_model,
                )
                data = json.loads(resp.text)
                return {
                    **location,
                    **data,
                    "lot_id": lot_id,
                    "is_container_lot": True,
                    "container_type": resolved_type,
                    "boundary": boundary.as_dict(),
                    "boundary_model_used": location.get("model_used"),
                    "model_used": model,
                }
            except Exception as e:
                last_err = e
        raise RuntimeError(f"Container decomposition failed for lot {lot_id}: {last_err}")

    def _generate_with_retry(
        self,
        *,
        stage: str,
        models: list[str],
        contents: Any,
        config: Any,
        backoff_seconds: float = 0.25,
    ) -> Any:
        last_err: Exception | None = None
        for retry_index, model in enumerate(models):
            try:
                return self._generate(
                    stage=stage,
                    model=model,
                    contents=contents,
                    config=config,
                    retry_index=retry_index,
                    fallback=model != self.appraisal_model,
                )
            except Exception as exc:
                last_err = exc
                if retry_index + 1 < len(models) and backoff_seconds > 0:
                    time.sleep(backoff_seconds * (2 ** retry_index))
        raise RuntimeError(f"Grounded {stage} failed: {last_err}") from last_err

    def grounded_search(self, identification: str, category: str = "") -> dict | None:
        """
        One Google-Search pass. Returns the research note even when extract fails.

        Two Vertex calls, because a response_schema on the search call yields
        zero grounding_chunks. Search runs free-text and keeps citations; a
        second, no-search call only reads numbers out of that prose.
        """
        if not self.client:
            raise RuntimeError("Vertex AI client is not available.")

        models_to_try = (
            [self.appraisal_model, self.appraisal_model, "gemini-2.5-flash"]
            if self.appraisal_model != "gemini-2.5-flash"
            else [self.appraisal_model, self.appraisal_model]
        )
        grounded = self._generate_with_retry(
            stage="grounding.search",
            models=models_to_try,
            contents=[build_pricing_prompt(identification, category)],
            config=types.GenerateContentConfig(
                system_instruction=PRICING_SYSTEM,
                tools=[types.Tool(google_search=types.GoogleSearch())],
                temperature=0.2,
            ),
        )
        prose = (grounded.text or "").strip()
        sources = sources_from_response(grounded)
        if not prose:
            return None

        extracted = self._generate_with_retry(
            stage="grounding.extract",
            models=models_to_try,
            contents=["Read the completed-sale USD figures out of this research note. "
                      "Report only what it states; invent nothing.\n\n" + prose],
            config=types.GenerateContentConfig(
                system_instruction=(
                    "Extract only USD completed-sale price figures explicitly stated "
                    "in the supplied research note. Never invent figures or treat "
                    "non-USD currencies as USD."
                ),
                response_mime_type="application/json",
                response_schema=to_vertex(PRICE_SCHEMA),
                temperature=0.0,
            ),
        )
        try:
            payload = json.loads(extracted.text or "")
            price = parse_price_payload(payload, sources)
        except (TypeError, ValueError):
            price = None
        return {"prose": prose, "sources": sources, "price": price}

    def price_lot_grounded(self, identification: str, category: str = ""):
        """
        One grounded price. Two calls, because Vertex will not give both at once.

        With a response_schema attached, grounding_metadata comes back with zero
        grounding_chunks — the search still runs and the queries are recorded,
        but the retrieved pages are not returned. Drop the schema and the same
        call yields six. Verified on the live endpoint both ways.

        Citations are not optional here: an uncited price is the model's opinion,
        and opinions are what this system exists not to bid on. So the grounded
        call runs free-text and keeps its chunks, and a second call — cheap, no
        tools, no search — reads the numbers out of that text into the schema.
        The second call sees only the first's prose, so it cannot introduce a
        figure the grounded pass did not find.
        """
        hit = self.grounded_search(identification, category)
        return None if hit is None else hit["price"]

    def run_triage_batch(
        self,
        photos: list[dict],
        cache_path: Optional[Path | str] = None,
        force_refresh: bool = False,
        max_workers: int = 4,
        progress_callback: Optional[Callable[[int, int], None]] = None,
    ) -> list[dict]:
        """
        Batch triage across a photo drop.
        Loads from cache_path if present unless force_refresh is True.
        """
        required = {p["photo_id"] for p in photos if p.get("photo_id")}
        if self.will_use_cache(cache_path, force_refresh, required_ids=required):
            return json.loads(Path(cache_path).read_text())

        if not self.client:
            raise RuntimeError("Vertex AI client not available and no valid cache found.")

        total = len(photos)
        completed = 0
        previous_summaries: list[str | None] = []
        last_caption: str | None = None
        for item in photos:
            caption = str(item.get("caption") or "")
            previous_summaries.append(last_caption if not caption.strip() else None)
            if caption.strip():
                last_caption = caption.strip()

        def _triage_one(item: dict, prev_sum: str | None) -> dict:
            img_bytes = read_local_image(item.get("local_path"))
            return self.triage_photo(
                photo_id=item["photo_id"],
                caption=item.get("caption", ""),
                image_bytes=img_bytes,
                previous_summary=prev_sum,
            )

        indexed: list[tuple[int, dict]] = []
        with ThreadPoolExecutor(max_workers=max(1, max_workers)) as executor:
            future_to_meta = {
                executor.submit(_triage_one, item, prev_sum): (idx, item)
                for idx, (item, prev_sum) in enumerate(zip(photos, previous_summaries))
            }
            for future in as_completed(future_to_meta):
                idx, item = future_to_meta[future]
                photo_id = item["photo_id"]
                caption = item.get("caption", "")
                try:
                    res = future.result()
                except Exception as e:
                    res = {
                        "photo_id": photo_id,
                        "is_lot": True,
                        "same_lot_as_previous": False,
                        "category": "other",
                        "summary": caption[:40] if caption else "Uncaptioned item",
                        "fit_score": 0.20,
                        "worth_appraising": False,
                        "needs_decomposition": False,
                        "error": str(e),
                    }
                indexed.append((idx, res))
                completed += 1
                if progress_callback:
                    progress_callback(completed, total)

        indexed.sort(key=lambda pair: pair[0])
        results = [row for _, row in indexed]
        self._write_batch_cache(cache_path, results)
        return results

    def run_appraisal_batch(
        self,
        candidates: list[dict],
        standing_rules: Optional[list[StandingRule]] = None,
        cache_path: Optional[Path | str] = None,
        force_refresh: bool = False,
        max_workers: int = 4,
        progress_callback: Optional[Callable[[int, int], None]] = None,
        result_callback: Optional[Callable[[dict], None]] = None,
    ) -> list[dict]:
        """
        Batch appraisal on survivor candidate lots.
        Loads from cache_path if present unless force_refresh is True.
        """
        required = {c["lot_id"] for c in candidates if c.get("lot_id")}
        if self.will_use_cache(cache_path, force_refresh, required_ids=required):
            cached = json.loads(Path(cache_path).read_text())
            if result_callback:
                for row in cached:
                    result_callback(row)
            return cached

        results = []
        if not self.client:
            raise RuntimeError(
                "Vertex AI client not available and no cache covering all "
                f"{len(required)} requested lot(s).")

        total = len(candidates)
        completed = 0

        def _appraise_one(item: dict) -> dict:
            kwargs = {
                "lot_id": item["lot_id"],
                "caption": item.get("caption", ""),
                "image_bytes": read_local_image(item.get("local_path")),
                "category_hint": item.get("category_hint"),
                "standing_rules": standing_rules,
            }
            if item.get("container_decomposition"):
                kwargs["container_decomposition"] = item["container_decomposition"]
            return self.appraise_lot(**kwargs)

        with ThreadPoolExecutor(max_workers=max(1, max_workers)) as executor:
            future_to_lot = {
                executor.submit(_appraise_one, item): item["lot_id"]
                for item in candidates
            }

            for f in as_completed(future_to_lot):
                lot_id = future_to_lot[f]
                try:
                    res = f.result()
                except Exception as e:
                    res = {
                        "lot_id": lot_id,
                        "identification": f"Lot {lot_id}",
                        "maker": None,
                        "period": None,
                        "marks_observed": [],
                        "category": "other",
                        "condition_notes": ["Uninspected due to evaluation error"],
                        "condition_penalty": 0.0,
                        "fit_score": 0.5,
                        "confidence": "low",
                        "value_magnitude_hint": 0.0,
                        "questions": [],
                        "is_container": False,
                        "contents": [],
                        "error": str(e),
                    }
                results.append(res)
                if result_callback:
                    result_callback(res)
                completed += 1
                if progress_callback:
                    progress_callback(completed, total)

        # Sort results by lot_id for deterministic output
        results.sort(key=lambda r: r.get("lot_id", ""))
        self._write_batch_cache(cache_path, results)
        return results

    def run_decomposition_batch(
        self,
        candidates: list[dict],
        cache_path: Optional[Path | str] = None,
        force_refresh: bool = False,
        max_workers: int = 4,
        progress_callback: Optional[Callable[[int, int], None]] = None,
    ) -> list[dict]:
        """Spatially isolate and itemize every selected container candidate."""
        if not candidates:
            return []
        required = {c["lot_id"] for c in candidates if c.get("lot_id")}
        if self.will_use_cache(cache_path, force_refresh, required_ids=required):
            return json.loads(Path(cache_path).read_text())
        if not self.client:
            raise RuntimeError(
                "Vertex AI client not available and no cache covering all "
                f"{len(required)} requested container lot(s).")

        results = []
        completed = 0

        def _decompose_one(item: dict) -> dict:
            kwargs = {
                "lot_id": item["lot_id"],
                "caption": item.get("caption", ""),
                "image_bytes": read_local_image(item.get("local_path")),
                "spatial_context": item.get("spatial_context"),
            }
            if item.get("spatial_boundary") is not None:
                kwargs["spatial_boundary"] = item["spatial_boundary"]
            if item.get("container_type"):
                kwargs["container_type"] = item["container_type"]
            return self.decompose_container(**kwargs)

        with ThreadPoolExecutor(max_workers=max(1, max_workers)) as executor:
            future_to_lot = {
                executor.submit(_decompose_one, item): item["lot_id"]
                for item in candidates
            }

            for future in as_completed(future_to_lot):
                lot_id = future_to_lot[future]
                try:
                    result = future.result()
                except Exception as e:
                    result = {
                        "lot_id": lot_id,
                        "is_container_lot": False,
                        "container_type": "none",
                        "boundary": None,
                        "contents": [],
                        "background_exclusions": [],
                        "hidden_extent": "unknown",
                        "questions": [],
                        "error": str(e),
                    }
                results.append(result)
                completed += 1
                if progress_callback:
                    progress_callback(completed, len(candidates))

        results.sort(key=lambda r: r.get("lot_id", ""))
        self._write_batch_cache(cache_path, results)
        return results

    def run_enrichment_appraisal_pipeline(
        self,
        candidates: list[dict],
        decomposition_candidates: Optional[list[dict]] = None,
        standing_rules: Optional[list[StandingRule]] = None,
        appraisal_cache_path: Optional[Path | str] = None,
        decomposition_cache_path: Optional[Path | str] = None,
        force_refresh: bool = False,
        appraisal_workers: int = 4,
        decomposition_workers: int = 4,
        appraisal_progress_callback: Optional[Callable[[int, int], None]] = None,
        decomposition_progress_callback: Optional[Callable[[int, int], None]] = None,
        appraisal_result_callback: Optional[Callable[[dict], None]] = None,
    ) -> tuple[list[dict], list[dict]]:
        """Appraise each lot as soon as that lot's own inputs are ready.

        Container decomposition enriches an appraisal, but one slow container
        must not block ordinary lots or containers that already finished. The
        two stages use separate bounded pools. Returned results and cache files
        remain complete, deterministic batches; only execution is pipelined.
        """
        decomposition_candidates = decomposition_candidates or []
        required_appraisals = {
            row["lot_id"] for row in candidates if row.get("lot_id")
        }
        required_decompositions = {
            row["lot_id"] for row in decomposition_candidates if row.get("lot_id")
        }
        appraisal_is_cached = self.will_use_cache(
            appraisal_cache_path, force_refresh, required_ids=required_appraisals,
        )
        decomposition_is_cached = bool(decomposition_candidates) and self.will_use_cache(
            decomposition_cache_path,
            force_refresh,
            required_ids=required_decompositions,
        )

        if appraisal_is_cached:
            appraisals = json.loads(Path(appraisal_cache_path).read_text())
            if appraisal_result_callback:
                for row in appraisals:
                    appraisal_result_callback(row)
            if not decomposition_candidates:
                return appraisals, []
            if decomposition_is_cached:
                return appraisals, json.loads(Path(decomposition_cache_path).read_text())
            # Decomposition is optional enrichment when a complete appraisal
            # cache already exists, so an offline cache hit remains usable.
            try:
                decompositions = self.run_decomposition_batch(
                    decomposition_candidates,
                    cache_path=decomposition_cache_path,
                    force_refresh=force_refresh,
                    max_workers=decomposition_workers,
                    progress_callback=decomposition_progress_callback,
                )
            except RuntimeError:
                decompositions = []
            return appraisals, decompositions

        if not self.client:
            raise RuntimeError(
                "Vertex AI client not available and no cache covering all "
                f"{len(required_appraisals)} requested lot(s)."
            )

        candidate_by_lot = {row["lot_id"]: row for row in candidates}
        unknown = required_decompositions - set(candidate_by_lot)
        if unknown:
            raise ValueError(
                "decomposition requested for unknown appraisal lot(s): "
                + ", ".join(sorted(unknown))
            )

        if decomposition_is_cached:
            decompositions = json.loads(Path(decomposition_cache_path).read_text())
            decomposition_by_lot = {row.get("lot_id"): row for row in decompositions}
            enriched_candidates = []
            for candidate in candidates:
                enriched = dict(candidate)
                decomposition = decomposition_by_lot.get(candidate["lot_id"])
                if decomposition and decomposition.get("is_container_lot"):
                    enriched["container_decomposition"] = decomposition
                enriched_candidates.append(enriched)
            appraisals = self.run_appraisal_batch(
                enriched_candidates,
                standing_rules=standing_rules,
                cache_path=appraisal_cache_path,
                force_refresh=force_refresh,
                max_workers=appraisal_workers,
                progress_callback=appraisal_progress_callback,
                result_callback=appraisal_result_callback,
            )
            return appraisals, decompositions

        decomposition_by_lot = {
            row["lot_id"]: row for row in decomposition_candidates
        }
        appraisals: list[dict] = []
        decompositions: list[dict] = []
        appraisal_done = 0
        decomposition_done = 0

        def submit_appraisal(executor, candidate, decomposition=None):
            def _run():
                kwargs = {
                    "lot_id": candidate["lot_id"],
                    "caption": candidate.get("caption", ""),
                    "image_bytes": read_local_image(candidate.get("local_path")),
                    "category_hint": candidate.get("category_hint"),
                    "standing_rules": standing_rules,
                }
                if decomposition and decomposition.get("is_container_lot"):
                    kwargs["container_decomposition"] = decomposition
                return self.appraise_lot(**kwargs)

            return executor.submit(_run)

        def submit_decomposition(executor, candidate):
            def _run():
                kwargs = {
                    "lot_id": candidate["lot_id"],
                    "caption": candidate.get("caption", ""),
                    "image_bytes": read_local_image(candidate.get("local_path")),
                    "spatial_context": candidate.get("spatial_context"),
                }
                if candidate.get("spatial_boundary") is not None:
                    kwargs["spatial_boundary"] = candidate["spatial_boundary"]
                if candidate.get("container_type"):
                    kwargs["container_type"] = candidate["container_type"]
                return self.decompose_container(**kwargs)

            return executor.submit(_run)

        with (
            ThreadPoolExecutor(max_workers=appraisal_workers) as appraisal_executor,
            ThreadPoolExecutor(max_workers=decomposition_workers) as decomposition_executor,
        ):
            appraisal_futures = {}
            decomposition_futures = {}

            # No dependency: these appraisals begin immediately.
            for candidate in candidates:
                if candidate["lot_id"] not in decomposition_by_lot:
                    future = submit_appraisal(appraisal_executor, candidate)
                    appraisal_futures[future] = candidate["lot_id"]

            for candidate in decomposition_candidates:
                future = submit_decomposition(decomposition_executor, candidate)
                decomposition_futures[future] = candidate["lot_id"]

            while appraisal_futures or decomposition_futures:
                done, _ = wait(
                    set(appraisal_futures) | set(decomposition_futures),
                    return_when=FIRST_COMPLETED,
                )
                for future in done:
                    if future in decomposition_futures:
                        lot_id = decomposition_futures.pop(future)
                        try:
                            decomposition = future.result()
                        except Exception as exc:
                            decomposition = self._decomposition_error(lot_id, exc)
                        decompositions.append(decomposition)
                        decomposition_done += 1
                        if decomposition_progress_callback:
                            decomposition_progress_callback(
                                decomposition_done, len(decomposition_candidates)
                            )
                        appraisal_future = submit_appraisal(
                            appraisal_executor, candidate_by_lot[lot_id], decomposition,
                        )
                        appraisal_futures[appraisal_future] = lot_id
                    else:
                        lot_id = appraisal_futures.pop(future)
                        try:
                            appraisal = future.result()
                        except Exception as exc:
                            appraisal = self._appraisal_error(lot_id, exc)
                        appraisals.append(appraisal)
                        if appraisal_result_callback:
                            appraisal_result_callback(appraisal)
                        appraisal_done += 1
                        if appraisal_progress_callback:
                            appraisal_progress_callback(appraisal_done, len(candidates))

        appraisals.sort(key=lambda row: row.get("lot_id", ""))
        decompositions.sort(key=lambda row: row.get("lot_id", ""))
        self._write_batch_cache(appraisal_cache_path, appraisals)
        self._write_batch_cache(decomposition_cache_path, decompositions)
        return appraisals, decompositions

    @staticmethod
    def _appraisal_error(lot_id: str, exc: Exception) -> dict:
        return {
            "lot_id": lot_id,
            "identification": f"Lot {lot_id}",
            "maker": None,
            "period": None,
            "marks_observed": [],
            "category": "other",
            "condition_notes": ["Uninspected due to evaluation error"],
            "condition_penalty": 0.0,
            "fit_score": 0.5,
            "confidence": "low",
            "value_magnitude_hint": 0.0,
            "questions": [],
            "is_container": False,
            "contents": [],
            "error": str(exc),
        }

    @staticmethod
    def _decomposition_error(lot_id: str, exc: Exception) -> dict:
        return {
            "lot_id": lot_id,
            "is_container_lot": False,
            "container_type": "none",
            "boundary": None,
            "contents": [],
            "background_exclusions": [],
            "hidden_extent": "unknown",
            "questions": [],
            "error": str(exc),
        }

    @staticmethod
    def _write_batch_cache(cache_path: Optional[Path | str], rows: list[dict]) -> None:
        if not cache_path:
            return
        path = Path(cache_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(rows, indent=2) + "\n"
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent),
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, path)
        except BaseException:
            Path(tmp_name).unlink(missing_ok=True)
            raise

    @staticmethod
    def parse_appraisal_to_domain(
        data: dict,
        category_override: Optional[str] = None,
    ) -> tuple[Appraisal, list[Question]]:
        """Convert a raw Vertex JSON appraisal response into domain dataclasses."""
        if not isinstance(data, dict):
            raise ValueError("appraisal payload must be a dict")
        raw_lot_id = data.get("lot_id")
        lot_id = raw_lot_id if isinstance(raw_lot_id, str) and raw_lot_id else "UNKNOWN"
        category = category_override or data.get("category") or "other"
        if not isinstance(category, str):
            raise ValueError("category must be a string")
        raw_ident = data.get("identification")
        identification = "" if raw_ident is None else str(raw_ident)
        raw_conf = data.get("confidence")
        conf_str = str("medium" if raw_conf is None else raw_conf).lower()

        try:
            confidence = Confidence(conf_str)
        except ValueError:
            confidence = Confidence.MEDIUM

        raw_val = data.get("value_magnitude_hint")
        if isinstance(raw_val, bool):
            raise ValueError("value_magnitude_hint must be numeric")
        est_val = 0.0 if raw_val is None else float(raw_val)
        raw_penalty = data.get("condition_penalty")
        penalty_val = 0.0 if raw_penalty is None else raw_penalty

        appraisal = Appraisal(
            lot_id=lot_id,
            category=category,
            identification=identification,
            attributes={
                "maker": data.get("maker") or "Unknown",
                "period": data.get("period") or "Unknown",
                "condition_penalty": str(penalty_val),
            },
            confidence=confidence,
            est_value_hint=est_val,
        )

        questions = []
        raw_questions = data.get("questions")
        if raw_questions is None:
            raw_questions = []
        elif not isinstance(raw_questions, list):
            raise ValueError("questions must be a list")
        for q_data in raw_questions:
            if not isinstance(q_data, dict):
                raise ValueError("question entry must be a dict")
            raw_kind = q_data.get("kind")
            try:
                kind = QuestionKind(str("mark" if raw_kind is None else raw_kind).lower())
            except ValueError:
                kind = QuestionKind.MARK

            raw_gap = q_data.get("confidence_gap")
            if isinstance(raw_gap, bool):
                raise ValueError("confidence_gap must be numeric")
            gap = 0.5 if raw_gap is None else float(raw_gap)

            raw_prompt = q_data.get("prompt")
            prompt = "" if raw_prompt is None else str(raw_prompt)

            questions.append(
                Question(
                    kind=kind,
                    category=category,
                    prompt=prompt,
                    lot_ids=(lot_id,),
                    value_at_stake=est_val,
                    confidence_gap=gap,
                    wants_photo=bool(q_data.get("wants_photo", False)),
                )
            )

        return appraisal, questions
