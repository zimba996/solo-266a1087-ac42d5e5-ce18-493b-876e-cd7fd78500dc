#!/usr/bin/env python3
"""
Generate synthetic MPEG-TS sample volumes (188-byte packets) for the
validator/joiner service. All samples are fabricated locally; no real
broadcast content is involved.

Scenarios (each scenario = two volumes of the same fake programme):
  seam_wrap   good volumes whose per-PID CC wraps exactly at the seam
  volume_loss volume 2 contains an in-volume CC gap (and a duplicate)
  bad_tail    volume 2 ends with a truncated / bad-sync packet

PES sampling scenarios (single volumes, video PES with length field 0):
  pes_interleaved multi-PID interleave; first PES header spans two packets
  pes_defects     bad sync / TEI / CC jump each inside a different PES range
  pes_unclosed    last video PES never closed before the volume end

Usage:
  python scripts/make_samples.py <output_dir> [packets_per_volume]
"""

from __future__ import annotations

import json
import os
import sys

PACKET_SIZE = 188
SYNC = 0x47
NULL_PID = 0x1FFF
PROGRAM_PIDS = (0x0100, 0x0101)  # two fake elementary PIDs of one programme


def make_packet(pid: int, cc: int, *, payload: bool = True, afc: int | None = None) -> bytes:
    """Build one 188-byte TS packet with a legal header and stuffed payload."""
    if afc is None:
        afc = 1 if payload else 2  # 01 = payload only, 10 = adaptation only
    b1 = (pid >> 8) & 0x1F
    b2 = pid & 0xFF
    b3 = ((afc & 0x03) << 4) | (cc & 0x0F)
    header = bytes([SYNC, b1, b2, b3])

    if afc == 1:  # payload only
        body = bytes([0xFF]) * (PACKET_SIZE - 4)
    elif afc == 2:  # adaptation only: length must be 183
        body = bytes([183]) + bytes([0x00]) * (PACKET_SIZE - 5)
    elif afc == 3:  # adaptation (length 1) + payload
        body = bytes([1, 0x00]) + bytes([0xFF]) * (PACKET_SIZE - 6)
    else:
        raise ValueError(f"bad afc {afc}")
    packet = header + body
    assert len(packet) == PACKET_SIZE
    return packet


def make_null(cc: int = 0) -> bytes:
    return make_packet(NULL_PID, cc, payload=True)


def good_volume(start_cc: dict[int, int], count: int, *, inject_null_every: int = 7) -> bytes:
    """
    Build a healthy interleaved volume. `start_cc` gives each program PID its
    first payload CC; counters wrap mod 16. Null packets are interleaved and
    do not participate in any counter.
    """
    cc = dict(start_cc)
    out = bytearray()
    for i in range(count):
        for pid in PROGRAM_PIDS:
            out += make_packet(pid, cc[pid])
            cc[pid] = (cc[pid] + 1) & 0x0F
        if i % inject_null_every == 0:
            out += make_null()
    return bytes(out)


def final_cc(start_cc: dict[int, int], count: int) -> dict[int, int]:
    """Last CC each program PID reaches after `count` payload packets."""
    return {pid: (start + count - 1) & 0x0F for pid, start in start_cc.items()}


def next_cc(cc: dict[int, int]) -> dict[int, int]:
    return {pid: (v + 1) & 0x0F for pid, v in cc.items()}


def write(path: str, data: bytes) -> None:
    with open(path, "wb") as fh:
        fh.write(data)
    print(f"wrote {path} ({len(data)} bytes)")


def scenario_seam_wrap(out: str, n: int) -> None:
    # Volume 1 starts both PIDs at CC 0.
    v1_start = {pid: 0 for pid in PROGRAM_PIDS}
    v1 = good_volume(v1_start, n)
    # Volume 2 begins at the correct next CC per PID. Choose n so the seam
    # itself lands on a wrap (last v1 CC = 15 -> first v2 CC = 0).
    n_wrap = 16 - (n % 16)  # additional payload packets to reach ...15
    v1 = good_volume(v1_start, n + n_wrap)
    last = final_cc(v1_start, n + n_wrap)
    assert all(v == 15 for v in last.values()), last
    v2_start = next_cc(last)  # all zero -> seam wrap
    v2 = good_volume(v2_start, n)
    write(os.path.join(out, "seam_wrap_v1.ts"), v1)
    write(os.path.join(out, "seam_wrap_v2.ts"), v2)


