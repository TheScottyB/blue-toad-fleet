"""Standing-rule persistence. Unit tests use memory and a JSON file."""

from __future__ import annotations

import json
import math
import os
import tempfile
import threading
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol

from src.appraisal import LotRuling, QuestionKind, StandingRule
from src.memory.ids import make_rule_id, make_ruling_id


class MemoryConflict(Exception):
    """Optimistic-concurrency failure on a standing rule."""


@dataclass
class StandingRuleRecord:
    shop_id: str
    kind: QuestionKind | str
    category: str
    answer: str
    learned_cycle: str
    source_question_id: str
    active: bool = True
    revision: int = 1
    review_after: str | None = None
    actor: str = "operator"

    def __post_init__(self):
        if isinstance(self.kind, str):
            self.kind = QuestionKind(self.kind)

    @property
    def rule_id(self) -> str:
        return make_rule_id(self.shop_id, self.kind.value, self.category)

    def to_standing_rule(self) -> StandingRule:
        return StandingRule(
            kind=self.kind,
            category=self.category,
            answer=self.answer,
            learned_cycle=self.learned_cycle,
        )

    def as_dict(self) -> dict:
        data = asdict(self)
        data["kind"] = self.kind.value
        data["rule_id"] = self.rule_id
        return data

    @classmethod
    def from_dict(cls, raw: dict) -> "StandingRuleRecord":
        if not isinstance(raw, dict):
            raise ValueError("standing rule must be a JSON object")
        for field_name in ("shop_id", "category", "answer", "learned_cycle"):
            if not isinstance(raw[field_name], str) or not raw[field_name].strip():
                raise ValueError(f"{field_name} must be a non-empty string")
        raw_sqid = raw.get("source_question_id")
        if raw_sqid is None:
            source_question_id = ""
        elif isinstance(raw_sqid, str):
            source_question_id = raw_sqid
        else:
            raise ValueError("source_question_id must be a string")
        raw_rev = raw.get("revision")
        if raw_rev is None:
            revision = 1
        elif isinstance(raw_rev, bool) or not isinstance(raw_rev, int):
            raise ValueError("revision must be an integer")
        else:
            revision = raw_rev
        raw_review_after = raw.get("review_after")
        if raw_review_after is not None and not isinstance(raw_review_after, str):
            raise ValueError("review_after must be a string")
        raw_actor = raw.get("actor")
        if raw_actor is None or raw_actor == "":
            actor = "operator"
        elif isinstance(raw_actor, str):
            actor = raw_actor
        else:
            raise ValueError("actor must be a string")
        raw_active = raw.get("active", True)
        if not isinstance(raw_active, bool):
            raise ValueError("active must be a boolean")
        return cls(
            shop_id=raw["shop_id"],
            kind=raw["kind"],
            category=raw["category"],
            answer=raw["answer"],
            learned_cycle=raw["learned_cycle"],
            source_question_id=source_question_id,
            active=raw_active,
            revision=revision,
            review_after=raw_review_after,
            actor=actor,
        )


