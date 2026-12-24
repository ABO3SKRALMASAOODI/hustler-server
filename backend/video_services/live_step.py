"""The step an editor turn is inside right now, for the Studio (ticket #842).

A step row reaches the chat when its tool returns. The worker's heartbeat
names a longer step on the job row while it runs (worker/db.py
write_live_step: payload.live_step = {tool, claim, at}).
"""
from datetime import datetime, timezone


def _utc(value):
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def for_job(row):
    """{"step": {tool, at}} while this run of the job is inside it, else {}.

    A retry is a new claim and a resumed turn a new row with a copied payload:
    neither shows the step of the run before it."""
    step = row.get("live_step")
    if row.get("state") != "running" or not isinstance(step, dict):
        return {}
    tool, at = step.get("tool"), _utc(step.get("at"))
    created = _utc(row.get("created_at"))
    if not tool or at is None or step.get("claim") != row.get("total_claims") \
            or (created and at < created):
        return {}
    return {"step": {"tool": str(tool), "at": step["at"]}}
