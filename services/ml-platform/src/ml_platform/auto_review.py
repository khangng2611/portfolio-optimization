"""Opt-in HYBRID reviewer. Only the serving worker materializes approved artifacts."""

import hashlib
import json
import logging
import math
import os
import time
from datetime import datetime, timedelta
from pathlib import Path
from uuid import uuid4

import numpy as np
from sqlalchemy import select, update

from portfolio_contracts import Constraints, canonical_hash, utcnow
from portfolio_contracts.assets import ASSET_IDS, EQUITY_IDS
from portfolio_contracts.hybrid import (
    constraint_violations,
    hybrid_policy,
    validate_hybrid_weights,
)
from portfolio_contracts.selection import LIVE_NAV_POLICY
from portfolio_core.hybrid import allocate_hybrid
from portfolio_core.selection import (
    effective_candidate_constraints,
    select_candidate_equities,
)
from quant_service import phase1
from quant_service.asset_ensemble import validate_coverage
from quant_service.selection import selection_inputs
from quant_service.selection_catalog import SelectionCatalog
from quant_service.selection_panel import SelectionPanel
from quant_service.selection_ready import regime_pin

from . import full_train, selected_train
from .hybrid_training import KEY_PREFIX
from .models import Model, Review, TrainingJob
from .runtime import sessions_from_env
from .worker import CredentialMarketReader, validated_candidate

POLICY = "hybrid-auto-review-v1"
PROFILES = {"conservative": 6.0, "balanced": 3.0, "growth": 1.5}
HANDOFF = Path("/refresh/hybrid-automation/snapshot.json")
AUDIT = Path("/review-audit")
BUNDLES = Path("/bundles")
MODELS = Path("/ml-models")


def validate_metrics(candidate, baseline):
    current, prior = candidate.validation, baseline.validation
    if current.train_label_end >= current.validation_start or any(
        split.purged_rows != 5 for split in current.by_asset.values()
    ):
        raise ValueError("TEMPORAL_SPLIT")
    for key in ("mae", "rmse"):
        value, previous = getattr(current, key), getattr(prior, key)
        if not (
            math.isfinite(previous) and previous > 0 and 0 <= value <= previous * 1.05
        ):
            raise ValueError(f"{key.upper()}_LIMIT")


def assess(directory, candidate, baseline, panel, now):
    ids, equities = list(ASSET_IDS), list(EQUITY_IDS)
    projected = panel.project(ids, now)
    fit = selected_train.fit_state(panel)
    validate_coverage(candidate, equities, fit["fit_epoch"], require_approved=False)
    sources = full_train.FROZEN_SOURCES.copy()
    for module in (selected_train, full_train, phase1):
        sources[module.__name__.replace(".", "/") + ".py"] = hashlib.sha256(
            Path(module.__file__).read_bytes()
        ).hexdigest()
    if (
        baseline.status != "APPROVED"
        or baseline.schema_version != 5
        or baseline.covered_asset_ids != equities
        or baseline.fit_epoch > candidate.fit_epoch
        or candidate.source_hashes != sources
        or baseline.source_hashes != sources
        or candidate.xgboost_version != baseline.xgboost_version
        or candidate.baseline_manifest_sha256 != full_train.BASELINE_MANIFEST
        or candidate.training_cutoff != fit["training_cutoff"]
        or candidate.training_equity_hash != fit["training_equity_hash"]
        or not np.isfinite(projected["prices"]).all()
        or (projected["prices"] <= 0).any()
    ):
        raise ValueError("CONFIG_OR_DATA_CHANGED")
    end = fit["fit_index"] - phase1.HORIZON
    dates = list(map(str, panel.dates[:end]))
    for asset in equities:
        prices = panel.prices[:end, panel.ids.index(asset)].tolist()
        digest = canonical_hash(dict(asset_id=asset, dates=dates, prices_vnd=prices))
        ensemble = candidate.assets[asset]
        if ensemble.training_data_hash != digest or ensemble.source_hashes != sources:
            raise ValueError("TRAINING_PREFIX_OR_SOURCE_" + asset)
    validate_metrics(candidate, baseline)
    regime, _ = regime_pin(panel, projected)
    t = projected["decision_index"]
    chosen = select_candidate_equities(panel.prices[:t, : len(equities)], equities)
    active = [a for a in ids if a in chosen or a not in equities]
    inputs, _ = selection_inputs(
        panel, projected, active, regime, directory, candidate, require_approved=False
    )
    for profile, risk in PROFILES.items():
        requested = Constraints(risk_aversion=risk, max_position_weight=0.5)
        limits = effective_candidate_constraints(requested.model_dump(), regime)
        pin = hybrid_policy(regime["regime"], profile)
        result = allocate_hybrid(inputs, limits, pin)
        legs = result["diagnostics"]["hybrid"]
        legs["ew_constraint_violations"] = constraint_violations(
            ids, legs["ew_weights"], limits
        )
        validate_hybrid_weights(ids, active, limits, pin, result)
        if not np.isfinite(result["weights"]).all() or constraint_violations(
            ids, result["weights"], limits
        ):
            raise ValueError("INVALID_WEIGHTS_" + profile)
    return dict(
        equities=len(equities),
        members=sum(len(a.boosters) for a in candidate.assets.values()),
        profiles=list(PROFILES),
        mae=candidate.validation.mae,
        rmse=candidate.validation.rmse,
        prior_mae=baseline.validation.mae,
        prior_rmse=baseline.validation.rmse,
        limit_ratio=1.05,
        purge=5,
        inference="passed",
        hashes="passed",
    )