@dataclass
class LotRulingRecord:
    shop_id: str
    cycle_id: str
    kind: QuestionKind | str
    lot_ids: tuple[str, ...]
    answer: str
    source_question_id: str
    cluster_id: str | None = None
    active: bool = True
    revision: int = 1
    actor: str = "operator"

    def __post_init__(self):
        if isinstance(self.kind, str):
            self.kind = QuestionKind(self.kind)
        self.lot_ids = tuple(self.lot_ids)
        # Reuse the domain validation so persistence cannot create a broader
        # authority than the application understands.
        LotRuling(
            kind=self.kind,
            answer=self.answer,
            learned_cycle=self.cycle_id,
            lot_ids=self.lot_ids,
            cluster_id=self.cluster_id,
        )

    @property
    def ruling_id(self) -> str:
        return make_ruling_id(
            self.shop_id,
            self.cycle_id,
            self.kind.value,
            self.lot_ids,
            self.cluster_id,
        )

    def to_lot_ruling(self) -> LotRuling:
        return LotRuling(
            kind=self.kind,
            answer=self.answer,
            learned_cycle=self.cycle_id,
            lot_ids=self.lot_ids,
            cluster_id=self.cluster_id,
        )

    def as_dict(self) -> dict:
        data = asdict(self)
        data["kind"] = self.kind.value
        data["lot_ids"] = list(self.lot_ids)
        data["ruling_id"] = self.ruling_id
        return data

    @classmethod
    def from_dict(cls, raw: dict) -> "LotRulingRecord":
        if not isinstance(raw, dict):
            raise ValueError("lot ruling must be a JSON object")
        for field_name in ("shop_id", "cycle_id", "answer"):
            if not isinstance(raw[field_name], str) or not raw[field_name].strip():
                raise ValueError(f"{field_name} must be a non-empty string")
        raw_lot_ids = raw.get("lot_ids")
        if raw_lot_ids is None:
            lot_ids: tuple[str, ...] = ()
        elif isinstance(raw_lot_ids, (list, tuple)):
            for item in raw_lot_ids:
                if not isinstance(item, str):
                    raise ValueError("lot_ids entries must be strings")
            lot_ids = tuple(raw_lot_ids)
        else:
            raise ValueError("lot_ids must be a list of strings")
        raw_sqid = raw.get("source_question_id")
        if raw_sqid is None:
            source_question_id = ""
        elif isinstance(raw_sqid, str):
            source_question_id = raw_sqid
        else:
            raise ValueError("source_question_id must be a string")
        raw_cluster = raw.get("cluster_id")
        if raw_cluster is not None and not isinstance(raw_cluster, str):
            raise ValueError("cluster_id must be a string")
        raw_active = raw.get("active", True)
        if not isinstance(raw_active, bool):
            raise ValueError("active must be a boolean")
        raw_rev = raw.get("revision")
        if raw_rev is None:
            revision = 1
        elif isinstance(raw_rev, bool) or not isinstance(raw_rev, int):
            raise ValueError("revision must be an integer")
        else:
            revision = raw_rev
        raw_actor = raw.get("actor")
        if raw_actor is None or raw_actor == "":
            actor = "operator"
        elif isinstance(raw_actor, str):
            actor = raw_actor
        else:
            raise ValueError("actor must be a string")
        return cls(
            shop_id=raw["shop_id"],
            cycle_id=raw["cycle_id"],
            kind=raw["kind"],
            lot_ids=lot_ids,
            answer=raw["answer"],
            source_question_id=source_question_id,
            cluster_id=raw_cluster,
            active=raw_active,
            revision=revision,
            actor=actor,
        )

class RuleStore(Protocol):
    backend_name: str
    durable: bool

    def active_rules(self, shop_id: str) -> list[StandingRule]: ...
    def put(
        self, rule: StandingRuleRecord, expected_revision: int | None = None,
    ) -> StandingRuleRecord: ...
    def history(self, shop_id: str, rule_key: str) -> list[dict]: ...
    def rule_revision(self, shop_id: str, rule_id: str) -> int: ...
    def active_rulings(self, shop_id: str, cycle_id: str) -> list[LotRuling]: ...
    def put_ruling(
        self, ruling: LotRulingRecord, expected_revision: int | None = None,
    ) -> LotRulingRecord: ...
    def ruling_history(self, shop_id: str, ruling_id: str) -> list[dict]: ...
    def ruling_revision(self, shop_id: str, ruling_id: str) -> int: ...
    def desk_state(self, shop_id: str, cycle_id: str) -> "DeskStateRecord": ...
    def put_desk_state(
        self, state: "DeskStateRecord", expected_revision: int | None = None,
    ) -> "DeskStateRecord": ...


