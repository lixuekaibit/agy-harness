#!/usr/bin/env python3
"""Local orchestrator for resilient Google Colab image upscaling.

Uses `colab --auth=adc` (avoiding macOS login keychain prompts) and adds:
- GPU allocation with configurable retry interval and fallback GPUs
- Serialized session keep-alive heartbeat thread
- Local and remote disk capacity protection
- SHA-256 verified chunked upload and download with resume support
- Guaranteed VM teardown via `colab --auth=adc stop` unless explicitly kept
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
REMOTE_WORKER_PATH = SCRIPT_DIR / "remote_upscale_worker.py"
REMOTE_WORK_ROOT = "/content/upscale_work"

RESOLUTION_PRESETS: Dict[str, int] = {
    "2k": 2560,
    "4k": 3840,
    "6k": 6144,
    "8k": 7680,
}


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path, buf_size: int = 1024 * 1024) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(buf_size)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def compute_target_size(orig_w: int, orig_h: int, resolution: str, resize_mode: str = "aspect") -> Tuple[int, int]:
    s = resolution.strip().lower()
    if s in RESOLUTION_PRESETS:
        long_edge = RESOLUTION_PRESETS[s]
        scale = long_edge / max(orig_w, orig_h)
        w = max(1, round(orig_w * scale))
        h = max(1, round(orig_h * scale))
        return (w, long_edge) if orig_h >= orig_w else (long_edge, h)
    if "x" in s:
        rw_s, rh_s = s.split("x", 1)
        rw, rh = int(rw_s.strip()), int(rh_s.strip())
        if rw <= 0 or rh <= 0:
            raise ValueError(f"Invalid resolution: {resolution!r}")
        if resize_mode in ("cover", "stretch"):
            return (rw, rh)
        scale = min(rw / orig_w, rh / orig_h)
        return (max(1, round(orig_w * scale)), max(1, round(orig_h * scale)))
    long_edge = int(s)
    if long_edge <= 0:
        raise ValueError(f"Invalid resolution: {resolution!r}")
    scale = long_edge / max(orig_w, orig_h)
    w = max(1, round(orig_w * scale))
    h = max(1, round(orig_h * scale))
    return (w, long_edge) if orig_h >= orig_w else (long_edge, h)


def inspect_image_dimensions(path: Path) -> Tuple[Optional[int], Optional[int], str]:
    with path.open("rb") as f:
        head = f.read(32)
        # PNG
        if head[:8] == b"\x89PNG\r\n\x1a\n" and len(head) >= 24:
            w, h = struct.unpack(">II", head[16:24])
            return w, h, "png"
        # GIF
        if head[:6] in (b"GIF87a", b"GIF89a") and len(head) >= 10:
            w, h = struct.unpack("<HH", head[6:10])
            return w, h, "gif"
        # JPEG
        if head[:2] == b"\xff\xd8":
            f.seek(2)
            while True:
                marker_start = f.read(1)
                if not marker_start:
                    break
                if marker_start != b"\xff":
                    continue
                marker = f.read(1)
                while marker == b"\xff":
                    marker = f.read(1)
                if not marker:
                    break
                m = marker[0]
                if m in (0xD8, 0xD9) or (0xD0 <= m <= 0xD7):
                    continue
                seg_len_bytes = f.read(2)
                if len(seg_len_bytes) < 2:
                    break
                seg_len = struct.unpack(">H", seg_len_bytes)[0]
                if m in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                    sof = f.read(5)
                    if len(sof) == 5:
                        h, w = struct.unpack(">HH", sof[1:5])
                        return w, h, "jpeg"
                    break
                f.seek(max(0, seg_len - 2), os.SEEK_CUR)
            return None, None, "jpeg"

    # macOS sips fallback for WEBP/HEIC/TIFF
    if sys.platform == "darwin" and shutil.which("sips"):
        proc = subprocess.run(
            ["sips", "-g", "pixelWidth", "-g", "pixelHeight", "-g", "format", str(path)],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode == 0:
            w = h = None
            fmt = path.suffix.lstrip(".").lower() or "unknown"
            for line in proc.stdout.splitlines():
                if "pixelWidth:" in line:
                    w = int(line.split(":", 1)[1].strip())
                elif "pixelHeight:" in line:
                    h = int(line.split(":", 1)[1].strip())
                elif "format:" in line:
                    fmt = line.split(":", 1)[1].strip()
            return w, h, fmt
    return None, None, path.suffix.lstrip(".").lower() or "unknown"


def ensure_local_disk_space(target_dir: Path, min_free_bytes: int, stage: str = "download") -> int:
    target_dir.mkdir(parents=True, exist_ok=True)
    free_bytes = shutil.disk_usage(target_dir).free
    if free_bytes < min_free_bytes:
        raise RuntimeError(
            f"LOCAL_DISK_SPACE_ERROR at stage={stage}: "
            f"free={free_bytes / (1024 ** 3):.2f} GB < required={min_free_bytes / (1024 ** 3):.2f} GB"
        )
    return free_bytes


class KeepAliveManager:
    """Serialized background heartbeat thread for keeping a Colab session alive."""

    def __init__(self, transport: "ColabTransport", session: str, interval_sec: float = 60.0) -> None:
        self.transport = transport
        self.session = session
        self.interval_sec = max(1.0, float(interval_sec))
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.beat_count = 0
        self.skipped_busy_count = 0
        self.last_error: str = ""

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._loop, name=f"keepalive-{self.session}", daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        while not self._stop_event.wait(self.interval_sec):
            acquired = self.transport.lock.acquire(blocking=False)
            if not acquired:
                self.skipped_busy_count += 1
                continue
            try:
                ok, msg = self.transport.ping_unlocked(self.session)
                if ok:
                    self.beat_count += 1
                    print(f"[keepalive] Session {self.session} alive (beat #{self.beat_count})", flush=True)
                else:
                    self.last_error = msg
                    print(f"[keepalive] Warning: ping failed for {self.session}: {msg}", flush=True)
            except Exception as exc:
                self.last_error = str(exc)
                print(f"[keepalive] Warning: exception for {self.session}: {exc}", flush=True)
            finally:
                self.transport.lock.release()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=5.0)


class ColabTransport:
    """Abstract interface for Colab operations (real CLI or mock in self-test)."""

    def __init__(self) -> None:
        self.lock = threading.Lock()

    def new_session(self, session: str, gpu: str) -> Tuple[bool, str]:
        raise NotImplementedError

    def ping_unlocked(self, session: str) -> Tuple[bool, str]:
        raise NotImplementedError

    def install(self, session: str, packages: List[str]) -> None:
        raise NotImplementedError

    def exec_code(self, session: str, code: str, timeout: int = 300) -> str:
        raise NotImplementedError

    def exec_file(self, session: str, script_path: Path, timeout: int = 3600) -> str:
        raise NotImplementedError

    def upload_file(self, session: str, local_path: Path, remote_path: str, timeout: int = 180) -> None:
        raise NotImplementedError

    def download_file(self, session: str, remote_path: str, local_path: Path, timeout: int = 180) -> None:
        raise NotImplementedError

    def stop_session(self, session: str) -> None:
        raise NotImplementedError

    def list_sessions(self) -> str:
        raise NotImplementedError


class ColabCLITransport(ColabTransport):
    """Concrete transport backed by `colab --auth=adc`."""

    def __init__(self, colab_bin: str = "colab", auth_mode: str = "adc") -> None:
        super().__init__()
        self.colab_bin = colab_bin
        self.auth_mode = auth_mode

    def _base_cmd(self) -> List[str]:
        return [self.colab_bin, f"--auth={self.auth_mode}"]

    def _run_unlocked(
        self,
        args: List[str],
        *,
        input_text: Optional[str] = None,
        timeout: int = 300,
        stream: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        cmd = self._base_cmd() + args
        if not stream:
            return subprocess.run(
                cmd,
                input=input_text,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE if input_text is not None else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        if input_text is not None and proc.stdin is not None:
            proc.stdin.write(input_text)
            proc.stdin.close()
        lines: List[str] = []
        assert proc.stdout is not None
        for line in proc.stdout:
            sys.stdout.write(line)
            sys.stdout.flush()
            lines.append(line)
        rc = proc.wait(timeout=timeout)
        return subprocess.CompletedProcess(cmd, rc, stdout="".join(lines), stderr="")

    def new_session(self, session: str, gpu: str) -> Tuple[bool, str]:
        with self.lock:
            proc = self._run_unlocked(["new", "-s", session, "--gpu", gpu], timeout=240)
        out = (proc.stdout or "") + (proc.stderr or "")
        return (proc.returncode == 0, out.strip())

    def ping_unlocked(self, session: str) -> Tuple[bool, str]:
        proc = self._run_unlocked(["status", "-s", session], timeout=30)
        out = ((proc.stdout or "") + (proc.stderr or "")).strip()
        return (proc.returncode == 0, out)

    def install(self, session: str, packages: List[str]) -> None:
        with self.lock:
            proc = self._run_unlocked(["install", "-s", session] + packages, timeout=300, stream=True)
        if proc.returncode != 0:
            raise RuntimeError(f"colab install failed (rc={proc.returncode}): {proc.stdout}")

    def exec_code(self, session: str, code: str, timeout: int = 300) -> str:
        with self.lock:
            proc = self._run_unlocked(["exec", "-s", session], input_text=code, timeout=timeout)
        if proc.returncode != 0:
            raise RuntimeError(f"colab exec failed (rc={proc.returncode}): {proc.stdout}\n{proc.stderr}")
        return proc.stdout

    def exec_file(self, session: str, script_path: Path, timeout: int = 3600) -> str:
        with self.lock:
            proc = self._run_unlocked(["exec", "-s", session, "-f", str(script_path)], timeout=timeout, stream=True)
        if proc.returncode != 0:
            raise RuntimeError(f"colab exec -f {script_path.name} failed (rc={proc.returncode})")
        return proc.stdout

    def upload_file(self, session: str, local_path: Path, remote_path: str, timeout: int = 180) -> None:
        with self.lock:
            proc = self._run_unlocked(["upload", "-s", session, str(local_path), remote_path], timeout=timeout)
        if proc.returncode != 0:
            raise RuntimeError(f"colab upload failed (rc={proc.returncode}): {proc.stdout}\n{proc.stderr}")

    def download_file(self, session: str, remote_path: str, local_path: Path, timeout: int = 180) -> None:
        with self.lock:
            proc = self._run_unlocked(["download", "-s", session, remote_path, str(local_path)], timeout=timeout)
        if proc.returncode != 0:
            raise RuntimeError(f"colab download failed (rc={proc.returncode}): {proc.stdout}\n{proc.stderr}")

    def stop_session(self, session: str) -> None:
        with self.lock:
            self._run_unlocked(["stop", "-s", session], timeout=60)

    def list_sessions(self) -> str:
        with self.lock:
            proc = self._run_unlocked(["sessions"], timeout=60)
        return ((proc.stdout or "") + (proc.stderr or "")).strip()


def _parse_json_line(output: str, prefix: str) -> Dict[str, Any]:
    for line in reversed(output.splitlines()):
        s = line.strip()
        if s.startswith(prefix):
            return json.loads(s[len(prefix):].strip())
    raise RuntimeError(f"Expected JSON line with prefix {prefix!r}, got:\n{output[-500:]}")


def allocate_gpu_with_retry(
    transport: ColabTransport,
    session: str,
    gpus: List[str],
    retry_interval: int,
    max_wait: int,
) -> str:
    start_ts = time.monotonic()
    for gpu in gpus:
        attempt = 0
        while True:
            attempt += 1
            elapsed = time.monotonic() - start_ts
            print(f"[alloc] Requesting Colab {gpu} (session={session}, attempt={attempt}, elapsed={elapsed:.0f}s)", flush=True)
            ok, msg = transport.new_session(session, gpu)
            if ok:
                print(f"[alloc] Session {session} READY on GPU {gpu}", flush=True)
                return gpu
            print(f"[alloc] Attempt {attempt} for {gpu} failed: {msg[:240]}", flush=True)
            elapsed = time.monotonic() - start_ts
            if elapsed >= max_wait:
                break
            sleep_sec = min(retry_interval, max(1.0, max_wait - elapsed))
            print(f"[alloc] Waiting {sleep_sec:.0f}s before retry...", flush=True)
            time.sleep(sleep_sec)
        print(f"[alloc] Exhausted wait budget for GPU {gpu}; trying next fallback if available.", flush=True)
    raise RuntimeError(f"Failed to allocate Colab GPU from {gpus} within {max_wait}s")


def resumable_chunked_upload(
    transport: ColabTransport,
    session: str,
    local_path: Path,
    remote_job_dir: str,
    chunk_size: int,
    max_retries: int = 5,
    min_remote_free_gb: float = 2.5,
) -> Tuple[str, str]:
    total_size = local_path.stat().st_size
    full_sha = sha256_file(local_path)
    chunk_count = max(1, (total_size + chunk_size - 1) // chunk_size)
    remote_chunks_dir = f"{remote_job_dir}/upload_chunks"
    remote_input_path = f"{remote_job_dir}/input_{local_path.name.replace(' ', '_')}"

    # Check remote disk + already-uploaded chunks (or already-assembled input)
    probe_code = f"""
