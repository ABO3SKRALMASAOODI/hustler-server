"""P0 #1355 (13 Dec 2026, project 6777, job 145264): a 75-minute film's proof
of 3,881 s was ended at the flat 900 s lease twice, and the box's own lease
answer was annotated with an idle Cloudflare executor's version."""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config      # noqa: E402
import remote      # noqa: E402


def test_a_proofs_lease_follows_the_seconds_it_renders():
    flat = config.cloudflare_timeout_for("preview_check")
    job = {"type": "preview_check", "payload": {"check_ranges": [[0.0, 3880.86]]}}
    assert remote._call_lease_s(job) == int(flat + 3880.86 * 2)
    # 1,650 s of proof took 659 s; 1,006 s took 621 s: the slowest rate fits.
    assert remote._call_lease_s(job) > 3880.86 * 0.65
    assert remote._call_lease_s({"type": "preview_check", "payload": {}}) == flat
    assert config.proof_lease_s([[0, 1e9], "bad", [1]]) == \
        config.cloudflare_timeout_for("preview")


@pytest.mark.parametrize("provider,noted", [("box", False), ("cloudflare", True)])
def test_a_box_failure_never_names_another_providers_version(monkeypatch, provider, noted):
    monkeypatch.setattr(remote, "check_executor_version",
                        lambda quiet=True: "running DIFFERENT code")
    job = {"id": 1, "type": "preview_check",
           "payload": {"execution_provider": provider}}
    with pytest.raises(Exception) as caught:
        remote._interpret_executor_data(
            {"error": "Box preview_check call exceeded its executor lease while "
                      "failed", "retryable": False}, job)
    assert ("DIFFERENT" in str(caught.value)) is noted
