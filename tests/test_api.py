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
from app.pes import extract_pes, scan_pes  # noqa: E402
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
    pes_manifest = {
        "video_pid": make_samples.VIDEO_PID,
        "audio_pid": make_samples.AUDIO_PID,
        "volumes": {
            "pes_interleaved.ts": make_samples.scenario_pes_interleaved(str(source)),
            "pes_defects.ts": make_samples.scenario_pes_defects(str(source)),
            "pes_unclosed.ts": make_samples.scenario_pes_unclosed(str(source)),
        },
    }
    server.settings.source_dir = str(source)
    server.settings.scratch_dir = str(scratch)
    with TestClient(server.app) as c:
        c.base_source = str(source)  # type: ignore[attr-defined]
        c.base_scratch = str(scratch)  # type: ignore[attr-defined]
        c.pes_manifest = pes_manifest  # type: ignore[attr-defined]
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


# --------------------------------------------------------------------------- #
# PES sampling
# --------------------------------------------------------------------------- #
VIDEO_PID = make_samples.VIDEO_PID


def _pes_start(client, volume, index):
    for pes in client.pes_manifest["volumes"][volume]["pes"]:
        if pes["index"] == index:
            return pes["start_offset"]
    raise KeyError((volume, index))


def _create_sample(client, volume, pid, offset, limit=0):
    return client.post(
        "/samples",
        json={"volume": volume, "pid": pid, "offset": offset, "scratch_limit": limit},
    )


def _write_source(client, name, data):
    path = os.path.join(client.base_source, name)
    with open(path, "wb") as fh:
        fh.write(data)
    return path


def test_sample_interleaved_header_spanning(client):
    # PES #1's 9-byte header spans its first two video packets (3 + 6 bytes)
    # and the range is interleaved with a second PID and null packets.
    offset = _pes_start(client, "pes_interleaved.ts", 1)
    r = _create_sample(client, "pes_interleaved.ts", VIDEO_PID, offset)
    assert r.status_code == 200, r.text
    job = r.json()
    assert job["size_bytes"] == 509
    assert job["stream_id"] == 0xE0
    assert job["end_offset"] == _pes_start(client, "pes_interleaved.ts", 2)

    r = client.get(job["download_url"])
    assert r.status_code == 200
    data = r.content
    assert len(data) == 509
    # product is exactly the original PES header + payload
    assert data[:6] == b"\x00\x00\x01\xe0\x00\x00"
    assert data == make_samples.pes_header() + make_samples.es_bytes(0x11, 500)

    status = client.get(f"/samples/{job['job_id']}").json()
    assert status["status"] == "completed"
    # bytes examined = validation scan + extraction pass over [start, end)
    expected_read = (job["end_offset"] - offset + PACKET_SIZE) + (
        job["end_offset"] - offset
    )
    assert status["source_bytes_read"] == expected_read
    assert status["scratch_peak_bytes"] == 0
    assert status["scratch_total_bytes"] == 0
    assert os.listdir(client.base_scratch) == []  # no file ever created


def test_sample_bounded_scratch_matches_zero_scratch(client):
    offset = _pes_start(client, "pes_interleaved.ts", 1)
    limit = 100  # deliberately not a multiple of 188
    r = _create_sample(client, "pes_interleaved.ts", VIDEO_PID, offset, limit=limit)
    assert r.status_code == 200, r.text
    job = r.json()
    r = client.get(job["download_url"])
    assert r.status_code == 200
    assert r.content == make_samples.pes_header() + make_samples.es_bytes(0x11, 500)
    status = client.get(f"/samples/{job['job_id']}").json()
    assert 0 < status["scratch_peak_bytes"] <= limit
    assert status["scratch_total_bytes"] == status["size_bytes"]
    assert os.listdir(client.base_scratch) == []  # segments released


def test_sample_defects_inside_range_refused_with_offsets(client):
    defects = {
        d["code"]: d
        for d in client.pes_manifest["volumes"]["pes_defects.ts"]["defects"]
    }
    for code, pes_index in (("bad_sync", 2), ("transport_error", 3), ("cc_gap", 4)):
        offset = _pes_start(client, "pes_defects.ts", pes_index)
        r = _create_sample(client, "pes_defects.ts", VIDEO_PID, offset)
        assert r.status_code == 409, (code, r.text)
        findings = r.json()["detail"]["scan"]["findings"]
        assert len(findings) == 1
        assert findings[0]["code"] == code
        assert findings[0]["offset"] == defects[code]["offset"]
        assert findings[0]["offset"] % PACKET_SIZE == 0