import hashlib, json, os, shutil
from pathlib import Path

job_dir = Path({remote_job_dir!r})
chunks_dir = Path({remote_chunks_dir!r})
target = Path({remote_input_path!r})
chunks_dir.mkdir(parents=True, exist_ok=True)
free_bytes = shutil.disk_usage(job_dir).free

def hfile(p):
    h = hashlib.sha256()
    with p.open("rb") as f:
        for b in iter(lambda: f.read(1048576), b""):
            h.update(b)
    return h.hexdigest()

already_ready = target.exists() and hfile(target) == {full_sha!r}
existing = {{}}
if not already_ready:
    for p in sorted(chunks_dir.glob("chunk_*.bin")):
        existing[p.name] = hfile(p)

print("JSON_PROBE:" + json.dumps({{"free_bytes": free_bytes, "already_ready": already_ready, "existing": existing}}))
"""
    probe = _parse_json_line(transport.exec_code(session, probe_code), "JSON_PROBE:")
    min_free_bytes = max(int(min_remote_free_gb * (1024 ** 3)), int(total_size * 2.5))
    if probe["free_bytes"] < min_free_bytes:
        raise RuntimeError(
            f"REMOTE_DISK_SPACE_ERROR before upload: "
            f"free={probe['free_bytes'] / (1024 ** 3):.2f} GB < required={min_free_bytes / (1024 ** 3):.2f} GB"
        )
    if probe["already_ready"]:
        print(f"[upload] Remote input already verified (sha256={full_sha[:16]}), skipping upload.", flush=True)
        return remote_input_path, full_sha

    existing_hashes: Dict[str, str] = probe["existing"]
    skipped = 0
    uploaded = 0

    with tempfile.TemporaryDirectory(prefix="colab_up_") as td, local_path.open("rb") as src_f:
        tmp_dir = Path(td)
        for idx in range(chunk_count):
            src_f.seek(idx * chunk_size)
            data = src_f.read(chunk_size)
            c_sha = sha256_bytes(data)
            c_name = f"chunk_{idx:05d}.bin"
            if existing_hashes.get(c_name) == c_sha:
                skipped += 1
                continue

            local_chunk = tmp_dir / c_name
            local_chunk.write_bytes(data)
            remote_part = f"{remote_chunks_dir}/{c_name}.part"
            remote_final = f"{remote_chunks_dir}/{c_name}"

            for attempt in range(1, max_retries + 1):
                try:
                    transport.upload_file(session, local_chunk, remote_part)
                    verify_code = f"""