@dataclass
class DeskStateRecord:
    """Durable operator envelope & walk-grouping edits for one shop/cycle."""

    shop_id: str
    cycle_id: str
    declined: frozenset[str] = frozenset()
    human_caps: dict[str, float] = field(default_factory=dict)
    walk_approved: frozenset[frozenset[str]] = frozenset()
    walk_rejected: frozenset[frozenset[str]] = frozenset()
    revision: int = 0
    actor: str = "operator"

    def __post_init__(self) -> None:
        self.declined = frozenset(str(x) for x in (self.declined or ()) if x)
        clean_caps: dict[str, float] = {}
        for k, v in (self.human_caps or {}).items():
            if isinstance(v, bool):
                raise ValueError("human_caps values must be finite numbers")
            fv = float(v)
            if not math.isfinite(fv) or fv <= 0:
                raise ValueError("human_caps values must be positive finite numbers")
            clean_caps[str(k)] = fv
        self.human_caps = clean_caps
        self.walk_approved = frozenset(
            frozenset(str(x) for x in pair if x)
            for pair in (self.walk_approved or ())
            if len(pair) == 2
        )
        self.walk_rejected = frozenset(
            frozenset(str(x) for x in pair if x)
            for pair in (self.walk_rejected or ())
            if len(pair) == 2
        )

    def as_dict(self) -> dict:
        return {
            "shop_id": self.shop_id,
            "cycle_id": self.cycle_id,
            "declined": sorted(self.declined),
            "human_caps": dict(sorted(self.human_caps.items())),
            "walk_approved": sorted(sorted(pair) for pair in self.walk_approved),
            "walk_rejected": sorted(sorted(pair) for pair in self.walk_rejected),
            "revision": self.revision,
            "actor": self.actor,
        }

    @classmethod
    def from_dict(cls, raw: dict) -> "DeskStateRecord":
        if not isinstance(raw, dict):
            raise ValueError("desk state must be a JSON object")
        shop_id = raw["shop_id"]
        cycle_id = raw["cycle_id"]
        if not isinstance(shop_id, str) or not shop_id.strip():
            raise ValueError("shop_id must be a non-empty string")
        if not isinstance(cycle_id, str) or not cycle_id.strip():
            raise ValueError("cycle_id must be a non-empty string")
        raw_declined = raw.get("declined")
        if raw_declined is None:
            declined: frozenset[str] = frozenset()
        elif isinstance(raw_declined, (list, tuple, set, frozenset)):
            for item in raw_declined:
                if not isinstance(item, str):
                    raise ValueError("declined entries must be strings")
            declined = frozenset(raw_declined)
        else:
            raise ValueError("declined must be a list of strings")

        raw_caps = raw.get("human_caps")
        if raw_caps is None:
            human_caps: dict[str, float] = {}
        elif isinstance(raw_caps, dict):
            human_caps = {}
            for k, v in raw_caps.items():
                if not isinstance(k, str) or not k.strip():
                    raise ValueError("human_caps keys must be non-empty strings")
                if isinstance(v, bool) or not isinstance(v, (int, float)):
                    raise ValueError("human_caps values must be finite numbers")
                human_caps[k] = float(v)
        else:
            raise ValueError("human_caps must be a mapping")

        def _parse_pairs(raw_pairs: object, field: str) -> frozenset[frozenset[str]]:
            if raw_pairs is None:
                return frozenset()
            if not isinstance(raw_pairs, (list, tuple, set, frozenset)):
                raise ValueError(f"{field} must be a list of pairs")
            out = []
            for pair in raw_pairs:
                if not isinstance(pair, (list, tuple, set, frozenset)):
                    raise ValueError(f"{field} entries must be pairs")
                if len(pair) == 2:
                    if not all(isinstance(x, str) for x in pair):
                        raise ValueError(f"{field} pair entries must be strings")
                    out.append(frozenset(pair))
            return frozenset(out)

        raw_rev = raw.get("revision")
        if raw_rev is None:
            revision = 0
        elif isinstance(raw_rev, bool) or not isinstance(raw_rev, int):
            raise ValueError("revision must be an integer")
        else:
            revision = raw_rev

        raw_actor = raw.get("actor")
        if raw_actor is None or raw_actor == "":
            actor = "operator"
        elif isinstance(raw_actor, str):
            actor = raw_actor
        else:
            raise ValueError("actor must be a string")

        return cls(
            shop_id=shop_id,
            cycle_id=cycle_id,
            declined=declined,
            human_caps=human_caps,
            walk_approved=_parse_pairs(raw.get("walk_approved"), "walk_approved"),
            walk_rejected=_parse_pairs(raw.get("walk_rejected"), "walk_rejected"),
            revision=revision,
            actor=actor,
        )


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _seed_records(
    seed: list[StandingRule] | None, shop_id: str,
) -> dict[str, StandingRuleRecord]:
    out: dict[str, StandingRuleRecord] = {}
    for r in seed or []:
        rec = StandingRuleRecord(
            shop_id=shop_id,
            kind=r.kind,
            category=r.category,
            answer=r.answer,
            learned_cycle=r.learned_cycle,
            source_question_id="seed",
        )
        out[rec.rule_id] = rec
    return out