def test_sample_outside_defects_do_not_block(client):
    # PES #1 ends before the first defect, PES #5 starts after all of them.
    for pes_index, seed, es_len in ((1, 0x44, 275), (5, 0x88, 265)):
        offset = _pes_start(client, "pes_defects.ts", pes_index)
        r = _create_sample(client, "pes_defects.ts", VIDEO_PID, offset)
        assert r.status_code == 200, r.text
        job = r.json()
        r = client.get(job["download_url"])
        assert r.status_code == 200
        assert r.content == make_samples.pes_header() + make_samples.es_bytes(
            seed, es_len
        )


def test_sample_unclosed_reports_volume_end_offset(client):
    offset = _pes_start(client, "pes_unclosed.ts", 2)
    r = _create_sample(client, "pes_unclosed.ts", VIDEO_PID, offset)
    assert r.status_code == 409
    findings = r.json()["detail"]["scan"]["findings"]
    assert findings[0]["code"] == "unclosed_pes"
    end = client.pes_manifest["volumes"]["pes_unclosed.ts"]["volume_end_offset"]
    assert findings[0]["offset"] == end
    # the first, closed PES of the same volume samples fine
    r = _create_sample(
        client, "pes_unclosed.ts", VIDEO_PID, _pes_start(client, "pes_unclosed.ts", 1)
    )
    assert r.status_code == 200, r.text


def test_sample_truncated_tail_reports_partial_offset(client):
    vb = make_samples.VolumeBuilder()
    pes = make_samples.pes_header() + make_samples.es_bytes(0x01, 300)
    chunks = make_samples.split_chunks(pes, [184, -1])
    vb.add(make_samples.make_pes_packet(VIDEO_PID, 0, chunks[0], pusi=True))
    vb.add(make_samples.make_pes_packet(VIDEO_PID, 1, chunks[1]))
    tail_offset = vb.offset
    path = _write_source(client, "pes_tail.ts", vb.data() + b"\x47\x40" * 30)
    try:
        r = _create_sample(client, "pes_tail.ts", VIDEO_PID, 0)
        assert r.status_code == 409, r.text
        findings = r.json()["detail"]["scan"]["findings"]
        assert findings[0]["code"] == "truncated_tail"
        assert findings[0]["offset"] == tail_offset
    finally:
        os.unlink(path)


def test_sample_not_a_pes_start_rejected(client):
    # offset of a video continuation packet (no PUSI): PES#1 of pes_unclosed
    # spans offsets 0 (PUSI) and 2*188 (continuation, an audio packet sits
    # between them at 1*188)
    r = _create_sample(client, "pes_unclosed.ts", VIDEO_PID, 2 * PACKET_SIZE)
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["scan"]["findings"][0]["code"] == "not_pes_start"


def test_sample_wrong_pid_at_start_rejected(client):
    # offset 188 in pes_unclosed.ts carries the audio PID, not the video PID
    r = _create_sample(client, "pes_unclosed.ts", VIDEO_PID, PACKET_SIZE)
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["scan"]["findings"][0]["code"] == "not_pes_start"


def test_sample_bad_pes_headers_rejected(client):
    def one_pes_volume(header: bytes) -> bytes:
        vb = make_samples.VolumeBuilder()
        pes1 = header + make_samples.es_bytes(0x01, 100)
        pes2 = make_samples.pes_header() + make_samples.es_bytes(0x02, 10)
        vb.add(make_samples.make_pes_packet(VIDEO_PID, 0, pes1, pusi=True))
        vb.add(make_samples.make_pes_packet(VIDEO_PID, 1, pes2, pusi=True))
        return vb.data()

    cases = {
        "pes_len.ts": (make_samples.pes_header(0xE0, 1234), "pes_length_nonzero"),
        "pes_audio.ts": (make_samples.pes_header(0xC0, 0), "not_video_stream"),
        "pes_prefix.ts": (b"\x00\x00\x02\xe0\x00\x00\x80\x00\x00", "bad_pes_header"),
    }
    for name, (header, code) in cases.items():
        path = _write_source(client, name, one_pes_volume(header))
        try:
            r = _create_sample(client, name, VIDEO_PID, 0)
            assert r.status_code == 409, (name, r.text)
            assert r.json()["detail"]["scan"]["findings"][0]["code"] == code
        finally:
            os.unlink(path)


