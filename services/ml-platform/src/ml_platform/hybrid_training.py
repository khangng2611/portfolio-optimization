"""Schedule live HYBRID training once per fit epoch and equity history."""

from datetime import datetime, timedelta

from sqlalchemy import case, select

from portfolio_contracts.assets import EQUITY_IDS
from portfolio_contracts.selection import LIVE_NAV_POLICY
from quant_service.selection_panel import SelectionPanel

from .models import Model, TrainingJob
from .queue import IdempotencyConflict
from .selected_train import fit_state

KEY_PREFIX = "hybrid-auto:"


def schedule(queue, reader, pin, now):
    age = now - datetime.fromisoformat(pin["refreshed_at"])
    if not timedelta(0) <= age < timedelta(hours=5) or set(
        pin.get("retry_assets", ())
    ).intersection(EQUITY_IDS):
        return None

    snapshot, rows = reader.load(pin["snapshot_id"], pin["snapshot_hash"])
    if (
        snapshot["schema_version"] != 3
        or snapshot["availability_policy"] != LIVE_NAV_POLICY
        or snapshot["max_age_days"] != 7
    ):
        raise ValueError("WRONG_TRAINING_SNAPSHOT_POLICY")
    panel = SelectionPanel(snapshot, rows, expected_hash=pin["snapshot_hash"], now=now)
    panel.project(list(EQUITY_IDS), now)
    fit = fit_state(panel)
    epoch, equity_hash = str(fit["fit_epoch"]), fit["training_equity_hash"]
    key = f"{KEY_PREFIX}{epoch}:{equity_hash}"
    with queue.sessions() as session:
        models = session.scalars(
            select(Model)
            .where(
                Model.manifest["fit_epoch"].as_string() == epoch,
                Model.manifest["training_equity_hash"].as_string() == equity_hash,
            )
            .order_by(
                case({"APPROVED": 0, "CANDIDATE": 1}, value=Model.status, else_=2),
                Model.created_at.desc(),
            )
        )
        for model in models:
            if (
                model.manifest.get("schema_version") != 5
                or model.manifest.get("demo") is not False
                or set(model.manifest.get("covered_asset_ids", ())) != set(EQUITY_IDS)
            ):
                continue
            signal = {
                "CANDIDATE": "MODEL_REVIEW_REQUIRED",
                "APPROVED": "MODEL_APPROVED",
                "REJECTED": "MODEL_REJECTED",
            }[model.status]
            result = {"fit_epoch": epoch, "status": signal, "model_id": model.id}
            if signal == "MODEL_REVIEW_REQUIRED":
                result["review_path"] = f"/#model-review?model={model.id}"
            return result
        job = session.scalar(
            select(TrainingJob).where(TrainingJob.idempotency_key == key)
        )

    if job is None:
        try:
            job = queue.enqueue(
                key,
                {
                    "model_family": "phase1-asset-ensemble-v5",
                    "snapshot_id": pin["snapshot_id"],
                    "snapshot_hash": pin["snapshot_hash"],
                    "training_cutoff": str(fit["training_cutoff"]),
                    "max_age_days": 7,
                },
                now=now,
            )
        except IdempotencyConflict:
            # Another poller pinned a different snapshot with the same equity history.
            return None
    return {
        "fit_epoch": epoch,
        "status": job.status,
        "job_id": job.id,
        "snapshot_id": job.request["snapshot_id"],
        "error": job.safe_error,
    }
