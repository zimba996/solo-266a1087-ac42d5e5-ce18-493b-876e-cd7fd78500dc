"""
Video PES sampling from a single MPEG-TS archive volume.

A sampling request names a volume, a video PID and the original volume byte
offset of the PES' first TS packet. The scan validates the half-open packet
range [start, boundary) plus the boundary packet itself:

  * the start packet must carry the PES start (PUSI set, payload present,
    payload begins a PES header with prefix 00 00 01, a video stream_id and
    a zero PES_packet_length field; the header may span several packets);
  * the PES ends where the next payload-carrying PUSI packet of the same PID
    begins -- that boundary packet is validated too but is not part of the
    product;
  * inside the range, any packet with a bad sync byte, and any target-PID
    packet with the transport error flag, an illegal adaptation structure or
    a continuity counter jump, aborts the scan with the offending packet's
    original volume offset;
  * a truncated tail packet aborts with the partial packet's offset, and
    reaching the volume end without a boundary aborts with the volume-end
    offset;
  * packets outside the range are never read, so defects elsewhere in the
    volume cannot block sampling.

The product is the concatenation of the original PES header and payload
bytes only (TS headers and adaptation fields are stripped). Scanning and
extraction stream in fixed-size chunks, so working memory is independent of
the sample length.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import BinaryIO, Iterator

from .mpegts import (
    PACKET_SIZE,
    Finding,
    MpegtsError,
    adaptation_fault,
    iter_packets,
    parse_header,
    payload_bounds,
)

PES_PREFIX = b"\x00\x00\x01"
PES_HEADER_MIN = 6  # prefix(3) + stream_id(1) + PES_packet_length(2)
VIDEO_STREAM_ID_MIN = 0xE0  # ISO 13818-1 video streams: 0xE0..0xEF
VIDEO_STREAM_ID_MAX = 0xEF


@dataclass
class PesScanReport:
    """Outcome of scanning one PES range inside a volume."""

    volume: str
    pid: int
    start_offset: int
    ok: bool = False
    bytes_read: int = 0          # source bytes examined by this scan
    packet_count: int = 0        # packets examined, boundary packet included
    target_packet_count: int = 0  # examined packets carrying the target PID
    end_offset: int | None = None  # boundary packet offset (product stops here)
    product_bytes: int = 0       # PES header + payload bytes in [start, end)
    stream_id: int | None = None
    findings: list[Finding] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "volume": self.volume,
            "pid": self.pid,
            "start_offset": self.start_offset,
            "ok": self.ok,
            "bytes_read": self.bytes_read,
            "packet_count": self.packet_count,
            "target_packet_count": self.target_packet_count,
            "end_offset": self.end_offset,
            "product_bytes": self.product_bytes,
            "stream_id": self.stream_id,
            "findings": [f.as_dict() for f in self.findings],
        }


def scan_pes(
    fh: BinaryIO,
    volume: str,
    pid: int,
    start_offset: int,
    chunk_size: int = PACKET_SIZE * 1024,
) -> PesScanReport:
    """
    Validate one video PES starting at `start_offset` and locate its end.

    Reads only the packet range [start_offset, boundary]; the first fatal
    defect aborts the scan (the download is refused anyway, one precise
    finding beats a long list). Never raises for content problems; I/O and
    usage errors still propagate.
    """
    if start_offset < 0 or start_offset % PACKET_SIZE != 0:
        raise MpegtsError("start_offset must be a non-negative multiple of 188")

    report = PesScanReport(volume=volume, pid=pid, start_offset=start_offset)

    def fail(code: str, offset: int, fpid: int | None, detail: str) -> PesScanReport:
        report.findings.append(Finding(code, offset, fpid, detail))
        return report

    fh.seek(start_offset)

    header_buf = bytearray()   # first PES_HEADER_MIN payload bytes, constant size
    header_ok = False
    last_cc: int | None = None

    for offset, packet in iter_packets(fh, chunk_size, base_offset=start_offset):
        report.bytes_read += len(packet)

        if len(packet) != PACKET_SIZE:
            return fail(
                "truncated_tail",
                offset,
                None,
                f"trailing partial packet: {len(packet)} bytes, expected {PACKET_SIZE}",
            )

        report.packet_count += 1
        hdr = parse_header(packet)

        if not hdr.sync_ok:
            return fail(
                "bad_sync",
                offset,
                None,
                f"sync byte 0x{packet[0]:02X}, expected 0x47",
            )

        if hdr.pid != pid:
            if offset == start_offset:
                return fail(
                    "not_pes_start",
                    offset,
                    hdr.pid,
                    f"packet at the given offset carries PID 0x{hdr.pid:04X}, "
                    f"not the requested PID 0x{pid:04X}",
                )
            # other PIDs interleaved in the range: only the sync word matters
            continue

        # ---- target PID checks (TEI, structure, continuity counter) ----
        report.target_packet_count += 1
        if hdr.tei:
            return fail(
                "transport_error",
                offset,
                hdr.pid,
                "transport_error_indicator set on target PID packet",
            )
        fault = adaptation_fault(hdr)
        if fault is not None:
            return fail(fault[0], offset, hdr.pid, fault[1])

        has_payload = hdr.adaptation in (1, 3)
        if last_cc is not None:
            if has_payload:
                if hdr.cc == last_cc:
                    return fail(
                        "cc_duplicate",
                        offset,
                        hdr.pid,
                        f"duplicate continuity counter {hdr.cc} (previous payload packet)",
                    )
                if hdr.cc != (last_cc + 1) & 0x0F:
                    return fail(
                        "cc_gap",
                        offset,
                        hdr.pid,
                        f"continuity counter jumped {last_cc} -> {hdr.cc}, "
                        f"expected {(last_cc + 1) & 0x0F}",
                    )
            elif hdr.cc != last_cc:
                return fail(
                    "cc_gap",
                    offset,
                    hdr.pid,
                    f"no-payload packet changed continuity counter "
                    f"{last_cc} -> {hdr.cc} (must hold)",
                )
        last_cc = hdr.cc

        is_start = offset == start_offset
        if is_start:
            if not hdr.pusi or not has_payload:
                return fail(
                    "not_pes_start",
                    offset,
                    hdr.pid,
                    "packet at the given offset does not start a PES "
                    "(payload_unit_start_indicator and payload required)",
                )
        elif hdr.pusi and has_payload:
            # end boundary: next payload-carrying start packet of this PID
            if not header_ok:
                return fail(
                    "bad_pes_header",
                    report.start_offset,
                    hdr.pid,
                    "PES header shorter than 6 bytes: next start packet arrived "
                    "before the length field could be read",
                )
            report.end_offset = offset
            report.ok = True
            return report

        if has_payload:
            bounds = payload_bounds(hdr)
            assert bounds is not None
            payload = packet[bounds[0] : bounds[1]]
            if not header_ok:
                need = PES_HEADER_MIN - len(header_buf)
                header_buf.extend(payload[:need])
                if len(header_buf) == PES_HEADER_MIN:
                    problem = _check_pes_header(header_buf)
                    if problem is not None:
                        return fail(problem[0], report.start_offset, hdr.pid, problem[1])
                    header_ok = True
                    report.stream_id = header_buf[3]
            report.product_bytes += len(payload)

    if report.packet_count == 0:
        volume_end = fh.seek(0, 2)  # report the real volume size in the message
        return fail(
            "start_offset_beyond_end",
            start_offset,
            None,
            f"start offset {start_offset} is beyond the volume end "
            f"({volume_end} bytes)",
        )
    # reached the volume end while the PES was still open
    return fail(
        "unclosed_pes",
        start_offset + report.bytes_read,
        pid,
        "volume ended before the next payload-carrying start packet of PID "
        f"0x{pid:04X}; PES is not closed",
    )


def _check_pes_header(header: bytes | bytearray) -> tuple[str, str] | None:
    """Validate the fixed 6-byte PES header start; returns (code, detail)."""
    if bytes(header[:3]) != PES_PREFIX:
        return (
            "bad_pes_header",
            f"payload does not begin with PES start code prefix 00 00 01 "
            f"(got {bytes(header[:3]).hex(' ')})",
        )
    stream_id = header[3]
    if not VIDEO_STREAM_ID_MIN <= stream_id <= VIDEO_STREAM_ID_MAX:
        return (
            "not_video_stream",
            f"stream_id 0x{stream_id:02X} is not a video stream "
            f"(0x{VIDEO_STREAM_ID_MIN:02X}..0x{VIDEO_STREAM_ID_MAX:02X})",
        )
    pes_length = (header[4] << 8) | header[5]
    if pes_length != 0:
        return (
            "pes_length_nonzero",
            f"PES_packet_length is {pes_length}, expected 0 (unbounded video PES)",
        )
    return None


def extract_pes(
    fh: BinaryIO,
    pid: int,
    start_offset: int,
    end_offset: int,
    chunk_size: int = PACKET_SIZE * 1024,
) -> Iterator[bytes]:
    """
    Yield the PES bytes (original header + payload) of the validated range
    [start_offset, end_offset): payloads of the target-PID packets only,
    TS headers and adaptation fields stripped. Streams in fixed chunks.

    Must only run after scan_pes passed; structural surprises mean the
    volume changed underneath us and surface as MpegtsError.
    """
    fh.seek(start_offset)
    for offset, packet in iter_packets(fh, chunk_size, base_offset=start_offset):
        if offset >= end_offset:
            break
        if len(packet) != PACKET_SIZE:
            raise MpegtsError("partial packet inside a validated PES range")
        hdr = parse_header(packet)
        if not hdr.sync_ok:
            raise MpegtsError(
                f"bad sync byte at offset {offset} in a validated PES range"
            )
        if hdr.pid != pid:
            continue
        bounds = payload_bounds(hdr)
        if bounds is None:
            continue  # adaptation-only packet: no payload bytes to emit
        yield bytes(packet[bounds[0] : bounds[1]])


def batched(stream: Iterator[bytes], batch_size: int) -> Iterator[bytes]:
    """
    Regroup a byte stream into blocks of at most `batch_size`. Every emitted
    block fits the caller's budget regardless of the incoming piece sizes,
    so a bounded scratch spool can never be overflowed by one chunk.
    """
    if batch_size <= 0:
        raise MpegtsError("batch_size must be positive")
    buf = bytearray()
    for piece in stream:
        view = memoryview(piece)
        while len(view) > 0:
            room = batch_size - len(buf)
            take = min(room, len(view))
            buf += view[:take]
            view = view[take:]
            if len(buf) == batch_size:
                yield bytes(buf)
                buf.clear()
    if buf:
        yield bytes(buf)
