"""Aug-22 historical fixtures, operator rules/rulings, and pure lot assembly."""

from __future__ import annotations

import json
import math
from dataclasses import replace
from pathlib import Path
from typing import Callable, Mapping

from src.appraisal import (
    Confidence as AppConfidence,
    LotRuling,
    Question,
    QuestionKind,
)
from src.appraiser import AppraisalEngine
from src.appraiser.containers import visible_contents
from src.appraiser.grounded_batch import grounded_reference_comps
from src.assemble import AppraisedPhoto, assemble_lots
from src.bidmath import (
    BID_INCREMENT,
    BidMechanic,
    CompEstimate,
    Confidence as BidConfidence,
    all_in_cost,
    elect,
    mechanic_from_ruling,
    snap_to_increment,
)
from src.intake.embed import load_reshoot_edges, sha256_file
from src.intake.manifest import LotGroup, TriagedPhoto
from src.intake.puzzle import as_lot_groups, puzzle_loop, walk_proposal_edges
from src.intake.spatial import seats_from_groups
from src.memory.store import seed_rules


# Reference valuation comps for approved candidate categories (matching shop pricing bands)
REFERENCE_COMPS = {
    "BT-001": {"low": 250.0, "high": 320.0, "sources": 4, "conf": BidConfidence.HIGH, "cat": "vintage cards", "desc": "Vintage Topps Baseball Cards (1959-69 Golden Era Stars)"},
    "BT-041": {"low": 100.0, "high": 130.0, "sources": 3, "conf": BidConfidence.HIGH, "cat": "phonograph / records", "desc": "Edison rolls (11-12 canisters + bare roll)"},
    "BT-002": {"low": 65.0, "high": 75.0, "sources": 3, "conf": BidConfidence.HIGH, "cat": "jewelry", "desc": "Estate Costume Jewelry (Tray 12/14/16: 50-70 pcs)"},
    "BT-087": {"low": 65.0, "high": 75.0, "sources": 3, "conf": BidConfidence.HIGH, "cat": "jewelry", "desc": "costume jewelry (Tray Lot 2)"},
    "BT-181": {"low": 65.0, "high": 75.0, "sources": 3, "conf": BidConfidence.HIGH, "cat": "jewelry", "desc": "estate costume jewelry (Tray Lot 3)"},
    "BT-050": {"low": 65.0, "high": 75.0, "sources": 3, "conf": BidConfidence.HIGH, "cat": "vintage toys", "desc": "Lionel building set"},
    "BT-021": {"low": 52.0, "high": 62.0, "sources": 2, "conf": BidConfidence.HIGH, "cat": "vintage electronics", "desc": "princess phone"},
    "BT-048": {"low": 52.0, "high": 62.0, "sources": 2, "conf": BidConfidence.HIGH, "cat": "vintage smalls", "desc": "ET nightlight"},
    "BT-235": {"low": 38.0, "high": 48.0, "sources": 2, "conf": BidConfidence.HIGH, "cat": "advertising / bottles", "desc": "Century Progress bottle"},
    "BT-016": {"low": 38.0, "high": 48.0, "sources": 2, "conf": BidConfidence.HIGH, "cat": "vintage cards", "desc": "trading cards"},
    "BT-030": {"low": 38.0, "high": 48.0, "sources": 2, "conf": BidConfidence.HIGH, "cat": "vintage cards", "desc": "non-sport trading cards"},
    "BT-066": {"low": 26.0, "high": 32.0, "sources": 2, "conf": BidConfidence.HIGH, "cat": "vintage toys", "desc": "hand held video games (5 Radica/LCD units)"},
}

