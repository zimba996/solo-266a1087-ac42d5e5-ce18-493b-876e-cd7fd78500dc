"""
End-to-end API tests using FastAPI's TestClient against the generated
samples. Run with:

  python -m pytest tests/ -v
"""

from __future__ import annotations

import io
import os
import sys
import tracemalloc

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import main as server  # noqa: E402
from app.mpegts import (  # noqa: E402
    NULL_PID,
    PACKET_SIZE,
    compute_seams,
    join_volumes,
    validate_volume,
)
from scripts import make_samples  # noqa: E402


@pytest.fixture(scope="session")
def client(tmp_path_factory):
    base = tmp_path_factory.mktemp("ts")
    source = base / "source"
    scratch = base / "scratch"
    source.mkdir()
    scratch.mkdir()
    make_samples.scenario_seam_wrap(str(source), 40)
    make_samples.scenario_seam_reset(str(source), 40)
    make_samples.scenario_volume_loss(str(source), 40)
    make_samples.scenario_bad_tail(str(source), 40)
    server.settings.source_dir = str(source)
    server.settings.scratch_dir = str(scratch)
    with TestClient(server.app) as c:
        c.base_source = str(source)  # type: ignore[attr-defined]
        c.base_scratch = str(scratch)  # type: ignore[attr-defined]
        yield c


# --------------------------------------------------------------------------- #
# listing / health / input validation
# --------------------------------------------------------------------------- #
def test_health_and_listing(client):
    r = client.get("/")
    assert r.status_code == 200
    assert r.json()["packet_size"] == 188

    r = client.get("/volumes")
    names = {v["name"] for v in r.json()["volumes"]}
    assert "seam_wrap_v1.ts" in names
    assert all(n.endswith(".ts") for n in names)


def test_path_traversal_rejected(client):
    r = client.post(
        "/check", json={"volume1": "../etc/passwd", "volume2": "x.ts"}
    )
    assert r.status_code == 400


def test_missing_file_rejected(client):
    r = client.post(
        "/check", json={"volume1": "nope_v1.ts", "volume2": "seam_wrap_v2.ts"}
    )
    assert r.status_code == 404


def test_same_file_rejected(client):
    r = client.post(
        "/check",
        json={"volume1": "seam_wrap_v1.ts", "volume2": "seam_wrap_v1.ts"},
    )
    assert r.status_code == 400