class InMemoryRuleStore:
    backend_name = "memory"
    durable = False

    def __init__(
        self,
        seed: list[StandingRule] | None = None,
        shop_id: str = "richmond-general",
    ):
        self._lock = threading.RLock()
        self._rules: dict[str, StandingRuleRecord] = _seed_records(seed, shop_id)
        self._events: list[dict] = []
        self._rulings: dict[str, LotRulingRecord] = {}
        self._ruling_events: list[dict] = []
        self._desks: dict[tuple[str, str], DeskStateRecord] = {}

    def active_rules(self, shop_id: str) -> list[StandingRule]:
        with self._lock:
            return [
                r.to_standing_rule()
                for r in self._rules.values()
                if r.shop_id == shop_id and r.active
            ]

    def put(
        self, rule: StandingRuleRecord, expected_revision: int | None = None,
    ) -> StandingRuleRecord:
        with self._lock:
            existing = self._rules.get(rule.rule_id)
            current_rev = existing.revision if existing else 0
            if expected_revision is not None and expected_revision != current_rev:
                raise MemoryConflict(
                    f"rule {rule.rule_id[:8]} at revision {current_rev}, "
                    f"expected {expected_revision}"
                )
            stored = StandingRuleRecord(
                shop_id=rule.shop_id,
                kind=rule.kind,
                category=rule.category,
                answer=rule.answer,
                learned_cycle=rule.learned_cycle,
                source_question_id=rule.source_question_id,
                active=rule.active,
                revision=current_rev + 1,
                review_after=rule.review_after,
                actor=rule.actor,
            )
            self._rules[stored.rule_id] = stored
            self._events.append({
                "rule_id": stored.rule_id,
                "shop_id": stored.shop_id,
                "kind": stored.kind.value,
                "category": stored.category,
                "answer": stored.answer,
                "revision": stored.revision,
                "source_question_id": stored.source_question_id,
                "actor": stored.actor,
                "at": _now(),
            })
            return stored

    def history(self, shop_id: str, rule_key: str) -> list[dict]:
        with self._lock:
            return [e for e in self._events
                    if e["shop_id"] == shop_id and e["rule_id"] == rule_key]

    def rule_revision(self, shop_id: str, rule_id: str) -> int:
        with self._lock:
            existing = self._rules.get(rule_id)
            if existing is None or existing.shop_id != shop_id:
                return 0
            return int(existing.revision)

    def active_rulings(self, shop_id: str, cycle_id: str) -> list[LotRuling]:
        with self._lock:
            return [
                record.to_lot_ruling()
                for record in self._rulings.values()
                if (record.shop_id == shop_id and record.cycle_id == cycle_id
                    and record.active)
            ]

    def put_ruling(
        self, ruling: LotRulingRecord, expected_revision: int | None = None,
    ) -> LotRulingRecord:
        with self._lock:
            existing = self._rulings.get(ruling.ruling_id)
            current_rev = existing.revision if existing else 0
            if expected_revision is not None and expected_revision != current_rev:
                raise MemoryConflict(
                    f"ruling {ruling.ruling_id[:8]} at revision {current_rev}, "
                    f"expected {expected_revision}"
                )
            stored = LotRulingRecord(
                shop_id=ruling.shop_id,
                cycle_id=ruling.cycle_id,
                kind=ruling.kind,
                lot_ids=ruling.lot_ids,
                answer=ruling.answer,
                source_question_id=ruling.source_question_id,
                cluster_id=ruling.cluster_id,
                active=ruling.active,
                revision=current_rev + 1,
                actor=ruling.actor,
            )
            self._rulings[stored.ruling_id] = stored
            self._ruling_events.append({
                **stored.as_dict(),
                "at": _now(),
            })
            return stored

    def ruling_history(self, shop_id: str, ruling_id: str) -> list[dict]:
        with self._lock:
            return [
                event for event in self._ruling_events
                if event["shop_id"] == shop_id and event["ruling_id"] == ruling_id
            ]

    def ruling_revision(self, shop_id: str, ruling_id: str) -> int:
        with self._lock:
            existing = self._rulings.get(ruling_id)
            if existing is None or existing.shop_id != shop_id:
                return 0
            return int(existing.revision)

    def desk_state(self, shop_id: str, cycle_id: str) -> DeskStateRecord:
        with self._lock:
            existing = self._desks.get((shop_id, cycle_id))
            if existing is None:
                return DeskStateRecord(shop_id=shop_id, cycle_id=cycle_id)
            return DeskStateRecord.from_dict(existing.as_dict())

    def put_desk_state(
        self, state: DeskStateRecord, expected_revision: int | None = None,
    ) -> DeskStateRecord:
        with self._lock:
            key = (state.shop_id, state.cycle_id)
            existing = self._desks.get(key)
            current_rev = existing.revision if existing else 0
            if expected_revision is not None and expected_revision != current_rev:
                raise MemoryConflict(
                    f"desk {state.cycle_id} at revision {current_rev}, "
                    f"expected {expected_revision}"
                )
            stored = DeskStateRecord(
                shop_id=state.shop_id,
                cycle_id=state.cycle_id,
                declined=state.declined,
                human_caps=state.human_caps,
                walk_approved=state.walk_approved,
                walk_rejected=state.walk_rejected,
                revision=current_rev + 1,
                actor=state.actor,
            )
            self._desks[key] = stored
            return stored