def scenario_volume_loss(out: str, n: int) -> None:
    v1_start = {pid: 0 for pid in PROGRAM_PIDS}
    v1 = good_volume(v1_start, n)
    last = final_cc(v1_start, n)
    v2_start = next_cc(last)
    v2 = bytearray(good_volume(v2_start, n))

    # Locate four consecutive payload packets of the first programme PID by
    # scanning headers (null insertion shifts naive indices).
    target = PROGRAM_PIDS[0]
    hits: list[tuple[int, int]] = []  # (packet index, current CC)
    total = len(v2) // PACKET_SIZE
    for i in range(total):
        off = i * PACKET_SIZE
        pid = ((v2[off + 1] & 0x1F) << 8) | v2[off + 2]
        afc = (v2[off + 3] >> 4) & 0x03
        if pid == target and afc in (1, 3):
            hits.append((i, v2[off + 3] & 0x0F))
        if len(hits) == 4:
            break

    (idx_a, cc_a), (idx_b, cc_b), (idx_c, cc_c), _ = hits
    offset_b, offset_c = idx_b * PACKET_SIZE, idx_c * PACKET_SIZE

    # Packet B repeats A's CC -> cc_duplicate (A is untouched).
    v2[offset_b + 3] = (v2[offset_b + 3] & 0xF0) | (cc_a & 0x0F)
    # Packet C keeps its original CC, which now differs by 2 from B's
    # rewritten value -> cc_gap (simulated dropped packet).
    assert cc_c == (cc_b + 1) & 0x0F

    write(os.path.join(out, "volume_loss_v1.ts"), v1)
    write(os.path.join(out, "volume_loss_v2.ts"), bytes(v2))
    print(f"  injected cc_duplicate at byte offset {offset_b} and "
          f"cc_gap at {offset_c} (PID 0x{target:04X})")