# Decisions the owner made in the 2026-08-20 collaborative chat, kept next to the
# comps they apply to. These are answers, not appraisals.
#
# The record is partial and says so. He remembers trimming the card lots to the
# best one and capping the jewellery at $25; the rest of that conversation is not
# recoverable. Anything not recorded here follows the appraiser, which is the
# honest default — a decision nobody can produce is not a decision.
#
# The appraiser scores a lot on how well it fits the eight categories it was told
# the shop buys. It scored the bulk costume jewelry and the junk-wax card box at
# 0.20 and asked whether the shop wanted them at all — a fair question, and one
# the owner answered: he takes them for the storefront. `fit` carries his answer,
# `why` carries the reason the fit score could not see.
#
# Recorded here rather than written over the appraisal, so the console can show
# both what the model concluded and what the owner decided.
OPERATOR_APPROVED = {
    # fit: what the owner decided about category fit. None means he declined the
    #      lot outright, and the sheet must not bid it.
    # cap: a max bid he set. In absentee proxy bidding a max is a ceiling you
    #      only reach if someone pushes you there, so it is what he is willing
    #      to go to, not what he expects to pay. A condition penalty must not
    #      walk it down — bidding under a defensive cap loses the lot to the
    #      next bidder, which is the outcome the cap existed to prevent.
    "BT-001": {"fit": 0.90, "cap": 100.00,
               "why": "collab: top of the three card lots, $100 cap agreed"},
    "BT-016": {"fit": None,
               "why": "collab: 'give me the top 1 of the three card lots' — BT-001 took it"},
    "BT-030": {"fit": None,
               "why": "collab: 'give me the top 1 of the three card lots' — BT-001 took it"},

    "BT-002": {"fit": 0.90, "cap": 25.00,
               "why": "collab: buys bulk estate costume jewelry, max bid $25",
               # The auctioneer's own ruling on the lot_grouping question the
               # appraiser raised: "Is the auction bid for a single tray (12, 14
               # or 16) or for all trays shown together?" Bill Theesfield by
               # email 2026-08-21: "Yes, that is a x3 bid." Recorded as words so
               # the sheet derives the money from the ruling rather than someone
               # retyping $75 into an email under the cutoff.
               # ruling_kind added 2026-08-29 so the queue auto-answers the
               # re-surfaced grouping question with the auctioneer's own
               # recorded ruling; the mechanic parse path is unchanged
               # (kindless and lot_grouping consume identically).
               "ruling": "take all three trays at x3",
               "ruling_kind": "lot_grouping"},
    # REVISED DOWN 2026-08-21. The absentee sheet that actually went to Blue
    # Toad reads "START $5.00   MAX $15.00   (revised down from $25.00)". This
    # table still said $25.00, and apply_operator_cap sets max_bid to the cap
    # unconditionally by design — it is not a ceiling that clamps down — so the
    # bid went out $10 ABOVE what the operator authorised, on his own cash.
    # Substituting 15.00 reproduces the sent sheet's footer exactly:
    # $275.00 committed / $316.25 all-in.
    "BT-087": {"fit": 0.90, "cap": 15.00,
               "why": "collab: bulk estate costume jewelry; revised down to $15 "
                      "on the sent 2026-08-21 sheet",
               # Delegated scope review 2026-08-29 (photo-grounded): the clear
               # tub with bagged and loose pieces; the sent line bid the tote.
               # NOTE: this string happens to parse as STRAIGHT ('one bulk
               # lot') — the scope kind keeps it out of the mechanics parser,
               # and the latent parse matches the lot's actual mechanic anyway.
               "ruling_kind": "scope",
               "ruling": "Scope: the clear plastic tub and all bagged and "
                         "loose jewelry contents inside — the tote and its "
                         "contents sell as one bulk lot."},

    # Operator-delegated E1 review, relayed by the captain lane 2026-08-29 and
    # confirmed by the operator in-session; both verdicts photo-grounded
    # (images read directly). `ruling_kind` names the question kind the ruling
    # answers, so the queue auto-answers it at reseal; only a lot_grouping
    # ruling is parsed into bid mechanics — scope answers never touch money.
    "BT-165": {"ruling_kind": "lot_grouping",
               "ruling": "Buyer's choice shelf lot — sold by the piece; "
                         "house default: take 1 unit max.",
               "why": "delegated review: dense shelf of individual bobbleheads; "
                      "the sent-email custom caps buyer's-choice shelf lots at "
                      "1 unit. No counted units exist in any artifact, and "
                      "per-unit over an unknown count is unpriceable by "
                      "doctrine — the lot drops from the sheet rather than "
                      "bid on an invented count (operator-accepted outcome)."},
    "BT-385": {"ruling_kind": "scope",
               "ruling": "Scope: the case as shown; contents unverified — "
                         "value the case alone, any cars inside are unpriced "
                         "upside.",
               "why": "delegated review: the Gear Box case is closed and "
                      "latched in the photo; container doctrine already prices "
                      "the case alone (is_container, no confirmed contents). "
                      "Money-neutral — records the answer so the question "
                      "stops blocking."},
    # DUPLICATE of BT-002, confirmed three independent ways on 2026-08-21:
    #  - visual: seq 181 is a close-up of trays 12 and 14 from seq 2. The gold
    #    flat-link mesh necklace, the cream oval-bead strand, the coin-charm
    #    bracelet with the starfish, the blue lapis-glass pendant and the green
    #    enamel Christmas tree brooch are the same objects on the same velvet
    #    tray on the same concrete floor; tray 14's bead necklaces sit at 181's
    #    right margin.
    #  - gemini-embedding-2 ranks seq 2 as seq 181's #1 neighbour, cos 0.906,
    #    where dHash ranks it #94 — adjacency-based grouping cannot see it
    #    because the auctioneer returned to the table 179 frames later.
    #  - the revised absentee sheet that actually went to Blue Toad drops it.
    # BT-002 already commits all three trays at x3, so bidding this too buys the
    # same trays twice. Declined rather than deleted, so the reason survives.
    "BT-181": {"fit": None,
               "why": "duplicate of BT-002 (close-up of trays 12/14) — "
                      "BT-002 takes all three at x3"},

    # Delegated scope reviews 2026-08-29 (captain relay, photo-grounded,
    # anchored in the sent sheet's own bid lines). Both confirm the existing
    # straight scopes — no mechanic or money change; ruling_kind=scope keeps
    # them out of the mechanics parser at every consumption site.
    "BT-021": {"fit": 0.90,
               "why": "collab: vintage telephones sell in store",
               "ruling_kind": "scope",
               "ruling": "Scope: the Princess phone and its original printed "
                         "box only; the neighboring jersey and binder are "
                         "separate lots, not included."},
    "BT-041": {"fit": 0.90,
               "why": "collab: Edison cylinders are an alpha pick this cycle",
               "ruling_kind": "scope",
               "ruling": "Scope: the Edison cylinder records and their "
                         "cardboard containers on the tray only — "
                         "approximately a dozen canisters plus the bare "
                         "roll; the clock and bobbleheads behind are "
                         "separate lots."},
    "BT-048": {"fit": 0.90, "why": "collab: licensed 80s character pieces move fast"},
    "BT-050": {"fit": 0.90, "why": "collab: Lionel set approved"},
    "BT-066": {"fit": 0.90, "why": "collab: handheld electronic games approved"},
    "BT-235": {"fit": 0.90, "why": "collab: Century of Progress bottle approved"},
}

