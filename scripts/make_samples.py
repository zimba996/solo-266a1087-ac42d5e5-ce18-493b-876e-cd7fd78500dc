#!/usr/bin/env python3
"""
Generate synthetic MPEG-TS sample volumes (188-byte packets) for the
validator/joiner service. All samples are fabricated locally; no real
broadcast content is involved.

Scenarios (each scenario = two volumes of the same fake programme):
  seam_wrap   good volumes whose per-PID CC wraps exactly at the seam
  volume_loss volume 2 contains an in-volume CC gap (and a duplicate)
  bad_tail    volume 2 ends with a truncated / bad-sync packet

Usage:
  python scripts/make_samples.py <output_dir> [packets_per_volume]
"""

from __future__ import annotations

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


def main() -> None:
    out = sys.argv[1] if len(sys.argv) > 1 else "samples"
    n = int(sys.argv[2]) if len(sys.argv) > 2 else 40
    os.makedirs(out, exist_ok=True)
    scenario_seam_wrap(out, n)
    scenario_seam_reset(out, n)
    scenario_volume_loss(out, n)
    scenario_bad_tail(out, n)


if __name__ == "__main__":
    main()
