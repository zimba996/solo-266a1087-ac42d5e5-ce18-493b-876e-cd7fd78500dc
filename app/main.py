"""
FastAPI service: pick two MPEG-TS volumes from a local read-only directory,
validate them, and (only when both pass) join them with per-PID continuity
counter continuation. Also offers PES sampling: extract one zero-length-field
video PES from a single volume, gated by a range validation scan.

Endpoints
  GET  /                            health
  GET  /volumes                     list selectable .ts files in the source dir
  POST /check                       validate two volumes, report seams; no download
  POST /join                        validate then create a join job (no bytes yet)
  GET  /jobs/{job_id}               job status and recorded byte metrics
  GET  /jobs/{job_id}/download      stream the joined product (runs the join)
  POST /samples                     validate a PES range, create a sample job
  GET  /samples/{job_id}            sample job status and recorded byte metrics
  GET  /samples/{job_id}/download   stream the PES product (re-validates first)
"""

from __future__ import annotations

import os
import threading
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Generic, TypeVar

from fastapi import FastAPI, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from .mpegts import (
    PACKET_SIZE,
    MpegtsError,
    VolumeReport,
    compute_seams,
    join_volumes,
    validate_volume,
)
from .pes import PesScanReport, batched, extract_pes, scan_pes
from .scratch import ScratchLimitExceeded, ScratchSpool


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="TS_", env_file=".env", extra="ignore")

    source_dir: str = "/data/source"
    scratch_dir: str = "/data/scratch"
    # packets per streaming batch -> constant working memory regardless of
    # total volume length (default batch = 1024 packets = 192,512 bytes)
    chunk_packets: int = 1024
    job_history: int = 100


settings = Settings()
app = FastAPI(
    title="MPEG-TS two-volume validator/joiner",
    version="1.1.0",
    description=(
        "归档双卷 MPEG-TS 校验与接合服务：只接受 188 字节包，按 PID 做回绕连续计数，"
        "两卷均通过校验后才允许下载接合成品。另提供视频 PES 取样：凭卷名、视频 PID "
        "与首包原卷字节偏移提取长度字段为 0 的 PES，通过区间校验才可下载。"
    ),
)


# --------------------------------------------------------------------------- #
# job registry (constant-size, in-memory)
# --------------------------------------------------------------------------- #
@dataclass
class Job:
    id: str
    volume1: str
    volume2: str
    scratch_limit: int
    status: str = "ready"          # ready -> running -> completed / failed
    detail: str = ""
    size_bytes: int = 0
    source_bytes_read: int = 0
    scratch_peak_bytes: int = 0
    scratch_total_bytes: int = 0
    seams: list[dict[str, Any]] = field(default_factory=list)
    output_packet_count: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.id,
            "status": self.status,
            "detail": self.detail,
            "volume1": self.volume1,
            "volume2": self.volume2,
            "scratch_limit": self.scratch_limit,
            "size_bytes": self.size_bytes,
            "output_packet_count": self.output_packet_count,
            "source_bytes_read": self.source_bytes_read,
            "scratch_peak_bytes": self.scratch_peak_bytes,
            "scratch_total_bytes": self.scratch_total_bytes,
            "seams": self.seams,
            "download_url": f"/jobs/{self.id}/download",
        }


@dataclass
class SampleJob:
    """One validated PES sampling task (a single video PES from one volume)."""

    id: str
    volume: str
    pid: int
    offset: int                 # original volume byte offset of the first packet
    scratch_limit: int
    status: str = "ready"       # ready -> running -> completed / failed
    detail: str = ""
    end_offset: int = 0         # boundary packet offset (product stops before it)
    size_bytes: int = 0         # product PES bytes (header + payload)
    stream_id: int | None = None
    packet_count: int = 0       # packets in the validated range, boundary included
    source_bytes_read: int = 0
    scratch_peak_bytes: int = 0
    scratch_total_bytes: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.id,
            "status": self.status,
            "detail": self.detail,
            "volume": self.volume,
            "pid": self.pid,
            "offset": self.offset,
            "end_offset": self.end_offset,
            "stream_id": self.stream_id,
            "scratch_limit": self.scratch_limit,
            "size_bytes": self.size_bytes,
            "packet_count": self.packet_count,
            "source_bytes_read": self.source_bytes_read,
            "scratch_peak_bytes": self.scratch_peak_bytes,
            "scratch_total_bytes": self.scratch_total_bytes,
            "download_url": f"/samples/{self.id}/download",
        }