DEFAULT_STANDING_RULES = list(seed_rules())

AUG22_DOMAIN_QUESTIONS = (
    Question(
        kind=QuestionKind.POLICY,
        category="sports memorabilia",
        prompt=("Uncertified Autographs (Jordan Hat BT-006, DiMaggio Hat BT-010): "
                "No visible PSA/JSA certificate in photos. Bid speculative raw "
                "floor or skip?"),
        lot_ids=("BT-006", "BT-010"),
        value_at_stake=800.0,
        confidence_gap=0.5,
    ),
    Question(
        kind=QuestionKind.APPETITE,
        category="dinnerware / pottery",
        prompt=("Under-Table Box Runs (Poppy Trail BT-073): Blue Toad convention "
                "check — assume all 10 under-table boxes sell together as ONE "
                "bulk estate lot, or skip?"),
        lot_ids=("BT-073", "BT-075", "BT-078", "BT-080"),
        value_at_stake=200.0,
        confidence_gap=0.3,
    ),
    Question(
        kind=QuestionKind.APPETITE,
        category="vintage tools",
        prompt=("Vintage Tool Sourcing (Toolbox BT-083, Wrenches BT-086): "
                "Store inventory status?"),
        lot_ids=("BT-083", "BT-086"),
        value_at_stake=150.0,
        confidence_gap=0.3,
    ),
)