def approve(session, row, report):
    reason = json.dumps(report, allow_nan=False, separators=(",", ":"))
    changed = session.execute(
        update(Model)
        .where(
            Model.id == row.id,
            Model.version == 1,
            Model.status == "CANDIDATE",
            Model.training_job_id == row.training_job_id,
        )
        .values(status="APPROVED", version=2)
    )
    if changed.rowcount != 1:
        raise ValueError("DECISION_CHANGED")
    session.add(
        Review(
            id=str(uuid4()),
            model_id=row.id,
            actor="service:" + POLICY,
            idempotency_key=POLICY + ":" + row.id,
            body_hash=canonical_hash(report),
            decision="APPROVED",
            reason=reason,
            expected_version=1,
        )
    )


def tick(sessions, reader, now, *, checked=None):
    catalog = SelectionCatalog(BUNDLES)
    prior = catalog.latest()
    if prior.valid_until <= now + timedelta(hours=6):
        logging.warning("HYBRID_EXPIRY_RISK valid_until=%s", prior.valid_until)
    pin = json.loads(HANDOFF.read_text())
    if (
        prior.model_bundle_id
        and prior.snapshot_id == pin["snapshot_id"]
        and prior.provenance["snapshot_hash"] == pin["snapshot_hash"]
    ):
        return "ALREADY_PUBLISHED"
    age = now - datetime.fromisoformat(pin["refreshed_at"])
    if not timedelta(0) <= age < timedelta(hours=5) or pin["retry_assets"]:
        return "WAIT_FOR_MARKET"
    with sessions() as session:
        jobs = session.execute(
            select(Model, TrainingJob)
            .join(TrainingJob, TrainingJob.id == Model.training_job_id)
            .where(
                Model.status == "CANDIDATE",
                Model.version == 1,
                TrainingJob.status == "SUCCEEDED",
                TrainingJob.idempotency_key.startswith(KEY_PREFIX),
            )
        ).all()
    if not jobs:
        return "NO_CANDIDATE"
    fingerprint = (
        pin["snapshot_hash"],
        prior.bundle_hash,
        sorted(row.id for row, _ in jobs),
    )
    if checked is not None and checked.get("fingerprint") == fingerprint:
        return checked["status"]
    snapshot, rows = reader.load(pin["snapshot_id"], pin["snapshot_hash"])
    if (
        snapshot["schema_version"] != 3
        or snapshot["availability_policy"] != LIVE_NAV_POLICY
        or snapshot["max_age_days"] != 7
    ):
        raise ValueError("INVALID_SNAPSHOT_POLICY")
    panel = SelectionPanel(snapshot, rows, expected_hash=pin["snapshot_hash"], now=now)
    fit = selected_train.fit_state(panel)
    key = f"{KEY_PREFIX}{fit['fit_epoch']}:{fit['training_equity_hash']}"
    for row, job in jobs:
        if job.idempotency_key != key:
            continue
        hold = AUDIT / f"{row.id}.manual.json"
        if hold.exists():
            return "MANUAL_REVIEW_REQUIRED"
        report = dict(
            policy=POLICY,
            model=row.id,
            snapshot=pin["snapshot_id"],
            checked_at=now.isoformat(),
        )
        try:
            candidate = validated_candidate(MODELS, row.candidate_ref)
            if (
                candidate.model_id != row.id
                or candidate.model_dump(mode="json") != row.manifest
                or candidate.training_snapshot_id != job.request["snapshot_id"]
                or candidate.training_snapshot_hash != job.request["snapshot_hash"]
                or str(candidate.training_cutoff) != job.request["training_cutoff"]
                or candidate.training_data_hash != row.provenance["training_data_hash"]
            ):
                raise ValueError("CANDIDATE_PROVENANCE")
            value, _ = catalog.load_resource(prior)
            _, baseline = catalog.model(value)
            report.update(
                baseline=baseline.model_id,
                candidate_sha256=row.candidate_ref["sha256"],
                mae=candidate.validation.mae,
                rmse=candidate.validation.rmse,
                prior_mae=baseline.validation.mae,
                prior_rmse=baseline.validation.rmse,
                limit_ratio=1.05,
            )
            report.update(
                assess(
                    (MODELS / row.candidate_ref["file"]).parent,
                    candidate,
                    baseline,
                    panel,
                    now,
                )
            )
        except Exception as exc:
            report.update(
                status="MANUAL_REVIEW_REQUIRED",
                reason=str(exc)[:180],
                error=type(exc).__name__,
            )
            hold.write_text(json.dumps(report, ensure_ascii=False))
            logging.warning("Manual review required: %s", report)
            return "MANUAL_REVIEW_REQUIRED"
        with sessions.begin() as session:
            live = session.get(Model, row.id, with_for_update=True)
            reference = session.get(Model, baseline.model_id)
            if (
                live.status != "CANDIDATE"
                or live.version != 1
                or live.manifest != row.manifest
                or live.candidate_ref != row.candidate_ref
                or reference.status != "APPROVED"
                or reference.approved_ref["sha256"] != prior.model_bundle_id
                or json.loads(HANDOFF.read_text()) != pin
                or catalog.latest() != prior
                or utcnow() - datetime.fromisoformat(pin["refreshed_at"])
                >= timedelta(hours=5)
            ):
                return "INPUT_CHANGED"
            approve(session, row, report)
        print(json.dumps(report | {"status": "APPROVED"}), flush=True)
        return "APPROVED"
    if checked is not None:
        checked.update(fingerprint=fingerprint, status="NO_MATCHING_CANDIDATE")
    return "NO_MATCHING_CANDIDATE"


if __name__ == "__main__":
    if os.environ.get("ML_AUTO_REVIEW_ENABLED") != "true":
        raise SystemExit("Auto review requires explicit opt-in")
    sessions = sessions_from_env()
    reader = CredentialMarketReader()
    checked = {}
    last = None
    while True:
        try:
            status = tick(sessions, reader, utcnow(), checked=checked)
            if status != last:
                print(status, flush=True)
            last = status
        except Exception as exc:
            logging.error("Review unavailable (%s), retrying", type(exc).__name__)
        time.sleep(120)