T = TypeVar("T")


class JobRegistry(Generic[T]):
    def __init__(self, max_jobs: int) -> None:
        self._lock = threading.Lock()
        self._jobs: dict[str, T] = {}
        self._order: deque[str] = deque()
        self._max = max_jobs

    def add(self, job: T) -> None:
        with self._lock:
            self._jobs[job.id] = job  # type: ignore[attr-defined]
            self._order.append(job.id)  # type: ignore[attr-defined]
            while len(self._order) > self._max:
                oldest = self._order.popleft()
                self._jobs.pop(oldest, None)

    def get(self, job_id: str) -> T | None:
        with self._lock:
            return self._jobs.get(job_id)


registry: JobRegistry[Job] = JobRegistry(settings.job_history)
sample_registry: JobRegistry[SampleJob] = JobRegistry(settings.job_history)


# --------------------------------------------------------------------------- #
# request models / helpers
# --------------------------------------------------------------------------- #
class VolumePair(BaseModel):
    volume1: str = Field(..., description="第一卷文件名（只读源目录内）")
    volume2: str = Field(..., description="第二卷文件名（只读源目录内）")


class JoinRequest(VolumePair):
    scratch_limit: int = Field(
        0,
        ge=0,
        description="额外暂存字节上限；0 表示不使用暂存文件，纯流式接合",
    )


class SampleRequest(BaseModel):
    volume: str = Field(..., description="卷文件名（只读源目录内）")
    pid: int = Field(..., ge=0, le=0x1FFF, description="视频 PID（十进制，0..8191）")
    offset: int = Field(
        ...,
        ge=0,
        description="该 PES 首包在原卷中的字节偏移（188 的整数倍）",
    )
    scratch_limit: int = Field(
        0,
        ge=0,
        description="额外暂存字节上限；0 表示不使用暂存文件，纯流式取样",
    )


def _resolve_source(name: str) -> str:
    """Resolve a bare filename inside the read-only source directory."""
    if not name or os.path.basename(name) != name:
        raise HTTPException(status_code=400, detail=f"非法文件名（仅接受目录内文件名）: {name!r}")
    path = os.path.join(settings.source_dir, name)
    if not os.path.isfile(path):
        raise HTTPException(status_code=404, detail=f"源目录中找不到文件: {name}")
    if not os.access(path, os.R_OK):
        raise HTTPException(status_code=403, detail=f"文件不可读: {name}")
    return path


def _run_check(volume1: str, volume2: str) -> tuple[VolumeReport, VolumeReport, list[dict]]:
    path1, path2 = _resolve_source(volume1), _resolve_source(volume2)
    if path1 == path2:
        raise HTTPException(status_code=400, detail="两卷必须是不同文件")

    # newline="" is irrelevant for binary; open strictly read-only
    with open(path1, "rb") as fh1, open(path2, "rb") as fh2:
        report1 = validate_volume(fh1, volume1, PACKET_SIZE * settings.chunk_packets)
        report2 = validate_volume(fh2, volume2, PACKET_SIZE * settings.chunk_packets)

    seams = compute_seams(report1, report2)
    return report1, report2, [s.as_dict() for s in seams]


# --------------------------------------------------------------------------- #
# endpoints
# --------------------------------------------------------------------------- #
@app.get("/")
def health() -> dict:
    return {
        "status": "ok",
        "source_dir": settings.source_dir,
        "scratch_dir": settings.scratch_dir,
        "packet_size": PACKET_SIZE,
        "chunk_packets": settings.chunk_packets,
    }


@app.get("/volumes")
def list_volumes() -> dict:
    try:
        entries = sorted(os.listdir(settings.source_dir))
    except FileNotFoundError:
        raise HTTPException(status_code=503, detail="源目录不存在")
    volumes = []
    for name in entries:
        full = os.path.join(settings.source_dir, name)
        if os.path.isfile(full) and name.lower().endswith(".ts"):
            volumes.append({"name": name, "size_bytes": os.path.getsize(full)})
    return {"source_dir": settings.source_dir, "volumes": volumes}


