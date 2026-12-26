"""Preflight live NAV snapshots and enqueue through the normal publication worker."""

from datetime import datetime, timedelta
import json
import logging
import os
from pathlib import Path
import time
from uuid import UUID

from portfolio_contracts import canonical_hash, utcnow
from portfolio_contracts.assets import ASSET_IDS, EQUITY_IDS
from portfolio_contracts.selection import LIVE_NAV_POLICY
from .ml import parse_manifest, read_artifact
from .publication_api import CredentialModelResolver, ModelResolutionUnavailable
from .publication_worker import CredentialMarketReader, PublicationQueue
from .runtime import sessions_from_env
from .selection_catalog import SelectionCatalog, UNIVERSE
from .selection_panel import SelectionDataError, SelectionPanel
from .selection_ready import check_equity_model_inputs, fit_index

HANDOFF = Path("/refresh/hybrid-automation/snapshot.json")
# Leave room for the overnight VPS stop and another four-hour refresh slot.
RENEW_BEFORE = timedelta(hours=14)


def approved_model(directory, panel, equities):
    resolver = CredentialModelResolver()
    epoch = panel.dates[fit_index(panel.decision_index)]
    rejected = {}
    for path in sorted(
        (directory / "ml-models").glob("*/*/*.approved.json"), reverse=True
    ):
        # File names discover candidates only. ML registry resolves the actual pin.
        identity = str(UUID(path.name.split(".")[0]))
        try:
            ref = resolver.resolve(identity)
        except ModelResolutionUnavailable:
            continue
        manifest = parse_manifest(read_artifact(directory, ref))
        if (
            manifest.schema_version != 5
            or manifest.status != "APPROVED"
            or manifest.demo
            or manifest.fit_epoch != epoch
        ):
            continue
        try:
            check_equity_model_inputs(manifest, panel, equities, panel.decision_index)
        except ValueError as error:
            rejected[identity] = str(error)
            continue
        return identity, ref
    for identity, reason in rejected.items():
        logging.warning(
            "Model %s at fit epoch %s failed compatibility: %s", identity, epoch, reason
        )
    raise ValueError(f"MODEL_REVIEW_OR_COMPATIBILITY_REQUIRED fit_epoch={epoch}")


def eligible_assets(panel, now):
    available = []
    issues = {}
    for asset in panel.ids:
        try:
            panel.project([asset], now)
            available.append(asset)
        except SelectionDataError as exc:
            issues[asset] = {"reason": exc.code, **exc.details}
    return available, issues


def enqueue(pin, directory, now):
    refreshed = datetime.fromisoformat(pin["refreshed_at"])
    age = now - refreshed
    if not timedelta(0) <= age < timedelta(hours=5):
        raise ValueError("REFRESH_OVERDUE")
    snapshot, observations = CredentialMarketReader().load(
        pin["snapshot_id"], pin["snapshot_hash"]
    )
    if snapshot["availability_policy"] != LIVE_NAV_POLICY or snapshot["max_age_days"] != 7:
        raise ValueError("WRONG_AVAILABILITY_POLICY")
    panel = SelectionPanel(
        snapshot, observations, expected_hash=pin["snapshot_hash"], now=now
    )
    available, issues = eligible_assets(panel, now)
    print(json.dumps({"snapshot": pin["snapshot_id"], "issues": issues}), flush=True)
    if not issues and set(available) == set(ASSET_IDS):
        expiry = panel.project(list(ASSET_IDS), now)["valid_until"]
        if expiry <= now + timedelta(hours=36):
            logging.warning("HYBRID_OBSERVATION_EXPIRY_RISK valid_until=%s", expiry)
    else:
        expiry = None
    equities = [asset for asset in available if asset in EQUITY_IDS]
    if not equities:
        raise ValueError("NO_FRESH_EQUITIES")
    catalog = SelectionCatalog(directory)
    # Preserve coverage even when the prior bundle used a different NAV policy.
    try:
        prior = catalog.latest()
    except (ValueError, FileNotFoundError):
        prior = None
    if prior:
        previous, old = catalog.load_resource(prior)
        if old.dates[old.decision_index] > panel.dates[panel.decision_index]:
            raise ValueError("OLDER_SNAPSHOT")
        if prior.snapshot_id == pin["snapshot_id"] and prior.model_bundle_id:
            if prior.provenance["snapshot_hash"] != pin["snapshot_hash"]:
                raise ValueError("SNAPSHOT_HASH_MISMATCH")
            if (
                prior.valid_until > now + RENEW_BEFORE
                or refreshed <= datetime.fromisoformat(previous["decision_at"])
            ):
                return None
            if pin.get("retry_assets") != [] or expiry is None:
                raise ValueError("RENEWAL_INCOMPLETE")
            if expiry <= prior.valid_until:
                raise ValueError("OBSERVATION_EXPIRY_LIMIT")
    if prior and prior.valid_until > now:
        prior_assets, _ = eligible_assets(old, now)
        lost = set(prior_assets) - set(available)
        if lost:
            raise ValueError("COVERAGE_REGRESSION " + ",".join(sorted(lost)))
    model_id, model = approved_model(directory, panel, equities)
    request = dict(
        snapshot_id=pin["snapshot_id"],
        snapshot_hash=pin["snapshot_hash"],
        approved_model_id=model_id,
        model=model,
        universe_id=UNIVERSE,
        max_age_days=7,
    )
    queue = PublicationQueue(sessions_from_env())
    # One intent per verified Market handoff, stable across retries and restarts.
    key = canonical_hash({"request": request, "refreshed_at": pin["refreshed_at"]})
    job = queue.enqueue("hybrid-auto:" + key, request)
    return job.id, queue


def main():
    done = None
    while True:
        try:
            if HANDOFF.exists():
                pin = json.loads(HANDOFF.read_text())
                if done != pin:
                    pending = enqueue(
                        pin, Path(os.environ["BUNDLE_DIRECTORY"]), utcnow()
                    )
                    if pending is None:
                        done = pin
                        time.sleep(60)
                        continue
                    job_id, queue = pending
                    for _ in range(120):
                        job = queue.get(job_id)
                        if job.status in {"FAILED", "SUCCEEDED"}:
                            print(
                                json.dumps(
                                    {
                                        "job_id": job_id,
                                        "status": job.status,
                                        "error": job.safe_error,
                                    }
                                ),
                                flush=True,
                            )
                            if job.status == "SUCCEEDED":
                                done = pin
                            break
                        time.sleep(2)
        except ValueError as error:
            logging.warning("Publication held: %s", str(error)[:160])
        except Exception as error:
            logging.error("Publication check failed (%s)", type(error).__name__)
        time.sleep(60)


if __name__ == "__main__":
    main()
