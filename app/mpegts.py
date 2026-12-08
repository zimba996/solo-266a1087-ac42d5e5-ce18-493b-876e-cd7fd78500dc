"""
MPEG-TS 188-byte packet parsing, per-volume validation and two-volume joining.

Streaming design:
  * files are read in fixed-size chunks (a whole multiple of 188 bytes), so
    working memory is bounded by one chunk regardless of volume length;
  * only per-PID state of constant size is retained
    (last/first continuity counter, packet counts);
  * the joiner rewrites continuity counters of the *second* volume only,
    one chunk at a time.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import BinaryIO, Iterator

PACKET_SIZE = 188
SYNC_BYTE = 0x47
NULL_PID = 0x1FFF
MAX_FINDINGS = 200  # cap reported findings so memory cannot grow with volume size


class MpegtsError(Exception):
    """Raised on unrecoverable streaming errors."""


@dataclass
class PacketHeader:
    sync_ok: bool
    tei: bool
    pusi: bool
    priority: bool
    pid: int
    scrambling: int
    adaptation: int  # adaptation_field_control, 0..3
    cc: int
    adaptation_length: int | None  # None when no adaptation field is present
    discontinuity: bool


@dataclass
class Finding:
    code: str
    offset: int
    pid: int | None
    detail: str

    def as_dict(self) -> dict:
        return {
            "code": self.code,
            "offset": self.offset,
            "pid": self.pid,
            "detail": self.detail,
        }


@dataclass
class PidState:
    first_cc: int | None = None
    first_cc_has_payload: bool = False
    last_cc: int | None = None
    last_has_payload: bool = False
    packets: int = 0


@dataclass
class VolumeReport:
    volume: str
    ok: bool
    bytes_read: int
    packet_count: int
    findings: list[Finding] = field(default_factory=list)
    findings_truncated: bool = False
    pids: dict[int, PidState] = field(default_factory=dict)

    def as_dict(self, include_pids: bool = True) -> dict:
        out = {
            "volume": self.volume,
            "ok": self.ok,
            "bytes_read": self.bytes_read,
            "packet_count": self.packet_count,
            "findings": [f.as_dict() for f in self.findings],
            "findings_truncated": self.findings_truncated,
        }
        if include_pids:
            out["pids"] = {
                str(pid): {
                    "first_cc": st.first_cc,
                    "first_cc_has_payload": st.first_cc_has_payload,
                    "last_cc": st.last_cc,
                    "last_has_payload": st.last_has_payload,
                    "packets": st.packets,
                }
                for pid, st in sorted(self.pids.items())
            }
        return out


def parse_header(packet: bytes) -> PacketHeader:
    """Parse the 4-byte TS header (and adaptation field length if present)."""
    sync_ok = packet[0] == SYNC_BYTE
    b1, b2, b3 = packet[1], packet[2], packet[3]
    tei = bool(b1 & 0x80)
    pusi = bool(b1 & 0x40)
    priority = bool(b1 & 0x20)
    pid = ((b1 & 0x1F) << 8) | b2
    scrambling = (b3 >> 6) & 0x03
    adaptation = (b3 >> 4) & 0x03
    cc = b3 & 0x0F

    adaptation_length: int | None = None
    discontinuity = False
    if adaptation in (2, 3):
        # AFC 2/3 => an adaptation field exists, its length byte sits at offset 4
        adaptation_length = packet[4]
        if adaptation_length > 0:
            # adaptation field flags at offset 5; length counts bytes after
            # the length byte itself, so a length >= 1 means flags are present
            discontinuity = bool(packet[5] & 0x80)

    return PacketHeader(
        sync_ok=sync_ok,
        tei=tei,
        pusi=pusi,
        priority=priority,
        pid=pid,
        scrambling=scrambling,
        adaptation=adaptation,
        cc=cc,
        adaptation_length=adaptation_length,
        discontinuity=discontinuity,
    )


def iter_packets(
    fh: BinaryIO, chunk_size: int = PACKET_SIZE * 1024, base_offset: int = 0
) -> Iterator[tuple[int, bytes | bytearray]]:
    """
    Yield (absolute byte offset, 188-byte packet) pairs.

    A final partial block is yielded as a short packet with its real offset
    so the caller can report a truncated tail. Fixed chunk size keeps memory
    bounded; offsets are derived from a running read counter, not seek().

    `base_offset` lets a caller seek to a 188-aligned position first and
    still receive offsets relative to the start of the volume.
    """
    if chunk_size <= 0 or chunk_size % PACKET_SIZE != 0:
        raise MpegtsError("chunk_size must be a positive multiple of 188")
    if base_offset < 0 or base_offset % PACKET_SIZE != 0:
        raise MpegtsError("base_offset must be a non-negative multiple of 188")

    position = base_offset
    carry = b""
    while True:
        chunk = fh.read(chunk_size)
        if not chunk:
            break
        data = carry + chunk
        total = len(data)
        full = total - (total % PACKET_SIZE)
        for off in range(0, full, PACKET_SIZE):
            yield position + off, data[off : off + PACKET_SIZE]
        position += full
        carry = data[full:]
        if len(carry) == PACKET_SIZE:  # safety: full block must never be carried
            yield position, carry
            position += PACKET_SIZE
            carry = b""
    if carry:
        yield position, carry


def adaptation_fault(hdr: PacketHeader) -> tuple[str, str] | None:
    """
    Structural check of the adaptation field control/length bytes.

    Returns a (finding_code, detail) tuple for the first fault, or None when
    the packet structure is legal. Shared by the whole-volume validator and
    the PES sampler so both apply identical structure rules.
    """
    # adaptation_field_control == 0 is reserved for future use (ISO 13818-1)
    if hdr.adaptation == 0:
        return (
            "reserved_adaptation_control",
            "adaptation_field_control value 0 is reserved",
        )
    if hdr.adaptation in (2, 3):
        assert hdr.adaptation_length is not None
        max_len = PACKET_SIZE - 5  # bytes after the 4 header bytes + length byte
        if hdr.adaptation_length > max_len:
            return (
                "bad_adaptation_length",
                f"adaptation_field_length {hdr.adaptation_length} exceeds {max_len}",
            )
        if hdr.adaptation == 2 and hdr.adaptation_length != max_len:
            # adaptation-only packets must consume the whole remaining 183 bytes
            return (
                "bad_adaptation_length",
                "adaptation-only packet (AFC=10) must use adaptation_field_length=183, "
                f"got {hdr.adaptation_length}",
            )
        if hdr.adaptation == 3 and hdr.adaptation_length == max_len:
            # AFC=11 promises a payload, but length 183 leaves room for none
            return (
                "bad_adaptation_length",
                "payload+adaptation packet (AFC=11) leaves no room for payload "
                "(adaptation_field_length=183)",
            )
    return None


def payload_bounds(hdr: PacketHeader) -> tuple[int, int] | None:
    """
    Byte range (start, end) of the payload inside one packet, or None when
    the packet carries no payload. Assumes the structure is legal (run
    adaptation_fault first); AFC=3 keeps at least one payload byte.
    """
    if hdr.adaptation == 1:
        return (4, PACKET_SIZE)
    if hdr.adaptation == 3:
        assert hdr.adaptation_length is not None
        return (5 + hdr.adaptation_length, PACKET_SIZE)
    return None


def validate_volume(
    fh: BinaryIO, volume_name: str, chunk_size: int = PACKET_SIZE * 1024
) -> VolumeReport:
    """
    Validate one TS volume, streaming it from start to end.

    Detects: bad sync byte, invalid/impossible adaptation field length,
    reserved adaptation_field_control, discontinuity indicator, in-volume
    CC jump/duplicate per PID (wrap-aware), and truncated tail packet.
    """
    report = VolumeReport(volume=volume_name, ok=True, bytes_read=0, packet_count=0)
    pids: dict[int, PidState] = {}
    findings = report.findings

    def add(code: str, offset: int, pid: int | None, detail: str) -> None:
        if len(findings) < MAX_FINDINGS:
            findings.append(Finding(code, offset, pid, detail))
        else:
            report.findings_truncated = True
        report.ok = False

    for offset, packet in iter_packets(fh, chunk_size):
        report.bytes_read += len(packet)

        if len(packet) != PACKET_SIZE:
            add(
                "truncated_tail",
                offset,
                None,
                f"trailing partial packet: {len(packet)} bytes, expected {PACKET_SIZE}",
            )
            continue

        report.packet_count += 1
        hdr = parse_header(packet)

        if not hdr.sync_ok:
            add(
                "bad_sync",
                offset,
                None,
                f"sync byte 0x{packet[0]:02X}, expected 0x{SYNC_BYTE:02X}",
            )
            continue

        # adaptation field control/length structure (shared rules)
        fault = adaptation_fault(hdr)
        if fault is not None:
            add(fault[0], offset, hdr.pid, fault[1])

        if hdr.discontinuity:
            add(
                "discontinuity_indicator",
                offset,
                hdr.pid,
                "adaptation field discontinuity_indicator set",
            )

        if hdr.pid == NULL_PID:
            # null packets carry no meaningful CC; never counted
            continue

        st = pids.get(hdr.pid)
        if st is None:
            st = PidState()
            pids[hdr.pid] = st
            st.first_cc = hdr.cc
            st.first_cc_has_payload = hdr.adaptation in (1, 3)
        else:
            has_payload = hdr.adaptation in (1, 3)
            if has_payload:
                # payload packets: CC must increment mod 16, equal value = duplicate
                if hdr.cc == st.last_cc:
                    add(
                        "cc_duplicate",
                        offset,
                        hdr.pid,
                        f"duplicate continuity counter {hdr.cc} (previous payload packet)",
                    )
                elif hdr.cc != (st.last_cc + 1) & 0x0F:
                    expected = (st.last_cc + 1) & 0x0F
                    add(
                        "cc_gap",
                        offset,
                        hdr.pid,
                        f"continuity counter jumped {st.last_cc} -> {hdr.cc}, expected {expected}",
                    )
            else:
                # no-payload packets keep the same CC as the preceding packet
                if hdr.cc != st.last_cc:
                    add(
                        "cc_gap",
                        offset,
                        hdr.pid,
                        f"no-payload packet changed continuity counter "
                        f"{st.last_cc} -> {hdr.cc} (must hold)",
                    )

        st.packets += 1
        st.last_cc = hdr.cc
        st.last_has_payload = hdr.adaptation in (1, 3)

    report.pids = pids
    return report


@dataclass
class SeamInfo:
    pid: int
    volume1_last_cc: int
    volume2_first_cc: int
    delta: int
    wraps: bool
    volume2_first_has_payload: bool

    def as_dict(self) -> dict:
        return {
            "pid": self.pid,
            "volume1_last_cc": self.volume1_last_cc,
            "volume2_first_cc": self.volume2_first_cc,
            "delta": self.delta,
            "wraps": self.wraps,
            "volume2_first_has_payload": self.volume2_first_has_payload,
        }


def compute_seams(r1: VolumeReport, r2: VolumeReport) -> list[SeamInfo]:
    """
    Compute, for every PID present in both volumes, the offset that must be
    added to volume 2's CCs so they continue volume 1's sequence:

      * volume 2's first packet of the PID carries a payload:
        its rewritten CC must be (volume1_last + 1) mod 16;
      * it carries no payload (adaptation-only):
        its rewritten CC must hold at volume1_last.

    PIDs appearing only in volume 2 need no rewrite (delta 0).
    """
    seams: list[SeamInfo] = []
    for pid, st1 in r1.pids.items():
        st2 = r2.pids.get(pid)
        if st2 is None or st1.last_cc is None or st2.first_cc is None:
            continue
        if st2.first_cc_has_payload:
            target = (st1.last_cc + 1) & 0x0F
        else:
            target = st1.last_cc
        delta = (target - st2.first_cc) & 0x0F
        wraps = st2.first_cc_has_payload and st1.last_cc == 15 and st2.first_cc == 0
        seams.append(
            SeamInfo(
                pid=pid,
                volume1_last_cc=st1.last_cc,
                volume2_first_cc=st2.first_cc,
                delta=delta,
                wraps=wraps,
                volume2_first_has_payload=st2.first_cc_has_payload,
            )
        )
    return seams


def join_volumes(
    fh1: BinaryIO,
    fh2: BinaryIO,
    seams: list[SeamInfo],
    chunk_size: int = PACKET_SIZE * 1024,
) -> Iterator[bytearray]:
    """
    Stream volume 1 untouched, then stream volume 2 rewriting CC values only
    for PIDs that continue a volume-1 sequence (non-zero delta). Null packets
    are never rewritten. Yields mutable bytearray chunks of ~chunk_size.
    """
    delta_by_pid = {s.pid: s.delta for s in seams if s.delta != 0}

    # ---- pass 1: volume 1 emitted verbatim ----
    for _offset, packet in iter_packets(fh1, chunk_size):
        if len(packet) != PACKET_SIZE:
            raise MpegtsError("volume 1 contains a partial packet; re-run /check")
        yield bytearray(packet)

    # ---- pass 2: volume 2 with per-PID CC continuation ----
    for _offset, packet in iter_packets(fh2, chunk_size):
        if len(packet) != PACKET_SIZE:
            raise MpegtsError("volume 2 contains a partial packet; re-run /check")
        chunk = bytearray(packet)
        hdr = parse_header(chunk)
        if hdr.sync_ok and hdr.pid != NULL_PID:
            delta = delta_by_pid.get(hdr.pid)
            if delta:
                chunk[3] = (chunk[3] & 0xF0) | ((hdr.cc + delta) & 0x0F)
        yield chunk