class FileRuleStore:
    """JSON file. Survives process restart on the same disk; not multi-instance."""

    backend_name = "file"

    def __init__(
        self,
        path,
        seed: list[StandingRule] | None = None,
        shop_id: str = "richmond-general",
    ):
        self._lock = threading.RLock()
        self.path = Path(path)
        self._shop_id = shop_id
        # Writable local disk is durable. Cloud Run's container FS is not.
        self.durable = not bool(os.environ.get("K_SERVICE"))
        if self.path.is_file():
            raw = json.loads(self.path.read_text())
            self._rules = {
                k: StandingRuleRecord.from_dict(v)
                for k, v in (raw.get("rules") or {}).items()
            }
            self._events = list(raw.get("events") or [])
            self._rulings = {
                key: LotRulingRecord.from_dict(value)
                for key, value in (raw.get("rulings") or {}).items()
            }
            self._ruling_events = list(raw.get("ruling_events") or [])
            self._desks = {
                (rec.shop_id, rec.cycle_id): rec
                for rec in (
                    DeskStateRecord.from_dict(value)
                    for value in (raw.get("desks") or {}).values()
                )
            }
        else:
            self._rules = _seed_records(seed, shop_id)
            self._events = []
            self._rulings = {}
            self._ruling_events = []
            self._desks = {}
            if self._rules:
                self._flush()

    def _flush(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "rules": {k: v.as_dict() for k, v in self._rules.items()},
            "events": self._events,
            "rulings": {k: v.as_dict() for k, v in self._rulings.items()},
            "ruling_events": self._ruling_events,
            "desks": {
                f"{shop}:{cycle}": rec.as_dict()
                for (shop, cycle), rec in self._desks.items()
            },
        }
        fd, tmp_name = tempfile.mkstemp(
            prefix=self.path.name + ".", suffix=".tmp", dir=str(self.path.parent),
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(json.dumps(payload, indent=2) + "\n")
            os.replace(tmp_name, self.path)
        except BaseException:
            Path(tmp_name).unlink(missing_ok=True)
            raise

    def active_rules(self, shop_id: str) -> list[StandingRule]:
        with self._lock:
            return [
                r.to_standing_rule()
                for r in self._rules.values()
                if r.shop_id == shop_id and r.active
            ]

    def put(
        self, rule: StandingRuleRecord, expected_revision: int | None = None,
    ) -> StandingRuleRecord:
        with self._lock:
            existing = self._rules.get(rule.rule_id)
            current_rev = existing.revision if existing else 0
            if expected_revision is not None and expected_revision != current_rev:
                raise MemoryConflict(
                    f"rule {rule.rule_id[:8]} at revision {current_rev}, "
                    f"expected {expected_revision}"
                )
            stored = StandingRuleRecord(
                shop_id=rule.shop_id,
                kind=rule.kind,
                category=rule.category,
                answer=rule.answer,
                learned_cycle=rule.learned_cycle,
                source_question_id=rule.source_question_id,
                active=rule.active,
                revision=current_rev + 1,
                review_after=rule.review_after,
                actor=rule.actor,
            )
            self._rules[stored.rule_id] = stored
            self._events.append({
                "rule_id": stored.rule_id,
                "shop_id": stored.shop_id,
                "kind": stored.kind.value,
                "category": stored.category,
                "answer": stored.answer,
                "revision": stored.revision,
                "source_question_id": stored.source_question_id,
                "actor": stored.actor,
                "at": _now(),
            })
            self._flush()
            return stored

    def history(self, shop_id: str, rule_key: str) -> list[dict]:
        with self._lock:
            return [e for e in self._events
                    if e["shop_id"] == shop_id and e["rule_id"] == rule_key]

    def rule_revision(self, shop_id: str, rule_id: str) -> int:
        with self._lock:
            existing = self._rules.get(rule_id)
            if existing is None or existing.shop_id != shop_id:
                return 0
            return int(existing.revision)

    def active_rulings(self, shop_id: str, cycle_id: str) -> list[LotRuling]:
        with self._lock:
            return [
                record.to_lot_ruling()
                for record in self._rulings.values()
                if (record.shop_id == shop_id and record.cycle_id == cycle_id
                    and record.active)
            ]

    def put_ruling(
        self, ruling: LotRulingRecord, expected_revision: int | None = None,
    ) -> LotRulingRecord:
        with self._lock:
            existing = self._rulings.get(ruling.ruling_id)
            current_rev = existing.revision if existing else 0
            if expected_revision is not None and expected_revision != current_rev:
                raise MemoryConflict(
                    f"ruling {ruling.ruling_id[:8]} at revision {current_rev}, "
                    f"expected {expected_revision}"
                )
            stored = LotRulingRecord(
                shop_id=ruling.shop_id,
                cycle_id=ruling.cycle_id,
                kind=ruling.kind,
                lot_ids=ruling.lot_ids,
                answer=ruling.answer,
                source_question_id=ruling.source_question_id,
                cluster_id=ruling.cluster_id,
                active=ruling.active,
                revision=current_rev + 1,
                actor=ruling.actor,
            )
            self._rulings[stored.ruling_id] = stored
            self._ruling_events.append({**stored.as_dict(), "at": _now()})
            self._flush()
            return stored

    def ruling_history(self, shop_id: str, ruling_id: str) -> list[dict]:
        with self._lock:
            return [
                event for event in self._ruling_events
                if event["shop_id"] == shop_id and event["ruling_id"] == ruling_id
            ]

    def ruling_revision(self, shop_id: str, ruling_id: str) -> int:
        with self._lock:
            existing = self._rulings.get(ruling_id)
            if existing is None or existing.shop_id != shop_id:
                return 0
            return int(existing.revision)

    def desk_state(self, shop_id: str, cycle_id: str) -> DeskStateRecord:
        with self._lock:
            existing = self._desks.get((shop_id, cycle_id))
            if existing is None:
                return DeskStateRecord(shop_id=shop_id, cycle_id=cycle_id)
            return DeskStateRecord.from_dict(existing.as_dict())

    def put_desk_state(
        self, state: DeskStateRecord, expected_revision: int | None = None,
    ) -> DeskStateRecord:
        with self._lock:
            key = (state.shop_id, state.cycle_id)
            existing = self._desks.get(key)
            current_rev = existing.revision if existing else 0
            if expected_revision is not None and expected_revision != current_rev:
                raise MemoryConflict(
                    f"desk {state.cycle_id} at revision {current_rev}, "
                    f"expected {expected_revision}"
                )
            stored = DeskStateRecord(
                shop_id=state.shop_id,
                cycle_id=state.cycle_id,
                declined=state.declined,
                human_caps=state.human_caps,
                walk_approved=state.walk_approved,
                walk_rejected=state.walk_rejected,
                revision=current_rev + 1,
                actor=state.actor,
            )
            self._desks[key] = stored
            self._flush()
            return stored


def seed_rules() -> list[StandingRule]:
    """The five house conventions the Aug 22 cycle already knew."""
    return [
        StandingRule(
            kind=QuestionKind.APPETITE,
            category="dinnerware / pottery",
            answer="SKIP — store has zero room for dishes or box sets",
            learned_cycle="2026-08-22",
        ),
        StandingRule(
            kind=QuestionKind.POLICY,
            category="sports memorabilia",
            answer="SKIP raw uncertified autographs — store currently overstocked",
            learned_cycle="2026-08-22",
        ),
        StandingRule(
            kind=QuestionKind.APPETITE,
            category="vintage tools",
            answer="SKIP — store backlog of unlisted tools",
            learned_cycle="2026-08-22",
        ),
        StandingRule(
            kind=QuestionKind.APPETITE,
            category="jewelry",
            answer="BUY — bulk estate costume jewelry moves in the storefront",
            learned_cycle="2026-08-20",
        ),
        StandingRule(
            kind=QuestionKind.APPETITE,
            category="vintage cards",
            answer="BUY — including junk-wax bulk boxes",
            learned_cycle="2026-08-20",
        ),
    ]


def open_rule_store() -> RuleStore:
    """Pick a backend. Tests get memory. Cloud Run prefers Firestore."""
    import sys
    shop = os.environ.get("BTF_SHOP_ID", "richmond-general")
    seed = seed_rules()
    backend = (os.environ.get("BTF_MEMORY_BACKEND") or "").strip().lower()
    testing = "pytest" in sys.modules or os.environ.get("PYTEST_CURRENT_TEST")
    if testing and backend not in {"file", "firestore"}:
        return InMemoryRuleStore(seed=seed, shop_id=shop)
    if backend == "memory":
        return InMemoryRuleStore(seed=seed, shop_id=shop)
    if backend == "firestore" or (
        backend == "" and os.environ.get("K_SERVICE")
    ):
        try:
            from src.memory.firestore import FirestoreRuleStore
            return FirestoreRuleStore(shop_id=shop, seed=seed)
        except Exception as e:
            # An EXPLICIT firestore request fails closed, mirroring the cycle
            # worker. The silent fall-through meant a Firestore outage at boot
            # let POST /api/answer report "applied" for a standing rule living
            # on container disk — durable=False on Cloud Run — so the
            # auctioneer's own ruling could evaporate on the next instance
            # recycle while the operator was told it was saved. Only the
            # unconfigured-on-Cloud-Run preference may still degrade, and it
            # says so on /health via memory_durable.
            if backend == "firestore":
                raise RuntimeError(
                    f"Firestore standing-rule memory was explicitly requested "
                    f"and is unavailable ({e}); refusing to downgrade to "
                    f"non-durable storage") from e
            print(f"[!] Firestore memory unavailable ({e}); file store")
    path = Path(os.environ.get(
        "BTF_MEMORY_PATH", "data/memory/rules.json",
    ))
    return FileRuleStore(path, seed=seed, shop_id=shop)