@app.post("/check")
def check_volumes(req: VolumePair) -> dict:
    r1, r2, seams = _run_check(req.volume1, req.volume2)
    return {
        "ok": r1.ok and r2.ok,
        "download_allowed": r1.ok and r2.ok,
        "volume1": r1.as_dict(),
        "volume2": r2.as_dict(),
        "seams": seams,
        "note": "本次仅校验，不提供下载；两卷均通过后调用 /join 与任务下载地址。",
    }


@app.post("/join")
def create_join(req: JoinRequest) -> dict:
    if 0 < req.scratch_limit < PACKET_SIZE:
        raise HTTPException(
            status_code=400,
            detail=f"scratch_limit 必须为 0 或不小于 {PACKET_SIZE} 字节",
        )

    r1, r2, seams = _run_check(req.volume1, req.volume2)
    if not (r1.ok and r2.ok):
        # 校验未通过：拒绝建立下载任务，原样回带问题清单
        raise HTTPException(
            status_code=409,
            detail={
                "message": "校验未通过，拒绝接合/下载",
                "volume1": r1.as_dict(include_pids=False),
                "volume2": r2.as_dict(include_pids=False),
            },
        )

    job = Job(
        id=uuid.uuid4().hex,
        volume1=req.volume1,
        volume2=req.volume2,
        scratch_limit=req.scratch_limit,
        size_bytes=r1.bytes_read + r2.bytes_read,
        seams=seams,
    )
    registry.add(job)
    return job.as_dict()


@app.get("/jobs/{job_id}")
def job_status(job_id: str) -> dict:
    job = registry.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    return job.as_dict()


@app.get("/jobs/{job_id}/download")
def download(job_id: str) -> StreamingResponse:
    job = registry.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    if job.status in ("running", "failed"):
        raise HTTPException(status_code=409, detail=f"任务当前状态: {job.status}")

    path1 = _resolve_source(job.volume1)
    path2 = _resolve_source(job.volume2)
    chunk_size = PACKET_SIZE * settings.chunk_packets
    batch_size = chunk_size
    if job.scratch_limit > 0:
        # keep each spooled batch within the configured budget
        batch_size = min(batch_size, (job.scratch_limit // PACKET_SIZE) * PACKET_SIZE)

    # Re-validate before any response header is sent, so failures surface as
    # a normal 4xx response instead of a half-streamed file.
    fh1 = open(path1, "rb")
    fh2 = open(path2, "rb")
    try:
        r1 = validate_volume(fh1, job.volume1, chunk_size)
        r2 = validate_volume(fh2, job.volume2, chunk_size)
        if not (r1.ok and r2.ok):
            job.status = "failed"
            job.detail = "下载前复检未通过"
            raise HTTPException(
                status_code=409,
                detail={
                    "message": "下载前复检未通过，拒绝接合",
                    "volume1": r1.as_dict(include_pids=False),
                    "volume2": r2.as_dict(include_pids=False),
                },
            )
        seams = compute_seams(r1, r2)
        job.source_bytes_read = r1.bytes_read + r2.bytes_read
        fh1.seek(0)
        fh2.seek(0)
    except BaseException:
        fh1.close()
        fh2.close()
        raise

    job.status = "running"
    job.detail = ""
    job.scratch_peak_bytes = 0
    job.scratch_total_bytes = 0
    packet_count = 0

    def generator():
        nonlocal packet_count
        spool = ScratchSpool(settings.scratch_dir, job.scratch_limit)
        batch = bytearray()
        try:
            for packet in join_volumes(fh1, fh2, seams, chunk_size):
                packet_count += 1
                batch.extend(packet)
                if len(batch) >= batch_size:
                    for block in spool.stage(bytes(batch)):
                        yield block
                    batch.clear()
            if batch:
                for block in spool.stage(bytes(batch)):
                    yield block
            for block in spool.remaining():
                yield block
        except (MpegtsError, ScratchLimitExceeded, OSError) as exc:
            job.status = "failed"
            job.detail = str(exc)
            return  # headers already sent; failure is recorded on the job record
        finally:
            spool.close()
            fh1.close()
            fh2.close()
            if job.status != "failed":
                job.status = "completed"
                job.detail = "接合完成"
            job.scratch_peak_bytes = spool.peak_bytes
            job.scratch_total_bytes = spool.total_bytes
            job.output_packet_count = packet_count

    filename = f"joined--{job.volume1}--{job.volume2}.ts"
    return StreamingResponse(
        generator(),
        media_type="video/mp2t",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Content-Length": str(job.size_bytes),
            "X-Job-Id": job.id,
            "X-Source-Bytes-Read": str(job.source_bytes_read),
        },
    )


# --------------------------------------------------------------------------- #
# PES sampling: extract one zero-length-field video PES from one volume
# --------------------------------------------------------------------------- #
def _run_sample_scan(volume: str, pid: int, offset: int) -> PesScanReport:
    """Resolve the volume and scan the requested PES range (validation pass)."""
    path = _resolve_source(volume)
    chunk_size = PACKET_SIZE * settings.chunk_packets
    with open(path, "rb") as fh:
        return scan_pes(fh, volume, pid, offset, chunk_size)


@app.post("/samples")
def create_sample(req: SampleRequest) -> dict:
    if req.offset % PACKET_SIZE != 0:
        raise HTTPException(
            status_code=400,
            detail=f"offset 必须是 {PACKET_SIZE} 的整数倍（188 字节包的起始位置）",
        )

    scan = _run_sample_scan(req.volume, req.pid, req.offset)
    if not scan.ok:
        # 区间校验未通过：拒绝建立下载任务，回带出错包的原卷偏移
        raise HTTPException(
            status_code=409,
            detail={
                "message": "取样校验未通过，拒绝取样/下载",
                "scan": scan.as_dict(),
            },
        )
    assert scan.end_offset is not None

    job = SampleJob(
        id=uuid.uuid4().hex,
        volume=req.volume,
        pid=req.pid,
        offset=req.offset,
        scratch_limit=req.scratch_limit,
        end_offset=scan.end_offset,
        size_bytes=scan.product_bytes,
        stream_id=scan.stream_id,
        packet_count=scan.packet_count,
    )
    sample_registry.add(job)
    return job.as_dict()


@app.get("/samples/{job_id}")
def sample_status(job_id: str) -> dict:
    job = sample_registry.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="取样任务不存在")
    return job.as_dict()