def scenario_bad_tail(out: str, n: int) -> None:
    v1_start = {pid: 0 for pid in PROGRAM_PIDS}
    v1 = good_volume(v1_start, n)
    last = final_cc(v1_start, n)
    v2_start = next_cc(last)
    v2 = bytearray(good_volume(v2_start, n))

    # Truncate the final packet mid-way: file no longer consists of 188 blocks.
    truncated = bytes(v2[: -(PACKET_SIZE // 2)])
    write(os.path.join(out, "bad_tail_v1.ts"), v1)
    write(os.path.join(out, "bad_tail_v2.ts"), truncated)
    tail_offset = (len(truncated) // PACKET_SIZE) * PACKET_SIZE
    print(f"  injected truncated_tail at byte offset {tail_offset} "
          f"({len(truncated) - tail_offset} trailing bytes)")


def scenario_seam_reset(out: str, n: int) -> None:
    """
    Non-wrap seam: volume 2's counters were reset at split time (the exact
    situation that gets misreported as packet loss at the seam). The joiner
    must rewrite only volume 2's CCs to continue volume 1's sequence.
    """
    v1_start = {pid: 3 for pid in PROGRAM_PIDS}
    v1 = good_volume(v1_start, n)  # ends mid-range, no wrap
    last = final_cc(v1_start, n)
    assert all(v != 15 for v in last.values())
    v2_start = {pid: 0 for pid in PROGRAM_PIDS}  # reset at the split
    v2 = good_volume(v2_start, n)
    write(os.path.join(out, "seam_reset_v1.ts"), v1)
    write(os.path.join(out, "seam_reset_v2.ts"), v2)


# ---------------------------------------------------------------------------
# PES sampling scenarios
# ---------------------------------------------------------------------------
VIDEO_PID = 0x0100
AUDIO_PID = 0x0101


def make_pes_packet(pid: int, cc: int, payload: bytes, *, pusi: bool = False) -> bytes:
    """
    Build one 188-byte TS packet carrying `payload` (1..184 bytes). A full
    184-byte payload uses AFC=01; shorter payloads are padded to 188 with an
    adaptation field (AFC=11). `pusi` marks the first packet of a PES.
    """
    assert 0 < len(payload) <= PACKET_SIZE - 4
    b1 = ((pid >> 8) & 0x1F) | (0x40 if pusi else 0x00)
    b2 = pid & 0xFF
    if len(payload) == PACKET_SIZE - 4:
        afc = 1
        body = payload
    else:
        afc = 3
        adapt_len = PACKET_SIZE - 5 - len(payload)  # bytes after the length byte
        if adapt_len == 0:
            adaptation = bytes([0])
        else:
            adaptation = bytes([adapt_len, 0x00]) + bytes([0xFF]) * (adapt_len - 1)
        body = adaptation + payload
    b3 = ((afc & 0x03) << 4) | (cc & 0x0F)
    packet = bytes([SYNC, b1, b2, b3]) + body
    assert len(packet) == PACKET_SIZE
    return packet


def pes_header(stream_id: int = 0xE0, pes_length: int = 0) -> bytes:
    """9-byte PES header: prefix, stream_id, length field, no optional fields."""
    return (
        b"\x00\x00\x01"
        + bytes([stream_id & 0xFF])
        + pes_length.to_bytes(2, "big")
        + b"\x80\x00\x00"
    )


def es_bytes(seed: int, count: int) -> bytes:
    """Deterministic fake elementary-stream payload."""
    return bytes(((seed + i) & 0xFF) for i in range(count))


def split_chunks(data: bytes, sizes: list[int]) -> list[bytes]:
    """
    Split `data` into per-packet payloads. Sizes must cover it exactly; the
    last entry may be -1 meaning "the remainder".
    """
    chunks = []
    pos = 0
    for s in sizes:
        if s < 0:
            s = len(data) - pos
        chunk = data[pos : pos + s]
        assert 0 < len(chunk) <= PACKET_SIZE - 4, (s, len(data))
        chunks.append(chunk)
        pos += s
    assert pos == len(data), (pos, len(data))
    return chunks


class VolumeBuilder:
    """Append 188-byte packets while remembering named packet offsets."""

    def __init__(self) -> None:
        self.packets: list[bytes] = []
        self.labels: dict[str, int] = {}

    @property
    def offset(self) -> int:
        return len(self.packets) * PACKET_SIZE

    def add(self, packet: bytes, label: str | None = None) -> None:
        assert len(packet) == PACKET_SIZE
        if label is not None:
            self.labels[label] = self.offset
        self.packets.append(packet)

    def data(self) -> bytes:
        return b"".join(self.packets)


class _PesVolume:
    """Helper for the PES scenarios: per-PID CC state and packet emitters."""

    def __init__(self) -> None:
        self.vb = VolumeBuilder()
        self.vcc = [0]  # video continuity counter state
        self.acc = [0]  # audio continuity counter state

    def video(self, payload: bytes, *, pusi: bool = False, label: str | None = None) -> None:
        self.vb.add(make_pes_packet(VIDEO_PID, self.vcc[0], payload, pusi=pusi), label)
        self.vcc[0] = (self.vcc[0] + 1) & 0x0F

    def audio(self, label: str | None = None) -> None:
        self.vb.add(make_packet(AUDIO_PID, self.acc[0]), label)
        self.acc[0] = (self.acc[0] + 1) & 0x0F

    def null(self) -> None:
        self.vb.add(make_null())


def scenario_pes_interleaved(out: str) -> dict:
    """
    Clean volume: three video PES (length field 0) interleaved with a second
    PID and null packets. PES #1's 9-byte header spans its first two video
    packets (3 + 6 bytes). PES #3 is still open at the volume end -- every
    finite archive necessarily ends with an unclosed PES.
    """
    pv = _PesVolume()
    pes1 = pes_header() + es_bytes(0x11, 500)  # 509 bytes
    pes2 = pes_header() + es_bytes(0x22, 300)  # 309 bytes
    pes3 = pes_header() + es_bytes(0x33, 100)  # 109 bytes
    p1 = split_chunks(pes1, [3, 6, 184, 184, -1])  # header spans two packets
    p2 = split_chunks(pes2, [184, -1])
    p3 = split_chunks(pes3, [-1])

    pv.audio()
    pv.video(p1[0], pusi=True, label="pes1_start")
    pv.null()
    pv.audio()
    pv.video(p1[1])
    pv.audio()
    pv.video(p1[2])
    pv.null()
    pv.video(p1[3])
    pv.audio()
    pv.video(p1[4])
    pv.audio()
    pv.video(p2[0], pusi=True, label="pes2_start")
    pv.null()
    pv.video(p2[1])
    pv.audio()
    pv.video(p3[0], pusi=True, label="pes3_start")
    pv.audio()
    pv.null()

    data = pv.vb.data()
    write(os.path.join(out, "pes_interleaved.ts"), data)
    labels = pv.vb.labels
    print(f"  PES starts: #1 @{labels['pes1_start']} (header spans 2 packets), "
          f"#2 @{labels['pes2_start']}, #3 @{labels['pes3_start']} (unclosed)")
    return {
        "pes": [
            {"index": 1, "start_offset": labels["pes1_start"],
             "product_bytes": len(pes1),
             "note": "PES header spans the first two video packets (3+6 bytes)"},
            {"index": 2, "start_offset": labels["pes2_start"],
             "product_bytes": len(pes2)},
            {"index": 3, "start_offset": labels["pes3_start"],
             "product_bytes": len(pes3),
             "note": "unclosed: no following start packet before the volume end"},
        ],
    }


def scenario_pes_defects(out: str) -> dict:
    """
    Defective volume: a bad-sync packet, a TEI packet and a CC jump each sit
    inside a different PES range. Sampling a range covering a defect is
    refused with the defect's original offset; ranges before and after the
    defects still sample cleanly (defects outside the range never block).
    """
    pv = _PesVolume()
    pes = [
        pes_header() + es_bytes(0x44, 275),  # PES#1: 284 -> [184, 100]
        pes_header() + es_bytes(0x55, 225),  # PES#2: 234 -> [184, 50]
        pes_header() + es_bytes(0x66, 235),  # PES#3: 244 -> [184, 60]
        pes_header() + es_bytes(0x77, 245),  # PES#4: 254 -> [184, 70]
        pes_header() + es_bytes(0x88, 265),  # PES#5: 274 -> [184, 90]
        pes_header() + es_bytes(0x99, 111),  # PES#6: 120 -> [120]
    ]
    c = [split_chunks(p, [184, -1]) for p in pes[:5]] + [split_chunks(pes[5], [-1])]

    pv.video(c[0][0], pusi=True, label="pes1_start")
    pv.audio()
    pv.video(c[0][1])
    pv.video(c[1][0], pusi=True, label="pes2_start")
    pv.audio(label="bad_sync")              # sync byte corrupted below
    pv.video(c[1][1])
    pv.video(c[2][0], pusi=True, label="pes3_start")
    pv.video(c[2][1], label="tei")          # TEI flag set below
    pv.audio()
    pv.video(c[3][0], pusi=True, label="pes4_start")
    pv.video(c[3][1], label="cc_gap")       # CC rewritten 7 -> 8 below
    pv.null()
    pv.video(c[4][0], pusi=True, label="pes5_start")
    pv.audio()
    pv.video(c[4][1])
    pv.video(c[5][0], pusi=True, label="pes6_start")

    data = bytearray(pv.vb.data())
    bad_sync_off = pv.vb.labels["bad_sync"]
    data[bad_sync_off] = 0x48  # corrupt the sync byte
    tei_off = pv.vb.labels["tei"]
    data[tei_off + 1] |= 0x80  # transport_error_indicator
    gap_off = pv.vb.labels["cc_gap"]
    data[gap_off + 3] = (data[gap_off + 3] & 0xF0) | 0x08  # cc 7 -> 8

    write(os.path.join(out, "pes_defects.ts"), bytes(data))
    labels = pv.vb.labels
    print(f"  injected bad_sync @{bad_sync_off} (inside PES#2), "
          f"transport_error @{tei_off} (inside PES#3), "
          f"cc_gap @{gap_off} (inside PES#4)")
    return {
        "pes": [
            {"index": 1, "start_offset": labels["pes1_start"],
             "product_bytes": len(pes[0]), "sampling": "ok"},
            {"index": 2, "start_offset": labels["pes2_start"],
             "product_bytes": len(pes[1]), "sampling": "refused: bad_sync"},
            {"index": 3, "start_offset": labels["pes3_start"],
             "product_bytes": len(pes[2]), "sampling": "refused: transport_error"},
            {"index": 4, "start_offset": labels["pes4_start"],
             "product_bytes": len(pes[3]), "sampling": "refused: cc_gap"},
            {"index": 5, "start_offset": labels["pes5_start"],
             "product_bytes": len(pes[4]), "sampling": "ok"},
            {"index": 6, "start_offset": labels["pes6_start"],
             "product_bytes": len(pes[5]), "sampling": "refused: unclosed_pes"},
        ],
        "defects": [
            {"code": "bad_sync", "offset": bad_sync_off, "inside_pes": 2},
            {"code": "transport_error", "offset": tei_off, "inside_pes": 3},
            {"code": "cc_gap", "offset": gap_off, "inside_pes": 4},
        ],
    }


def scenario_pes_unclosed(out: str) -> dict:
    """
    The last video PES is never closed: the volume ends before the next
    payload-carrying start packet of the video PID. Sampling it reports the
    volume-end offset; the first PES samples normally.
    """
    pv = _PesVolume()
    pes1 = pes_header() + es_bytes(0xA0, 255)  # 264 -> [184, 80]
    pes2 = pes_header() + es_bytes(0xB0, 509)  # 518 -> [184, 184, 150]
    c1 = split_chunks(pes1, [184, -1])
    c2 = split_chunks(pes2, [184, 184, -1])

    pv.video(c1[0], pusi=True, label="pes1_start")
    pv.audio()
    pv.video(c1[1])
    pv.video(c2[0], pusi=True, label="pes2_start")
    pv.video(c2[1])
    pv.audio()
    pv.video(c2[2])

    data = pv.vb.data()
    write(os.path.join(out, "pes_unclosed.ts"), data)
    labels = pv.vb.labels
    print(f"  PES#2 @{labels['pes2_start']} unclosed; volume end @{len(data)}")
    return {
        "pes": [
            {"index": 1, "start_offset": labels["pes1_start"],
             "product_bytes": len(pes1), "sampling": "ok"},
            {"index": 2, "start_offset": labels["pes2_start"],
             "product_bytes": len(pes2), "sampling": "refused: unclosed_pes"},
        ],
        "volume_end_offset": len(data),
        "unclosed_pes": 2,
    }


def main() -> None:
    out = sys.argv[1] if len(sys.argv) > 1 else "samples"
    n = int(sys.argv[2]) if len(sys.argv) > 2 else 40
    os.makedirs(out, exist_ok=True)
    scenario_seam_wrap(out, n)
    scenario_seam_reset(out, n)
    scenario_volume_loss(out, n)
    scenario_bad_tail(out, n)
    manifest = {
        "video_pid": VIDEO_PID,
        "audio_pid": AUDIO_PID,
        "volumes": {
            "pes_interleaved.ts": scenario_pes_interleaved(out),
            "pes_defects.ts": scenario_pes_defects(out),
            "pes_unclosed.ts": scenario_pes_unclosed(out),
        },
    }
    path = os.path.join(out, "pes_manifest.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, indent=2, ensure_ascii=False)
    print(f"wrote {path}")


if __name__ == "__main__":
    main()
