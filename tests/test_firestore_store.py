"""Unit tests for FirestoreRuleStore using a faithful in-memory Firestore fake."""

from __future__ import annotations

import copy
import sys
from types import ModuleType
import uuid

import pytest

from src.appraisal import QuestionKind, StandingRule
from src.memory.store import (
    DeskStateRecord,
    LotRulingRecord,
    MemoryConflict,
    StandingRuleRecord,
)


class _FakeSnapshot:
    def __init__(self, doc_id: str, data: dict | None):
        self.id = doc_id
        self._data = copy.deepcopy(data)

    @property
    def exists(self) -> bool:
        return self._data is not None

    def to_dict(self) -> dict | None:
        return copy.deepcopy(self._data)


class _FakeTransaction:
    def __init__(self) -> None:
        self._writes: list[tuple[_FakeDocumentRef, dict]] = []

    def set(self, ref: _FakeDocumentRef, data: dict) -> None:
        self._writes.append((ref, copy.deepcopy(data)))

    def commit(self) -> None:
        for ref, data in self._writes:
            ref._write(data)
        self._writes.clear()


class _FakeQuery:
    def __init__(
        self,
        collection: _FakeCollectionRef,
        filters: list[tuple[str, str, object]] | None = None,
        limit_n: int | None = None,
    ) -> None:
        self._collection = collection
        self._filters = list(filters or [])
        self._limit = limit_n

    def where(self, field: str, op: str, value: object) -> _FakeQuery:
        return _FakeQuery(
            self._collection,
            [*self._filters, (field, op, value)],
            self._limit,
        )

    def limit(self, count: int) -> _FakeQuery:
        return _FakeQuery(self._collection, self._filters, count)

    def stream(self) -> list[_FakeSnapshot]:
        rows: list[_FakeSnapshot] = []
        for doc_id, data in self._collection._docs.items():
            matched = True
            for field, op, value in self._filters:
                if op != "==":
                    raise NotImplementedError(f"unsupported operator {op}")
                if data.get(field) != value:
                    matched = False
                    break
            if matched:
                rows.append(_FakeSnapshot(doc_id, data))
                if self._limit is not None and len(rows) >= self._limit:
                    break
        return rows


class _FakeCollectionRef:
    def __init__(self) -> None:
        self._docs: dict[str, dict] = {}
        self._subcollections: dict[tuple[str, str], _FakeCollectionRef] = {}

    def document(self, doc_id: str | None = None) -> _FakeDocumentRef:
        resolved = doc_id or f"auto_{uuid.uuid4().hex[:12]}"
        return _FakeDocumentRef(self, resolved)

    def where(self, field: str, op: str, value: object) -> _FakeQuery:
        return _FakeQuery(self, [(field, op, value)])

    def limit(self, count: int) -> _FakeQuery:
        return _FakeQuery(self, limit_n=count)

    def stream(self) -> list[_FakeSnapshot]:
        return _FakeQuery(self).stream()


class _FakeDocumentRef:
    def __init__(self, parent: _FakeCollectionRef, doc_id: str) -> None:
        self._parent = parent
        self.id = doc_id

    def collection(self, name: str) -> _FakeCollectionRef:
        return self._parent._subcollections.setdefault((self.id, name), _FakeCollectionRef())

    def get(self, transaction: _FakeTransaction | None = None) -> _FakeSnapshot:
        _ = transaction
        return _FakeSnapshot(self.id, self._parent._docs.get(self.id))

    def _write(self, data: dict) -> None:
        self._parent._docs[self.id] = copy.deepcopy(data)


class _FakeClient:
    instances: list[_FakeClient] = []
    databases: dict[str, dict[str, _FakeCollectionRef]] = {}

    def __init__(self, database: str = "(default)") -> None:
        self.database = database
        self._collections = _FakeClient.databases.setdefault(database, {})
        _FakeClient.instances.append(self)

    def collection(self, name: str) -> _FakeCollectionRef:
        return self._collections.setdefault(name, _FakeCollectionRef())

    def transaction(self) -> _FakeTransaction:
        return _FakeTransaction()