import hashlib, json
from pathlib import Path
part = Path({remote_part!r})
final = Path({remote_final!r})
h = hashlib.sha256(part.read_bytes()).hexdigest()
ok = (h == {c_sha!r})
if ok:
    part.replace(final)
else:
    part.unlink(missing_ok=True)
print("JSON_VERIFY:" + json.dumps({{"ok": ok, "got": h}}))
"""
                    ver = _parse_json_line(transport.exec_code(session, verify_code), "JSON_VERIFY:")
                    if not ver["ok"]:
                        raise RuntimeError(f"Chunk {c_name} SHA-256 mismatch: expected {c_sha}, got {ver['got']}")
                    uploaded += 1
                    print(f"[upload] Chunk {idx + 1}/{chunk_count} verified ({len(data) / 1024:.1f} KB)", flush=True)
                    break
                except Exception as exc:
                    if attempt >= max_retries:
                        raise RuntimeError(f"Upload failed on {c_name} after {max_retries} attempts: {exc}") from exc
                    backoff = min(30.0, 2.0 ** (attempt - 1))
                    print(f"[upload] Retry {attempt}/{max_retries} for {c_name} in {backoff:.0f}s: {exc}", flush=True)
                    time.sleep(backoff)

    assemble_code = f"""
import hashlib, json, shutil
from pathlib import Path
chunks_dir = Path({remote_chunks_dir!r})
target = Path({remote_input_path!r})
tmp_target = Path({remote_input_path + '.assembling'!r})
h = hashlib.sha256()
with tmp_target.open("wb") as out:
    for idx in range({chunk_count}):
        p = chunks_dir / f"chunk_{{idx:05d}}.bin"
        data = p.read_bytes()
        h.update(data)
        out.write(data)