BT_235_QUESTION = Question(
    kind=QuestionKind.APPETITE,
    category="advertising / bottles",
    prompt=(
        "Century Progress bottle (BT-235) and similar advertising glass: "
        "keep buying for the storefront?"
    ),
    lot_ids=("BT-235",),
    value_at_stake=48.0,
    confidence_gap=0.3,
    wants_photo=False,
)

AUG22_CONSOLE_QUESTIONS = (*AUG22_DOMAIN_QUESTIONS, BT_235_QUESTION)


def trusted_lot_flags(
    verdict, caption: str, previous_captioned: bool, index: int,
) -> tuple[bool, bool]:
    """
    (is_lot, same_lot_as_previous) — how far Stage 1 is believed about boundaries.

    Triage is a cheap model looking at one photograph. It is good at "is this
    worth a slow look" and unreliable about where one lot ends and the next
    begins. On the first live corpus run it marked BT-181 — captioned "estate
    costume jewelry" by the house — as another angle of the necklaces two photos
    earlier. It was merged away, stopped being a lot, and a bid the owner had
    capped at $25 left the sheet without anything erroring.

    So a caption the auctioneer wrote outranks a merge the model guessed. This
    gallery publishes no lot numbers, which makes the caption the only boundary
    signal there is. Overriding a merge is not overriding everything: a triage
    verdict that says these are separate is left alone.

    With no verdict at all, the caption heuristic stands — an uncaptioned photo
    following a captioned one is another angle of it.
    """
    if verdict is None:
        is_extra_angle = (not caption.strip()) and index > 0 and previous_captioned
        return (not is_extra_angle), is_extra_angle

    is_lot = bool(verdict.get("is_lot", True))
    same = bool(verdict.get("same_lot_as_previous", False))
    if same and caption.strip():
        same = False
    return is_lot, same


def operator_lot_rulings(
    operator_approved: Mapping | None = None,
) -> tuple[LotRuling, ...]:
    """LotRulings derived from approvals entries that name their question kind.

    An entry carrying `ruling` + `ruling_kind` is an operator answer to a
    specific emitted question; the queue auto-answers the match at reseal so
    an answered question never blocks release. Legacy entries with a bare
    `ruling` (BT-002) are left alone — their consumption path predates the
    kind field and changing it would re-litigate settled money."""
    approvals = OPERATOR_APPROVED if operator_approved is None else operator_approved
    return tuple(
        LotRuling(
            kind=QuestionKind(entry["ruling_kind"]),
            answer=str(entry["ruling"]),
            learned_cycle="operator-approved",
            lot_ids=(lot_id,),
        )
        for lot_id, entry in (approvals or {}).items()
        if entry.get("ruling") and entry.get("ruling_kind")
    )


def operator_lot_inputs(
    lot_id: str, raw_appraisal: dict, operator_approved: dict | None = None,
) -> tuple[float, float]:
    """
    (fit_score, condition_penalty) for a candidate lot.

    The owner's decision carries the fit — he knows things a category-fit score
    cannot, and a lot he declined comes back at 0.0 so the allocator skips it.
    The appraiser's condition reading is carried through untouched: nothing in
    the collaborative review was about visible damage.

    One function because the console and the pipeline used to build these
    separately, and a decision applied in one was invisible in the other.
    """
    decisions = OPERATOR_APPROVED if operator_approved is None else operator_approved
    decision = decisions.get(lot_id, {})
    if "fit" in decision:
        raw_fit = decision["fit"]
        if isinstance(raw_fit, bool):
            raise ValueError("fit must be numeric or None")
        fit = 0.0 if raw_fit is None else float(raw_fit)
    else:
        raw_fit = raw_appraisal.get("fit_score")
        if isinstance(raw_fit, bool):
            raise ValueError("fit_score must be numeric or None")
        fit = 0.5 if raw_fit is None else float(raw_fit)
    raw_penalty = raw_appraisal.get("condition_penalty")
    if isinstance(raw_penalty, bool):
        raise ValueError("condition_penalty must be numeric or None")
    penalty = 0.0 if raw_penalty is None else float(raw_penalty)
    return fit, penalty