@pytest.fixture
def fake_firestore(monkeypatch):
    _FakeClient.instances.clear()
    _FakeClient.databases.clear()
    server_ts = object()

    def transactional(fn):
        def wrapper(txn: _FakeTransaction):
            result = fn(txn)
            txn.commit()
            return result
        return wrapper

    fs_mod = ModuleType("google.cloud.firestore")
    fs_mod.Client = _FakeClient
    fs_mod.transactional = transactional
    fs_mod.SERVER_TIMESTAMP = server_ts

    cloud_mod = ModuleType("google.cloud")
    cloud_mod.firestore = fs_mod

    google_mod = sys.modules.get("google") or ModuleType("google")
    monkeypatch.setitem(sys.modules, "google", google_mod)
    monkeypatch.setitem(sys.modules, "google.cloud", cloud_mod)
    monkeypatch.setitem(sys.modules, "google.cloud.firestore", fs_mod)
    monkeypatch.setattr(google_mod, "cloud", cloud_mod, raising=False)
    return fs_mod


def test_firestore_store_seeding_rules_revisions_and_history(fake_firestore, monkeypatch):
    from src.memory.firestore import FirestoreRuleStore

    monkeypatch.setenv("BTF_FIRESTORE_DATABASE", "custom-toad-db")
    seed = [
        StandingRule(
            kind=QuestionKind.APPETITE,
            category="dinnerware",
            answer="SKIP",
            learned_cycle="2026-08-22",
        ),
        StandingRule(
            kind=QuestionKind.POLICY,
            category="jewelry",
            answer="BUY",
            learned_cycle="2026-08-22",
        ),
    ]
    store = FirestoreRuleStore(shop_id="richmond-general", seed=seed)
    assert _FakeClient.instances[-1].database == "custom-toad-db"
    assert store.backend_name == "firestore"
    assert store.durable is True

    # Shop isolation on active_rules and rule_revision
    assert store.active_rules("other-shop") == []
    active = store.active_rules("richmond-general")
    assert {r.category for r in active} == {"dinnerware", "jewelry"}

    rec = StandingRuleRecord(
        shop_id="richmond-general",
        kind=QuestionKind.APPETITE,
        category="vintage tools",
        answer="SKIP tools",
        learned_cycle="2026-09-01",
        source_question_id="q_1",
        actor="alice",
    )
    assert store.rule_revision("richmond-general", rec.rule_id) == 0
    stored_v1 = store.put(rec, expected_revision=0)
    assert stored_v1.revision == 1
    assert store.rule_revision("richmond-general", rec.rule_id) == 1
    assert store.rule_revision("other-shop", rec.rule_id) == 0

    # Stale expected_revision must raise MemoryConflict
    with pytest.raises(MemoryConflict, match="expected 0"):
        store.put(rec, expected_revision=0)

    # Update to revision 2 (deactivate), verify active_rules & history ordering
    updated = StandingRuleRecord(
        shop_id="richmond-general",
        kind=QuestionKind.APPETITE,
        category="vintage tools",
        answer="BUY rare tools",
        learned_cycle="2026-09-02",
        source_question_id="q_2",
        active=False,
        actor="bob",
    )
    stored_v2 = store.put(updated, expected_revision=1)
    assert stored_v2.revision == 2
    assert "vintage tools" not in {r.category for r in store.active_rules("richmond-general")}

    hist = store.history("richmond-general", rec.rule_id)
    assert [row["revision"] for row in hist] == [1, 2]
    assert all("at" not in row for row in hist)
    assert hist[1]["answer"] == "BUY rare tools"
    assert store.history("other-shop", rec.rule_id) == []

    # Re-instantiating with existing docs does not overwrite rules or raise on seed
    store_reopened = FirestoreRuleStore(shop_id="richmond-general", seed=seed)
    assert store_reopened.rule_revision("richmond-general", rec.rule_id) == 2

    # Tampered doc with foreign shop_id returns revision 0
    foreign = StandingRuleRecord(
        shop_id="foreign-shop",
        kind=QuestionKind.POLICY,
        category="foreign",
        answer="x",
        learned_cycle="2026-09-01",
        source_question_id="q_x",
    )
    store._rules._docs[foreign.rule_id] = foreign.as_dict()
    assert store.rule_revision("richmond-general", foreign.rule_id) == 0