got = h.hexdigest()
if got != {full_sha!r}:
    tmp_target.unlink(missing_ok=True)
    raise RuntimeError(f"Assembled SHA-256 mismatch: expected {full_sha!r}, got {{got!r}}")
tmp_target.replace(target)
shutil.rmtree(chunks_dir, ignore_errors=True)
print("JSON_ASSEMBLE:" + json.dumps({{"ok": True, "sha256": got, "size": target.stat().st_size}}))
"""
    _parse_json_line(transport.exec_code(session, assemble_code), "JSON_ASSEMBLE:")
    print(
        f"[upload] Complete: uploaded={uploaded}, resumed_skipped={skipped}, sha256={full_sha[:16]}",
        flush=True,
    )
    return remote_input_path, full_sha


def resumable_chunked_download(
    transport: ColabTransport,
    session: str,
    remote_job_dir: str,
    local_output_path: Path,
    max_retries: int = 5,
    min_local_free_mb: int = 500,
) -> Dict[str, Any]:
    local_output_path = local_output_path.expanduser().resolve()
    resume_dir = local_output_path.parent / f".{local_output_path.name}.resume_chunks"
    resume_dir.mkdir(parents=True, exist_ok=True)

    remote_manifest = f"{remote_job_dir}/manifest.json"
    local_manifest = resume_dir / "manifest.json"

    for attempt in range(1, max_retries + 1):
        try:
            transport.download_file(session, remote_manifest, local_manifest)
            break
        except Exception as exc:
            if attempt >= max_retries:
                raise RuntimeError(f"Failed to download manifest.json: {exc}") from exc
            time.sleep(min(15.0, 2.0 ** (attempt - 1)))

    manifest = json.loads(local_manifest.read_text(encoding="utf-8"))
    total_size = int(manifest["total_size"])
    expected_sha = str(manifest["sha256"])
    chunks: List[Dict[str, Any]] = manifest["chunks"]

    # Local disk capacity guard before downloading chunks
    min_local_bytes = max(min_local_free_mb * 1024 * 1024, int(total_size * 2.5))
    ensure_local_disk_space(local_output_path.parent, min_local_bytes, stage="download_chunks")

    # If final file already exists with exact hash, clean resume dir and return
    if local_output_path.exists() and sha256_file(local_output_path) == expected_sha:
        shutil.rmtree(resume_dir, ignore_errors=True)
        print(f"[download] Local output already matches SHA-256 ({expected_sha[:16]}).", flush=True)
        return manifest

    skipped = 0
    downloaded = 0
    for c in chunks:
        c_name = str(c["filename"])
        c_sha = str(c["sha256"])
        c_idx = int(c["index"])
        local_chunk = resume_dir / c_name
        local_part = resume_dir / f"{c_name}.part"

        if local_chunk.exists() and sha256_file(local_chunk) == c_sha:
            skipped += 1
            continue

        remote_chunk = f"{remote_job_dir}/download_chunks/{c_name}"
        for attempt in range(1, max_retries + 1):
            try:
                local_part.unlink(missing_ok=True)
                transport.download_file(session, remote_chunk, local_part)
                got_sha = sha256_file(local_part)
                if got_sha != c_sha:
                    local_part.unlink(missing_ok=True)
                    raise RuntimeError(f"Chunk {c_name} SHA-256 mismatch: expected {c_sha}, got {got_sha}")
                local_part.replace(local_chunk)
                downloaded += 1
                print(
                    f"[download] Chunk {c_idx + 1}/{len(chunks)} verified ({c['size'] / (1024 * 1024):.2f} MB)",
                    flush=True,
                )
                break
            except Exception as exc:
                if attempt >= max_retries:
                    raise RuntimeError(
                        f"Download failed on {c_name} after {max_retries} attempts (resume state preserved at {resume_dir}): {exc}"
                    ) from exc
                backoff = min(30.0, 2.0 ** (attempt - 1))
                print(f"[download] Retry {attempt}/{max_retries} for {c_name} in {backoff:.0f}s: {exc}", flush=True)
                time.sleep(backoff)

    # Assemble locally with atomic replace
    tmp_out = local_output_path.parent / f".{local_output_path.name}.assembling"
    h = hashlib.sha256()
    with tmp_out.open("wb") as out_f:
        for c in chunks:
            data = (resume_dir / c["filename"]).read_bytes()
            h.update(data)
            out_f.write(data)
    got_full = h.hexdigest()
    if got_full != expected_sha:
        tmp_out.unlink(missing_ok=True)
        raise RuntimeError(f"Final assembled SHA-256 mismatch: expected {expected_sha}, got {got_full}")
    tmp_out.replace(local_output_path)
    shutil.rmtree(resume_dir, ignore_errors=True)
    print(
        f"[download] Verified {local_output_path} ({total_size / (1024 * 1024):.2f} MB, downloaded={downloaded}, resumed_skipped={skipped}, sha256={got_full[:16]})",
        flush=True,
    )
    return manifest


def cmd_inspect(args: argparse.Namespace) -> int:
    src = Path(args.input).expanduser().resolve()
    if not src.exists():
        print(json.dumps({"exists": False, "path": str(src)}, ensure_ascii=False, indent=2))
        return 1
    w, h, fmt = inspect_image_dimensions(src)
    size_bytes = src.stat().st_size
    free_gb = shutil.disk_usage(src.parent).free / (1024 ** 3)
    targets = {}
    if w and h:
        for label in ("2k", "4k", "8k"):
            tw, th = compute_target_size(w, h, label)
            targets[label] = f"{tw}x{th}"
    info = {
        "exists": True,
        "path": str(src),
        "format": fmt,
        "width": w,
        "height": h,
        "size_bytes": size_bytes,
        "size_mb": round(size_bytes / (1024 * 1024), 3),
        "local_free_gb": round(free_gb, 2),
        "suggested_targets": targets,
    }
    print(json.dumps(info, ensure_ascii=False, indent=2))
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    src = Path(args.input).expanduser().resolve()
    if not src.exists():
        raise FileNotFoundError(f"Source image not found: {src}")

    ext = "jpg" if args.format.lower() in ("jpg", "jpeg") else "png"
    if args.output:
        dst = Path(args.output).expanduser().resolve()
    else:
        dst = src.parent / f"{src.stem}_{args.resolution.lower()}.{ext}"

    ensure_local_disk_space(dst.parent, args.min_local_free_mb * 1024 * 1024, stage="preflight")

    file_sha = sha256_file(src)
    job_id = args.job_id or f"{file_sha[:10]}_{args.resolution.lower()}_{args.model.lower()}"
    session = args.session or f"upscale_{file_sha[:6]}"
    remote_job_dir = f"{REMOTE_WORK_ROOT}/jobs/{job_id}"
    chunk_size = int(args.chunk_mb * 1024 * 1024)

    transport = ColabCLITransport(auth_mode="adc")
    keepalive = KeepAliveManager(transport, session=session, interval_sec=args.keepalive_interval)

    session_allocated = False
    download_failed = False

    try:
        if args.resume:
            with transport.lock:
                ok, msg = transport.ping_unlocked(session)
            if ok:
                print(f"[resume] Reattached to active Colab session {session}: {msg}", flush=True)
                session_allocated = True
            else:
                print(f"[resume] Session {session} not active ({msg}); allocating fresh GPU...", flush=True)

        if not session_allocated:
            gpus = [args.gpu.upper()]
            if args.fallback_gpus:
                for g in args.fallback_gpus.split(","):
                    g = g.strip().upper()
                    if g and g not in gpus:
                        gpus.append(g)
            allocate_gpu_with_retry(transport, session, gpus, args.retry_interval, args.max_wait)
            session_allocated = True

        keepalive.start()

        print("[env] Installing spandrel on Colab VM...", flush=True)
        transport.install(session, ["spandrel"])

        remote_input, _ = resumable_chunked_upload(
            transport,
            session=session,
            local_path=src,
            remote_job_dir=remote_job_dir,
            chunk_size=chunk_size,
            max_retries=args.transfer_retries,
            min_remote_free_gb=args.min_remote_free_gb,
        )

        job_cfg = {
            "job_id": job_id,
            "work_root": REMOTE_WORK_ROOT,
            "input_path": remote_input,
            "output_filename": dst.name,
            "resolution": args.resolution,
            "resize_mode": args.resize_mode,
            "format": ext,
            "model": args.model,
            "tile_size": args.tile_size,
            "overlap": args.overlap,
            "chunk_size": chunk_size,
            "min_remote_free_gb": args.min_remote_free_gb,
        }
        cfg_code = f"""