def apply_operator_fit(lot):
    """Owner fit is keyed by the surviving lot_id, after reshoot merge.

    Stamping fit=None onto a member photo before merge lets a high-confidence
    close-up (BT-181) zero the surviving lot (BT-002). Apply after union.
    """
    lot_id = lot.lot_id.removeprefix("seq:")
    if lot_id != lot.lot_id:
        lot = replace(lot, lot_id=lot_id)
    fit, _ = operator_lot_inputs(lot_id, {
        "fit_score": lot.fit_score,
        "condition_penalty": lot.condition_penalty,
    })
    if fit == lot.fit_score:
        return lot
    return replace(lot, fit_score=fit)


def apply_operator_cap(decision, operator_approved: dict | None = None):
    """
    Use the max bid the owner set, where he set one.

    His number stands in both directions. "$100 defensive cap" on the Topps run
    means go to $100 rather than lose it; "move max bid down to 25" on the
    jewellery means 25. Treating either as a ceiling over a computed figure
    quietly bids less than he authorised, and in a proxy auction bidding less
    than your ceiling is how you lose the lot for five dollars.
    """
    decisions = OPERATOR_APPROVED if operator_approved is None else operator_approved
    approval = decisions.get(decision.lot_id)
    if approval is None:
        return decision
    # Any lot the owner ruled on is his decision, cap or no cap — mark it so
    # allocation seats it before the machine's own picks in the same band.
    decision = replace(decision, operator_kept=True)
    cap = approval.get("cap")
    if cap is None:
        return decision
    if isinstance(cap, bool):
        raise ValueError(f"{decision.lot_id}: operator cap must be a finite number")
    try:
        numeric_cap = float(cap)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{decision.lot_id}: operator cap must be a finite number") from exc
    if not math.isfinite(numeric_cap):
        raise ValueError(f"{decision.lot_id}: operator cap must be a finite number")
    snapped = snap_to_increment(numeric_cap)
    if snapped < BID_INCREMENT:
        raise ValueError(
            f"{decision.lot_id}: operator cap must be at least ${BID_INCREMENT:.2f}"
        )
    if decision.max_bid is None:
        return decision
    expected_all_in = all_in_cost(snapped)
    if decision.max_bid == snapped and decision.all_in == expected_all_in:
        return decision
    return replace(
        decision,
        max_bid=snapped,
        all_in=expected_all_in,
    )


def photo_from_raw(raw_app: dict | None = None, **base) -> AppraisedPhoto:
    """Map a cached appraisal dict onto AppraisedPhoto, including container fields."""
    raw = raw_app or {}
    if "is_container" not in base:
        base["is_container"] = bool(raw.get("is_container", False))
    if "contents" not in base:
        base["contents"] = tuple(raw.get("contents") or ())
    elif not isinstance(base["contents"], tuple):
        base["contents"] = tuple(base["contents"] or ())
    return AppraisedPhoto(**base)


