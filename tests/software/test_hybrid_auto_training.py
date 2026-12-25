from datetime import date
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from ml_platform import hybrid_training
from ml_platform.models import Base, Model, TrainingJob
from ml_platform.queue import TrainingQueue
from portfolio_contracts import utcnow
from portfolio_contracts.assets import EQUITY_IDS
from portfolio_contracts.selection import LIVE_NAV_POLICY


@pytest.fixture
def scheduler(monkeypatch):
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    queue = TrainingQueue(sessionmaker(engine, expire_on_commit=False))
    pin = dict(
        snapshot_id=str(uuid4()),
        snapshot_hash="a" * 64,
        refreshed_at=utcnow().isoformat(),
        retry_assets=[],
    )
    panel = SimpleNamespace(project=lambda *args: {})
    monkeypatch.setattr(
        hybrid_training, "SelectionPanel", lambda *args, **kwargs: panel
    )
    monkeypatch.setattr(
        hybrid_training,
        "fit_state",
        lambda _: dict(
            fit_epoch=date(2020, 12, 1),
            training_cutoff=date(2020, 11, 20),
            training_equity_hash="b" * 64,
        ),
    )
    reader = SimpleNamespace(
        load=lambda *args: (
            {
                "schema_version": 3,
                "availability_policy": LIVE_NAV_POLICY,
                "max_age_days": 7,
            },
            [],
        )
    )
    return queue, pin, reader


def test_same_fit_reuses_durable_job_even_after_handoff_changes(scheduler):
    queue, pin, reader = scheduler
    first = hybrid_training.schedule(queue, reader, pin, utcnow())
    assert first["status"] == "QUEUED"
    newer = pin | dict(snapshot_id=str(uuid4()), snapshot_hash="c" * 64)
    assert hybrid_training.schedule(queue, reader, newer, utcnow()) == first
    with queue.sessions() as session:
        job = session.scalar(select(TrainingJob))
        assert job.request["snapshot_id"] == pin["snapshot_id"]
        assert job.request["training_cutoff"] == "2020-11-20"


@pytest.mark.parametrize(
    "status,signal",
    [
        ("CANDIDATE", "MODEL_REVIEW_REQUIRED"),
        ("APPROVED", "MODEL_APPROVED"),
        ("REJECTED", "MODEL_REJECTED"),
    ],
)
def test_reuses_matching_models_and_keeps_review_gate(scheduler, status, signal):
    queue, pin, reader = scheduler
    mid = str(uuid4())
    with queue.sessions.begin() as session:
        session.add(
            Model(
                id=mid,
                status=status,
                manifest=dict(
                    schema_version=5,
                    demo=False,
                    fit_epoch="2020-12-01",
                    training_equity_hash="b" * 64,
                    covered_asset_ids=list(EQUITY_IDS),
                ),
                candidate_ref={},
                provenance={},
            )
        )
    result = hybrid_training.schedule(queue, reader, pin, utcnow())
    assert result["status"] == signal and result["model_id"] == mid
    with queue.sessions() as session:
        assert session.scalar(select(TrainingJob)) is None


def test_incomplete_stock_snapshot_cannot_schedule_training(scheduler):
    queue, pin, reader = scheduler
    assert (
        hybrid_training.schedule(
            queue, reader, pin | {"retry_assets": ["FPT"]}, utcnow()
        )
        is None
    )
    with queue.sessions() as session:
        assert session.scalar(select(TrainingJob)) is None


def test_auto_review_is_atomic_and_cannot_override_manual_decision(scheduler):
    from ml_platform.auto_review import POLICY, approve
    from ml_platform.models import Review

    queue, _, _ = scheduler
    sessions = queue.sessions
    with sessions.begin() as session:
        candidate = Model(id=str(uuid4()), status="CANDIDATE", version=1,
                          manifest={}, candidate_ref={}, provenance={})
        session.add(candidate)
    report = {"policy": POLICY, "model": candidate.id}
    with pytest.raises(RuntimeError), sessions.begin() as session:
        approve(session, candidate, report)
        raise RuntimeError("transaction interrupted")
    with sessions.begin() as session:
        assert session.get(Model, candidate.id).status == "CANDIDATE"
        assert session.scalar(select(Review)) is None
        approve(session, candidate, report)
    with pytest.raises(ValueError, match="DECISION_CHANGED"), sessions.begin() as session:
        approve(session, candidate, report)
    with sessions() as session:
        reviewed = session.get(Model, candidate.id)
        assert reviewed.status == "APPROVED" and reviewed.version == 2
        assert session.scalars(select(Review)).one().actor == "service:" + POLICY