import json
from pathlib import Path
p = Path({REMOTE_WORK_ROOT + '/job_config.json'!r})
p.parent.mkdir(parents=True, exist_ok=True)
p.write_text(json.dumps({job_cfg!r}, ensure_ascii=False, indent=2), encoding="utf-8")
print("CONFIG_READY")
"""
        transport.exec_code(session, cfg_code)

        print("[upscale] Running remote GPU upscaling worker...", flush=True)
        transport.exec_file(session, REMOTE_WORKER_PATH, timeout=3600)

        try:
            manifest = resumable_chunked_download(
                transport,
                session=session,
                remote_job_dir=remote_job_dir,
                local_output_path=dst,
                max_retries=args.transfer_retries,
                min_local_free_mb=args.min_local_free_mb,
            )
        except Exception:
            download_failed = True
            raise

        # Clean remote job directory after verified download
        transport.exec_code(
            session,
            f"import shutil; shutil.rmtree({remote_job_dir!r}, ignore_errors=True); print('CLEANED')",
        )
        w, h, fmt = inspect_image_dimensions(dst)
        print(
            json.dumps(
                {
                    "status": "ok",
                    "session": session,
                    "job_id": job_id,
                    "output": str(dst),
                    "width": w or manifest.get("width"),
                    "height": h or manifest.get("height"),
                    "format": fmt,
                    "size_mb": round(dst.stat().st_size / (1024 * 1024), 2),
                    "sha256": manifest.get("sha256"),
                    "keepalive_beats": keepalive.beat_count,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    finally:
        keepalive.stop()
        should_stop = session_allocated and not args.keep_session
        if download_failed and args.keep_on_download_fail:
            should_stop = False
            print(
                f"[cleanup] Keeping session {session} alive for resume-download (--job-id {job_id}). "
                f"Run `colab --auth=adc stop -s {session}` when done!",
                flush=True,
            )
        if should_stop:
            print(f"[cleanup] Stopping Colab session {session}...", flush=True)
            transport.stop_session(session)
            print(f"[cleanup] Active sessions:\n{transport.list_sessions()}", flush=True)


def cmd_resume_download(args: argparse.Namespace) -> int:
    transport = ColabCLITransport(auth_mode="adc")
    keepalive = KeepAliveManager(transport, session=args.session, interval_sec=args.keepalive_interval)
    remote_job_dir = f"{REMOTE_WORK_ROOT}/jobs/{args.job_id}"
    dst = Path(args.output).expanduser().resolve()
    keepalive.start()
    try:
        manifest = resumable_chunked_download(
            transport,
            session=args.session,
            remote_job_dir=remote_job_dir,
            local_output_path=dst,
            max_retries=args.transfer_retries,
            min_local_free_mb=args.min_local_free_mb,
        )
        print(json.dumps({"status": "ok", "output": str(dst), "sha256": manifest["sha256"]}, indent=2))
        if not args.keep_session:
            transport.stop_session(args.session)
            print(f"[cleanup] Active sessions:\n{transport.list_sessions()}", flush=True)
        return 0
    finally:
        keepalive.stop()


def cmd_cleanup(args: argparse.Namespace) -> int:
    transport = ColabCLITransport(auth_mode="adc")
    transport.stop_session(args.session)
    print(transport.list_sessions())
    return 0


class _MockTransport(ColabTransport):
    """Offline mock transport for deterministic resilience testing."""

    def __init__(self, remote_root: Path, fail_upload_once_idx: int = 1, fail_download_once_idx: int = 2) -> None:
        super().__init__()
        self.remote_root = remote_root
        self.fail_upload_once_idx = fail_upload_once_idx
        self.fail_download_once_idx = fail_download_once_idx
        self.upload_calls = 0
        self.download_calls = 0
        self.ping_calls = 0
        self._did_fail_up = False
        self._did_fail_down = False
        self._corrupted_once = False

    def _map(self, remote_path: str) -> Path:
        rel = remote_path.lstrip("/")
        return self.remote_root / rel

    def ping_unlocked(self, session: str) -> Tuple[bool, str]:
        self.ping_calls += 1
        return True, f"[{session}] MOCK IDLE"

    def exec_code(self, session: str, code: str, timeout: int = 300) -> str:
        # Execute code with remote paths mapped to local temp sandbox
        mapped_code = code.replace("/content/", str(self.remote_root / "content") + "/")
        buf: List[str] = []

        def _capture_print(*a: Any, **kw: Any) -> None:
            buf.append(" ".join(str(x) for x in a))

        ns: Dict[str, Any] = {"print": _capture_print}
        exec(mapped_code, ns, ns)
        return "\n".join(buf)

    def upload_file(self, session: str, local_path: Path, remote_path: str, timeout: int = 180) -> None:
        self.upload_calls += 1
        if (not self._did_fail_up) and f"chunk_{self.fail_upload_once_idx:05d}" in remote_path:
            self._did_fail_up = True
            raise RuntimeError("Simulated mid-upload network drop")
        dst = self._map(remote_path)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(local_path, dst)

    def download_file(self, session: str, remote_path: str, local_path: Path, timeout: int = 180) -> None:
        self.download_calls += 1
        if (not self._did_fail_down) and f"chunk_{self.fail_download_once_idx:05d}" in remote_path:
            self._did_fail_down = True
            raise RuntimeError("Simulated mid-download network drop")
        src = self._map(remote_path)
        local_path.parent.mkdir(parents=True, exist_ok=True)
        if (not self._corrupted_once) and "chunk_00001" in remote_path:
            self._corrupted_once = True
            local_path.write_bytes(b"corrupted-bytes")
            return
        shutil.copy2(src, local_path)


def run_self_test() -> int:
    # 1. Resolution math
    assert compute_target_size(735, 1041, "8k") == (5422, 7680)
    assert compute_target_size(1920, 1080, "4k") == (3840, 2160)
    assert compute_target_size(1000, 1000, "7680x4320", "aspect") == (4320, 4320)
    assert compute_target_size(1000, 1000, "7680x4320", "cover") == (7680, 4320)

    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        remote_root = base / "remote"
        local_dir = base / "local"
        local_dir.mkdir()

        # 2. PNG header inspector
        png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\x0dIHDR" + struct.pack(">II", 735, 1041) + b"\x08\x02\x00\x00\x00"
        sample_png = local_dir / "header.png"
        sample_png.write_bytes(png_bytes)
        assert inspect_image_dimensions(sample_png) == (735, 1041, "png")

        # 3. Local disk guard rejection
        disk_blocked = False
        try:
            ensure_local_disk_space(local_dir, 10 ** 18, stage="test_guard")
        except RuntimeError as exc:
            disk_blocked = "LOCAL_DISK_SPACE_ERROR" in str(exc)
        assert disk_blocked

        # 4. Resumable chunked upload with simulated mid-transfer drop + resume skipping verified chunks
        src_file = local_dir / "design 1.jpeg"
        payload = os.urandom(200_000)
        src_file.write_bytes(payload)
        transport = _MockTransport(remote_root, fail_upload_once_idx=1, fail_download_once_idx=2)
        remote_job = "/content/upscale_work/jobs/job_test"

        # Pre-seed chunk 0 remotely to verify resume skips already-verified chunks
        pre_dir = remote_root / "content/upscale_work/jobs/job_test/upload_chunks"
        pre_dir.mkdir(parents=True)
        (pre_dir / "chunk_00000.bin").write_bytes(payload[:65_536])

        remote_in, full_sha = resumable_chunked_upload(
            transport,
            session="mock",
            local_path=src_file,
            remote_job_dir=remote_job,
            chunk_size=65_536,
            max_retries=3,
            min_remote_free_gb=0.0001,
        )
        assert full_sha == sha256_bytes(payload)
        mapped_in = remote_root / remote_in.lstrip("/")
        assert mapped_in.read_bytes() == payload
        # Chunk 0 skipped, chunks 1,2,3 uploaded (+1 retry for simulated drop on chunk 1 = 4 calls)
        assert transport.upload_calls == 4

        # 5. Resumable chunked download with simulated corruption + drop + resume skip
        dl_chunks_dir = remote_root / "content/upscale_work/jobs/job_test/download_chunks"
        dl_chunks_dir.mkdir(parents=True)
        out_payload = os.urandom(220_000)
        chunks_meta = []
        for idx in range(4):
            seg = out_payload[idx * 65_536 : (idx + 1) * 65_536]
            cname = f"chunk_{idx:05d}.bin"
            (dl_chunks_dir / cname).write_bytes(seg)
            chunks_meta.append({"index": idx, "filename": cname, "size": len(seg), "sha256": sha256_bytes(seg)})
        manifest = {
            "job_id": "job_test",
            "filename": "out.png",
            "total_size": len(out_payload),
            "sha256": sha256_bytes(out_payload),
            "chunk_size": 65_536,
            "chunk_count": 4,
            "width": 5422,
            "height": 7680,
            "format": "png",
            "chunks": chunks_meta,
        }
        (dl_chunks_dir.parent / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

        out_path = local_dir / "out_8k.png"
        resume_dir = local_dir / f".{out_path.name}.resume_chunks"
        resume_dir.mkdir()
        # Pre-seed valid chunk 0 locally to verify download resume skips it
        (resume_dir / "chunk_00000.bin").write_bytes(out_payload[:65_536])

        resumable_chunked_download(
            transport,
            session="mock",
            remote_job_dir=remote_job,
            local_output_path=out_path,
            max_retries=3,
            min_local_free_mb=1,
        )
        assert out_path.read_bytes() == out_payload
        assert not resume_dir.exists()

        # 6. KeepAliveManager heartbeat serialization test
        ka = KeepAliveManager(transport, session="mock", interval_sec=1.0)
        ka.interval_sec = 0.05  # fast test tick
        ka.start()
        time.sleep(0.18)
        ka.stop()
        assert ka.beat_count >= 1 and transport.ping_calls >= 1

    print("colab_upscale_runner self-test PASSED")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Resilient Google Colab image upscaling runner")
    parser.add_argument("--self-test", action="store_true", help="Run offline unit self-test")
    sub = parser.add_subparsers(dest="command")

    p_ins = sub.add_parser("inspect", help="Inspect local image metadata and target sizes")
    p_ins.add_argument("--input", required=True)

    p_run = sub.add_parser("run", help="Run end-to-end resilient upscaling on Colab")
    p_run.add_argument("--input", required=True)
    p_run.add_argument("--output", default="")
    p_run.add_argument("--gpu", default="T4", choices=["T4", "L4", "G4", "A100", "H100"])
    p_run.add_argument("--fallback-gpus", default="", help="Comma-separated fallback GPUs, e.g. L4,A100")
    p_run.add_argument("--resolution", default="8k", help="2k|4k|6k|8k|WxH|<long_edge_px>")
    p_run.add_argument("--resize-mode", default="aspect", choices=["aspect", "cover", "stretch"])
    p_run.add_argument("--format", default="png", choices=["png", "jpeg", "jpg"])
    p_run.add_argument("--model", default="faithful", choices=["faithful", "anime"])
    p_run.add_argument("--tile-size", type=int, default=512)
    p_run.add_argument("--overlap", type=int, default=64)
    p_run.add_argument("--chunk-mb", type=float, default=4.0)
    p_run.add_argument("--transfer-retries", type=int, default=5)
    p_run.add_argument("--retry-interval", type=int, default=30)
    p_run.add_argument("--max-wait", type=int, default=600)
    p_run.add_argument("--keepalive-interval", type=int, default=60)
    p_run.add_argument("--min-remote-free-gb", type=float, default=2.5)
    p_run.add_argument("--min-local-free-mb", type=int, default=500)
    p_run.add_argument("--session", default="")
    p_run.add_argument("--job-id", default="")
    p_run.add_argument("--resume", action="store_true")
    p_run.add_argument("--keep-session", action="store_true")
    p_run.add_argument("--keep-on-download-fail", action="store_true")

    p_res = sub.add_parser("resume-download", help="Resume interrupted download from active Colab session")
    p_res.add_argument("--session", required=True)
    p_res.add_argument("--job-id", required=True)
    p_res.add_argument("--output", required=True)
    p_res.add_argument("--transfer-retries", type=int, default=5)
    p_res.add_argument("--keepalive-interval", type=int, default=60)
    p_res.add_argument("--min-local-free-mb", type=int, default=500)
    p_res.add_argument("--keep-session", action="store_true")

    p_cln = sub.add_parser("cleanup", help="Stop Colab session and list remaining sessions")
    p_cln.add_argument("--session", required=True)
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    if args.self_test:
        return run_self_test()
    if args.command == "inspect":
        return cmd_inspect(args)
    if args.command == "run":
        return cmd_run(args)
    if args.command == "resume-download":
        return cmd_resume_download(args)
    if args.command == "cleanup":
        return cmd_cleanup(args)
    parser.print_help()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