@app.get("/samples/{job_id}/download")
def download_sample(job_id: str) -> StreamingResponse:
    job = sample_registry.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="取样任务不存在")
    if job.status in ("running", "failed"):
        raise HTTPException(status_code=409, detail=f"任务当前状态: {job.status}")

    path = _resolve_source(job.volume)
    chunk_size = PACKET_SIZE * settings.chunk_packets
    batch_size = chunk_size
    if job.scratch_limit > 0:
        # keep every staged block within the configured budget
        batch_size = min(batch_size, job.scratch_limit)

    # Re-validate the range before any response header is sent, so a volume
    # that changed since task creation surfaces as a normal 409 instead of
    # a half-streamed file.
    fh = open(path, "rb")
    try:
        scan = scan_pes(fh, job.volume, job.pid, job.offset, chunk_size)
        if not scan.ok:
            job.status = "failed"
            job.detail = "下载前复检未通过"
            raise HTTPException(
                status_code=409,
                detail={
                    "message": "下载前复检未通过，拒绝取样",
                    "scan": scan.as_dict(),
                },
            )
        assert scan.end_offset is not None
        end_offset = scan.end_offset
        # bytes examined = validation scan + extraction pass over [start, end)
        job.source_bytes_read = scan.bytes_read + (end_offset - job.offset)
    except BaseException:
        fh.close()
        raise

    job.status = "running"
    job.detail = ""
    job.scratch_peak_bytes = 0
    job.scratch_total_bytes = 0

    def generator():
        spool = ScratchSpool(settings.scratch_dir, job.scratch_limit)
        try:
            stream = extract_pes(fh, job.pid, job.offset, end_offset, chunk_size)
            for block in batched(stream, batch_size):
                for out in spool.stage(block):
                    yield out
            for out in spool.remaining():
                yield out
        except (MpegtsError, ScratchLimitExceeded, OSError) as exc:
            job.status = "failed"
            job.detail = str(exc)
            return  # headers already sent; failure is recorded on the job record
        finally:
            spool.close()
            fh.close()
            if job.status != "failed":
                job.status = "completed"
                job.detail = "取样完成"
            job.scratch_peak_bytes = spool.peak_bytes
            job.scratch_total_bytes = spool.total_bytes

    filename = f"pes--{job.volume}--pid{job.pid:04x}--{job.offset}.pes"
    return StreamingResponse(
        generator(),
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Content-Length": str(scan.product_bytes),
            "X-Job-Id": job.id,
            "X-Source-Bytes-Read": str(job.source_bytes_read),
        },
    )