def test_sample_input_validation(client):
    # offset not a multiple of 188 -> 400
    assert _create_sample(client, "pes_interleaved.ts", VIDEO_PID, 189).status_code == 400
    # negative offset / pid out of range -> pydantic 422
    assert _create_sample(client, "pes_interleaved.ts", VIDEO_PID, -188).status_code == 422
    assert _create_sample(client, "pes_interleaved.ts", 8192, 0).status_code == 422
    # unknown volume -> 404
    assert _create_sample(client, "nope.ts", VIDEO_PID, 0).status_code == 404
    # path traversal -> 400
    assert _create_sample(client, "../etc/passwd", VIDEO_PID, 0).status_code == 400
    # offset beyond the volume end -> 409
    size = os.path.getsize(os.path.join(client.base_source, "pes_interleaved.ts"))
    r = _create_sample(client, "pes_interleaved.ts", VIDEO_PID, size)
    assert r.status_code == 409
    findings = r.json()["detail"]["scan"]["findings"]
    assert findings[0]["code"] == "start_offset_beyond_end"


def test_sample_download_revalidates(client):
    with open(os.path.join(client.base_source, "pes_interleaved.ts"), "rb") as fh:
        path = _write_source(client, "pes_recheck.ts", fh.read())
    try:
        offset = _pes_start(client, "pes_interleaved.ts", 1)
        r = _create_sample(client, "pes_recheck.ts", VIDEO_PID, offset)
        assert r.status_code == 200, r.text
        job = r.json()
        # corrupt a packet inside the sampled range after task creation
        with open(path, "r+b") as fh:
            fh.seek(offset + PACKET_SIZE)
            packet = bytearray(fh.read(PACKET_SIZE))
            packet[0] = 0x48  # break the sync byte
            fh.seek(offset + PACKET_SIZE)
            fh.write(packet)
        r = client.get(job["download_url"])
        assert r.status_code == 409
        assert r.json()["detail"]["scan"]["findings"][0]["code"] == "bad_sync"
        assert client.get(f"/samples/{job['job_id']}").json()["status"] == "failed"
    finally:
        os.unlink(path)


def test_sample_unknown_job_404(client):
    assert client.get("/samples/deadbeef").status_code == 404
    assert client.get("/samples/deadbeef/download").status_code == 404


def test_pes_sample_volumes_ts_level_cleanliness(client):
    # the defects volume fails a whole-volume check, yet its clean PES ranges
    # still sample (see test_sample_outside_defects_do_not_block)
    for name, expected in (
        ("pes_interleaved.ts", True),
        ("pes_unclosed.ts", True),
        ("pes_defects.ts", False),
    ):
        with open(os.path.join(client.base_source, name), "rb") as fh:
            report = validate_volume(fh, name)
        assert report.ok is expected, name


def test_sample_memory_does_not_grow_with_pes_length(tmp_path):
    def build(n_packets, path):
        vb = make_samples.VolumeBuilder()
        pes = make_samples.pes_header() + make_samples.es_bytes(
            0x01, n_packets * 184 - 9
        )
        cc = 0
        for i, chunk in enumerate(make_samples.split_chunks(pes, [184] * n_packets)):
            vb.add(make_samples.make_pes_packet(VIDEO_PID, cc, chunk, pusi=(i == 0)))
            cc = (cc + 1) & 0x0F
        # boundary packet: the next PES starts here
        vb.add(make_samples.make_pes_packet(VIDEO_PID, cc, make_samples.pes_header(), pusi=True))
        path.write_bytes(vb.data())

    small = tmp_path / "small_pes.ts"
    large = tmp_path / "large_pes.ts"
    build(50, small)
    build(5_000, large)

    def peak(path):
        tracemalloc.start()
        with open(path, "rb") as fh:
            rep = scan_pes(fh, path.name, VIDEO_PID, 0)
            assert rep.ok
            total = 0
            for piece in extract_pes(fh, VIDEO_PID, 0, rep.end_offset):
                total += len(piece)
            assert total == rep.product_bytes
        _, peak_bytes = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        return peak_bytes

    p_small = peak(small)
    p_large = peak(large)
    assert p_large < p_small * 3, (p_small, p_large)