# --------------------------------------------------------------------------- #
# /check behaviour for the required scenarios
# --------------------------------------------------------------------------- #
def test_check_seam_wrap_ok_and_reports_seam(client):
    r = client.post(
        "/check",
        json={"volume1": "seam_wrap_v1.ts", "volume2": "seam_wrap_v2.ts"},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True and body["download_allowed"] is True
    seams = body["seams"]
    assert len(seams) == 2
    assert all(s["wraps"] for s in seams)
    assert {s["pid"] for s in seams} == {0x0100, 0x0101}
    # check endpoint never writes scratch
    assert os.listdir(client.base_scratch) == []


def test_check_volume_loss_reports_gap_and_duplicate(client):
    r = client.post(
        "/check",
        json={"volume1": "volume_loss_v1.ts", "volume2": "volume_loss_v2.ts"},
    )
    body = r.json()
    assert r.status_code == 200 and body["ok"] is False
    codes = sorted(f["code"] for f in body["volume2"]["findings"])
    assert codes == ["cc_duplicate", "cc_gap"]
    for f in body["volume2"]["findings"]:
        assert f["offset"] % PACKET_SIZE == 0
        assert f["pid"] == 0x0100


def test_check_bad_tail_reports_truncation(client):
    r = client.post(
        "/check",
        json={"volume1": "bad_tail_v1.ts", "volume2": "bad_tail_v2.ts"},
    )
    body = r.json()
    assert body["ok"] is False
    findings = body["volume2"]["findings"]
    assert len(findings) == 1 and findings[0]["code"] == "truncated_tail"
    assert findings[0]["offset"] == 15980


def test_join_refused_when_check_fails(client):
    r = client.post(
        "/join",
        json={
            "volume1": "bad_tail_v1.ts",
            "volume2": "bad_tail_v2.ts",
            "scratch_limit": 0,
        },
    )
    assert r.status_code == 409
    assert "拒绝" in r.json()["detail"]["message"]


def test_scratch_limit_validation(client):
    r = client.post(
        "/join",
        json={
            "volume1": "seam_wrap_v1.ts",
            "volume2": "seam_wrap_v2.ts",
            "scratch_limit": 100,
        },
    )
    assert r.status_code == 400
    r = client.post(
        "/join",
        json={
            "volume1": "seam_wrap_v1.ts",
            "volume2": "seam_wrap_v2.ts",
            "scratch_limit": -1,
        },
    )
    assert r.status_code == 422  # pydantic ge=0


# --------------------------------------------------------------------------- #
# downloads: zero scratch and bounded scratch
# --------------------------------------------------------------------------- #
def _join_and_download(client, v1, v2, limit):
    r = client.post("/join", json={"volume1": v1, "volume2": v2, "scratch_limit": limit})
    assert r.status_code == 200, r.text
    job = r.json()
    r = client.get(job["download_url"])
    assert r.status_code == 200
    assert r.headers["content-type"] == "video/mp2t"
    data = r.content
    status = client.get(f"/jobs/{job['job_id']}").json()
    return job, status, data


def test_join_zero_scratch_streams_and_records_metrics(client):
    _job, status, data = _join_and_download(
        client, "seam_wrap_v1.ts", "seam_wrap_v2.ts", 0
    )
    assert status["status"] == "completed"
    assert len(data) == status["size_bytes"]
    assert len(data) % PACKET_SIZE == 0
    # joined product itself must validate cleanly
    report = validate_volume(io.BytesIO(data), "joined")
    assert report.ok, report.findings
    # metrics
    assert status["source_bytes_read"] == len(data)
    assert status["scratch_peak_bytes"] == 0
    assert status["scratch_total_bytes"] == 0
    assert os.listdir(client.base_scratch) == []  # no file ever created


def test_join_bounded_scratch_peak_within_limit(client):
    limit = 188 * 8  # tiny budget: 8 packets per rolling segment
    _job, status, data = _join_and_download(
        client, "seam_reset_v1.ts", "seam_reset_v2.ts", limit
    )
    assert status["status"] == "completed"
    assert 0 < status["scratch_peak_bytes"] <= limit
    assert status["scratch_total_bytes"] == status["size_bytes"]
    # output content must be identical to the in-process joiner product
    with open(os.path.join(client.base_source, "seam_reset_v1.ts"), "rb") as f1, open(
        os.path.join(client.base_source, "seam_reset_v2.ts"), "rb"
    ) as f2:
        r1 = validate_volume(f1, "v1")
        r2 = validate_volume(f2, "v2")
        f1.seek(0)
        f2.seek(0)
        expected = b"".join(join_volumes(f1, f2, compute_seams(r1, r2)))
    assert data == expected
    assert os.listdir(client.base_scratch) == []  # segments released


def test_cc_rewrite_only_touches_volume2(client):
    _job, _status, data = _join_and_download(
        client, "seam_reset_v1.ts", "seam_reset_v2.ts", 0
    )
    with open(os.path.join(client.base_source, "seam_reset_v1.ts"), "rb") as f:
        v1 = f.read()
    assert data[: len(v1)] == v1  # volume 1 verbatim
    with open(os.path.join(client.base_source, "seam_reset_v2.ts"), "rb") as f:
        v2 = f.read()
    assert data[len(v1) :] != v2  # volume 2 CCs were rewritten


def test_unknown_job_404(client):
    assert client.get("/jobs/deadbeef").status_code == 404
    assert client.get("/jobs/deadbeef/download").status_code == 404


# --------------------------------------------------------------------------- #
# unit-level detection of the remaining defect classes
# --------------------------------------------------------------------------- #
def test_bad_sync_discontinuity_and_adaptation_length(tmp_path):
    packets = [make_samples.make_packet(0x100, 0)]
    bad = bytearray(make_samples.make_packet(0x100, 1))
    bad[0] = 0x48  # bad sync byte
    packets.append(bytes(bad))
    # discontinuity indicator: AFC=3, adaptation length 1, DI flag set
    di = bytearray(make_samples.make_packet(0x100, 2, afc=3))
    di[5] = 0x80
    packets.append(bytes(di))
    # bad adaptation length on an adaptation-only packet
    bad_af = bytearray(make_samples.make_packet(0x100, 3, afc=2))
    bad_af[4] = 10
    packets.append(bytes(bad_af))
    p = tmp_path / "x.ts"
    p.write_bytes(b"".join(packets))
    with open(p, "rb") as fh:
        report = validate_volume(fh, "x.ts")
    codes = {f.code for f in report.findings}
    assert {"bad_sync", "discontinuity_indicator", "bad_adaptation_length"} <= codes
    assert not report.ok


def test_null_packets_never_count(tmp_path):
    stream = b"".join(
        [
            make_samples.make_packet(0x100, 0),
            make_samples.make_null(5),
            make_samples.make_packet(0x100, 1),
            make_samples.make_null(9),
            make_samples.make_packet(0x100, 2),
        ]
    )
    p = tmp_path / "n.ts"
    p.write_bytes(stream)
    with open(p, "rb") as fh:
        report = validate_volume(fh, "n.ts")
    assert report.ok
    assert NULL_PID not in report.pids


def test_memory_does_not_grow_with_volume_length(tmp_path):
    # 100x more packets must not produce anywhere near 100x peak heap:
    # retained state is per-PID plus one chunk, independent of length.
    def build(packets_n, path):
        path.write_bytes(make_samples.good_volume({0x100: 0, 0x101: 0}, packets_n))

    small = tmp_path / "small.ts"
    large = tmp_path / "large.ts"
    build(200, small)
    build(20_000, large)

    def peak(path):
        tracemalloc.start()
        with open(path, "rb") as fh:
            rep = validate_volume(fh, path.name)
        _, peak_bytes = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        assert rep.ok
        return peak_bytes

    p_small = peak(small)
    p_large = peak(large)
    assert p_large < p_small * 3, (p_small, p_large)