def test_firestore_store_seed_tolerates_concurrent_conflict(fake_firestore, monkeypatch):
    from src.memory.firestore import FirestoreRuleStore

    seed = [
        StandingRule(
            kind=QuestionKind.APPETITE,
            category="dinnerware",
            answer="SKIP",
            learned_cycle="2026-08-22",
        ),
    ]

    def racing_put(self, rule, expected_revision=None):
        raise MemoryConflict("concurrent writer")

    monkeypatch.setattr(FirestoreRuleStore, "put", racing_put)
    store = FirestoreRuleStore(shop_id="richmond-general", seed=seed)
    assert store.active_rules("richmond-general") == []


def test_firestore_store_rulings_and_desk_state(fake_firestore):
    from src.memory.firestore import FirestoreRuleStore

    store = FirestoreRuleStore(shop_id="richmond-general")

    ruling = LotRulingRecord(
        shop_id="richmond-general",
        cycle_id="2026-09-05",
        kind=QuestionKind.SCOPE,
        lot_ids=("BT-001", "BT-002"),
        answer="only the marked piece",
        source_question_id="q_scope",
        cluster_id="cluster_1",
        actor="op1",
    )
    assert store.ruling_revision("richmond-general", ruling.ruling_id) == 0
    r1 = store.put_ruling(ruling, expected_revision=0)
    assert r1.revision == 1
    assert store.ruling_revision("richmond-general", ruling.ruling_id) == 1
    assert store.ruling_revision("other-shop", ruling.ruling_id) == 0

    with pytest.raises(MemoryConflict, match="expected 0"):
        store.put_ruling(ruling, expected_revision=0)

    active_rulings = store.active_rulings("richmond-general", "2026-09-05")
    assert len(active_rulings) == 1
    assert active_rulings[0].answer == "only the marked piece"
    assert store.active_rulings("other-shop", "2026-09-05") == []

    r2 = store.put_ruling(
        LotRulingRecord(
            shop_id="richmond-general",
            cycle_id="2026-09-05",
            kind=QuestionKind.SCOPE,
            lot_ids=("BT-001", "BT-002"),
            answer="whole box",
            source_question_id="q_scope2",
            cluster_id="cluster_1",
            active=False,
            actor="op2",
        ),
        expected_revision=1,
    )
    assert r2.revision == 2
    assert store.active_rulings("richmond-general", "2026-09-05") == []

    ruling_hist = store.ruling_history("richmond-general", ruling.ruling_id)
    assert [row["revision"] for row in ruling_hist] == [1, 2]
    assert all("at" not in row for row in ruling_hist)
    assert store.ruling_history("other-shop", ruling.ruling_id) == []

    # Tampered foreign ruling returns revision 0
    foreign_ruling = LotRulingRecord(
        shop_id="other-shop",
        cycle_id="2026-09-05",
        kind=QuestionKind.SCOPE,
        lot_ids=("BT-099",),
        answer="x",
        source_question_id="q_f",
    )
    store._rulings._docs[foreign_ruling.ruling_id] = foreign_ruling.as_dict()
    assert store.ruling_revision("richmond-general", foreign_ruling.ruling_id) == 0

    # Desk state: default when missing, optimistic locking, and round-trip
    empty_desk = store.desk_state("richmond-general", "2026-09-05")
    assert empty_desk.revision == 0
    assert empty_desk.declined == frozenset()
    assert store.desk_state("other-shop", "2026-09-05").revision == 0

    d1 = store.put_desk_state(
        DeskStateRecord(
            shop_id="richmond-general",
            cycle_id="2026-09-05",
            declined=frozenset({"BT-003"}),
            human_caps={"BT-001": 75.0},
            walk_approved=frozenset({frozenset({"BT-001", "BT-002"})}),
            actor="op1",
        ),
        expected_revision=0,
    )
    assert d1.revision == 1
    with pytest.raises(MemoryConflict, match="expected 0"):
        store.put_desk_state(d1, expected_revision=0)

    loaded = store.desk_state("richmond-general", "2026-09-05")
    assert loaded.revision == 1
    assert loaded.declined == frozenset({"BT-003"})
    assert loaded.human_caps == {"BT-001": 75.0}
    assert loaded.walk_approved == frozenset({frozenset({"BT-001", "BT-002"})})
