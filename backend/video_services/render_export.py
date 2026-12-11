"""Pure render/export admission decisions.

This module never renders media. It decides whether immutable input should be
queued, reused, or rejected before a paid executor is launched.
"""


def export_edl_error(edl, validator, source_duration=None):
    """Return a deterministic timeline error before spending a render job."""
    try:
        validator(edl, source_duration)
        return None
    except Exception as exc:
        return str(exc)[:500]