def apply_lot_rulings(lots, rulings=(), operator_approved=None):
    """Apply exact-object grouping rulings before any money is priced.

    A durable answer wins over the historic Aug-22 fixture. Scope answers are
    retained by memory but do not pretend to be mechanic instructions; only a
    LOT_GROUPING ruling is parsed into unit exposure here.
    """
    approvals = OPERATOR_APPROVED if operator_approved is None else operator_approved
    grouping_answers: dict[str, set[str]] = {}
    for ruling in rulings:
        if ruling.kind is not QuestionKind.LOT_GROUPING:
            continue
        for lot_id in ruling.lot_ids:
            grouping_answers.setdefault(lot_id, set()).add(ruling.answer)

    ruled = []
    for lot in lots:
        answers = grouping_answers.get(lot.lot_id, set())
        if len(answers) > 1:
            # Conflicting authorities must refuse rather than win by iteration
            # order. mechanic_from_ruling intentionally returns UNKNOWN here.
            answer = "conflicting grouping rulings"
        elif answers:
            answer = next(iter(answers))
        else:
            # Only a lot_grouping ruling (or a legacy kindless one, BT-002)
            # carries bid mechanics; a scope answer records itself in the
            # queue and must never be parsed into unit exposure.
            entry = approvals.get(lot.lot_id, {})
            answer = (
                entry.get("ruling")
                if entry.get("ruling_kind") in (None, "lot_grouping") else None
            )
        if answer:
            mechanic, units, wanted = mechanic_from_ruling(answer)
            lot = replace(
                lot,
                mechanic=mechanic,
                unit_count=units,
                units_wanted=None,
            )
            if wanted is not None and mechanic is not BidMechanic.UNKNOWN:
                lot = elect(lot, wanted)
        ruled.append(lot)
    return ruled


REPO_ROOT = Path(__file__).resolve().parents[2]


def _aug22_file(name: str) -> Path:
    for base in (
        Path("data/aug22_gallery_4160518"),
        REPO_ROOT / "data/aug22_gallery_4160518",
        Path("/app/data/aug22_gallery_4160518"),
    ):
        candidate = base / name
        if candidate.exists():
            return candidate
    return Path("data/aug22_gallery_4160518") / name


def load_aug22_lots(
    *,
    sheet: str = "full",
    walk_approved=frozenset(),
    walk_rejected=frozenset(),
    rulings=(),
    apply_lot_rulings_fn: Callable | None = None,
    load_reshoot_edges_fn: Callable = load_reshoot_edges,
):
    """Assemble historical August lots from cached gallery/appraisal/grounded state."""
    if sheet not in {"full", "sent"}:
        raise ValueError(f"unknown August fixture sheet: {sheet}")

    manifest_path = _aug22_file("manifest.json")
    triage_cache_path = _aug22_file("triage_results.json")
    appraisal_cache_path = _aug22_file("appraisal_results.json")
    grounded_cache_path = _aug22_file("grounded_prices.json")
    embed_cache_path = _aug22_file("embeddings.json")

    grounded_rows = []
    if grounded_cache_path.exists():
        try:
            grounded_rows = json.loads(grounded_cache_path.read_text())
        except Exception as exc:
            print(f"[!] Warning: Could not parse grounded pricing cache: {exc}")
    grounded_by_lot = {row.get("lot_id"): row for row in grounded_rows}

    cycle_comps = dict(REFERENCE_COMPS)
    if sheet == "full":
        cycle_comps = {
            **grounded_reference_comps(grounded_rows),
            **cycle_comps,
        }

    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text())
        photos = manifest["photos"]
    else:
        photos = []

    appraisals_by_lot = {}
    emitted_questions = []
    if appraisal_cache_path.exists():
        try:
            cached_data = json.loads(appraisal_cache_path.read_text())
            for raw in cached_data:
                lot_id = raw.get("lot_id")
                cat_hint = cycle_comps.get(lot_id, {}).get("cat")
                app_obj, qs = AppraisalEngine.parse_appraisal_to_domain(
                    raw, category_override=cat_hint,
                )
                appraisals_by_lot[app_obj.lot_id] = (app_obj, raw)
                emitted_questions.extend(qs)
        except Exception as exc:
            print(f"[!] Warning: Could not parse appraisal cache: {exc}")

    triage_by_photo = {}
    if triage_cache_path.exists():
        try:
            cached_triage = json.loads(triage_cache_path.read_text())
            for item in cached_triage:
                triage_by_photo[item.get("photo_id")] = item
        except Exception as exc:
            print(f"[!] Warning: Could not parse triage cache: {exc}")

    appraised_photos = []
    for i, p in enumerate(photos):
        seq_num = p.get("sequence", i + 1)
        lot_tag = f"BT-{seq_num:03d}"
        pid = p.get("photo_id", f"fp_{seq_num:03d}")
        cap = p.get("caption", "")

        is_lot, same_lot = trusted_lot_flags(
            triage_by_photo.get(pid),
            caption=cap,
            previous_captioned=bool(i > 0 and photos[i - 1]["has_caption"]),
            index=i,
        )

        app_pair = appraisals_by_lot.get(lot_tag)
        raw_app = app_pair[1] if app_pair else {}
        if lot_tag in cycle_comps:
            comp_info = cycle_comps[lot_tag]
            ident = raw_app.get("identification") or comp_info["desc"]
            cat = comp_info["cat"]
            raw_fit = raw_app.get("fit_score")
            fit = 0.50 if raw_fit is None else float(raw_fit)
            raw_penalty = raw_app.get("condition_penalty")
            penalty = 0.0 if raw_penalty is None else float(raw_penalty)
            conf_str = str(raw_app.get("confidence") or "low").lower()
            conf = (
                AppConfidence(conf_str)
                if conf_str in AppConfidence._value2member_map_ else AppConfidence.LOW
            )
        elif app_pair:
            ident = raw_app.get("identification") or cap
            cat = raw_app.get("category") or "general estate"
            raw_fit = raw_app.get("fit_score")
            fit = 0.50 if raw_fit is None else float(raw_fit)
            raw_penalty = raw_app.get("condition_penalty")
            penalty = 0.0 if raw_penalty is None else float(raw_penalty)
            conf_str = str(raw_app.get("confidence") or "low").lower()
            conf = (
                AppConfidence(conf_str)
                if conf_str in AppConfidence._value2member_map_ else AppConfidence.LOW
            )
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

    photo_by_seq = {p["sequence"]: f"BT-{p['sequence']:03d}" for p in photos}
    gallery_ids = {str(p["photo_id"]): f"BT-{p['sequence']:03d}" for p in photos}
    sequences = {f"BT-{p['sequence']:03d}": p["sequence"] for p in photos}
    try:
        source_manifest = embed_cache_path.with_name("manifest.json")
        edges = load_reshoot_edges_fn(
            embed_cache_path, photo_by_seq, sequences, gallery_ids=gallery_ids,
            expected_manifest_sha256=(
                sha256_file(source_manifest) if source_manifest.is_file() else "missing"
            ),
        )
    except Exception as exc:
        print(f"[!] Warning: Could not parse embedding cache: {exc}")
        edges = set()

    if sheet != "sent":
        edges = (set(edges) | set(walk_approved)) - set(walk_rejected)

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
    by_id = {p.photo_id: p for p in appraised_photos}

    def identify(pids):
        return {
            pid: (
                (by_id[pid].identification or by_id[pid].caption, by_id[pid].category)
                if pid in by_id else ("", "unsorted")
            )
            for pid in pids
        }

    walk_edges = walk_proposal_edges(triaged_photos)
    if sheet != "sent":
        walk_edges -= set(walk_rejected)
    proposal = walk_edges | {
        frozenset(e) if not isinstance(e, frozenset) else e for e in edges
    }
    clusters = puzzle_loop(
        triaged_photos,
        proposal_edges=proposal,
        identify=identify,
    )
    groups = as_lot_groups(clusters)
    assembled_raw = assemble_lots(appraised_photos, comps=comps, groups=groups)
    lots = [apply_operator_fit(lot) for lot in assembled_raw]
    seats = seats_from_groups(
        [LotGroup(lot_key=g.lot_key.removeprefix("seq:"), photo_ids=g.photo_ids)
         for g in groups],
        sequences,
    )

    captions_map = {lot.lot_id: lot.caption for lot in lots}

    ruling_fn = apply_lot_rulings if apply_lot_rulings_fn is None else apply_lot_rulings_fn
    lots = (
        ruling_fn(lots, rulings=(), operator_approved=OPERATOR_APPROVED)
        if sheet == "sent"
        else ruling_fn(lots, rulings=rulings, operator_approved=OPERATOR_APPROVED)
    )
    return photos, seats, lots, captions_map, grounded_by_lot, emitted_questions
