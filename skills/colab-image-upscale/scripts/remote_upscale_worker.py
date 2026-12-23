#!/usr/bin/env python3
"""Remote Colab GPU worker for tiled image super-resolution.

Reads job parameters from /content/upscale_work/job_config.json (or --config),
enforces remote disk capacity protection, emits flushed keep-alive heartbeat
progress lines, checkpoints intermediate passes, and packages the output into
SHA-256 verified download chunks with a manifest.json for resumable download.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

DEFAULT_CONFIG_PATH = "/content/upscale_work/job_config.json"

RESOLUTION_PRESETS: Dict[str, int] = {
    "2k": 2560,
    "4k": 3840,
    "6k": 6144,
    "8k": 7680,
}

MODEL_URLS: Dict[str, str] = {
    "RealESRGAN_x4plus.pth": "https://github.com/xinntao/Real-ESRGAN/releases/download/v0.1.0/RealESRGAN_x4plus.pth",
    "RealESRGAN_x2plus.pth": "https://github.com/xinntao/Real-ESRGAN/releases/download/v0.2.1/RealESRGAN_x2plus.pth",
    "RealESRGAN_x4plus_anime_6B.pth": "https://github.com/xinntao/Real-ESRGAN/releases/download/v0.2.2.4/RealESRGAN_x4plus_anime_6B.pth",
}


def sha256_file(path: Path, buf_size: int = 1024 * 1024) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            data = f.read(buf_size)
            if not data:
                break
            h.update(data)
    return h.hexdigest()


def parse_resolution_spec(spec: str) -> Tuple[str, Tuple[int, ...]]:
    s = spec.strip().lower()
    if s in RESOLUTION_PRESETS:
        return ("long_edge", (RESOLUTION_PRESETS[s],))
    if "x" in s:
        parts = s.split("x", 1)
        w = int(parts[0].strip())
        h = int(parts[1].strip())
        if w <= 0 or h <= 0:
            raise ValueError(f"Invalid WxH resolution: {spec!r}")
        return ("exact", (w, h))
    val = int(s)
    if val <= 0:
        raise ValueError(f"Invalid long-edge resolution: {spec!r}")
    return ("long_edge", (val,))


def compute_target_size(
    orig_w: int,
    orig_h: int,
    resolution_spec: str,
    resize_mode: str = "aspect",
) -> Tuple[int, int]:
    kind, dims = parse_resolution_spec(resolution_spec)
    if kind == "long_edge":
        long_edge = dims[0]
        scale = long_edge / max(orig_w, orig_h)
        target_w = max(1, round(orig_w * scale))
        target_h = max(1, round(orig_h * scale))
        if orig_h >= orig_w:
            target_h = long_edge
        else:
            target_w = long_edge
        return (target_w, target_h)

    req_w, req_h = dims
    mode = resize_mode.strip().lower()
    if mode in ("cover", "stretch"):
        return (req_w, req_h)
    # Default "aspect" (contain): preserve aspect ratio within req_w x req_h
    scale = min(req_w / orig_w, req_h / orig_h)
    return (max(1, round(orig_w * scale)), max(1, round(orig_h * scale)))


def tile_positions(length: int, tile_size: int, overlap: int) -> List[Tuple[int, int]]:
    if length <= tile_size:
        return [(0, length)]
    stride = max(1, tile_size - overlap)
    positions: List[Tuple[int, int]] = []
    pos = 0
    while True:
        end = min(pos + tile_size, length)
        start = max(0, end - tile_size)
        positions.append((start, end))
        if end >= length:
            break
        pos += stride
    return positions


def ensure_remote_disk_space(
    check_path: Path,
    min_free_bytes: int,
    work_root: Path,
    active_job_id: str = "",
    stage: str = "general",
) -> int:
    check_path.mkdir(parents=True, exist_ok=True)
    free_bytes = shutil.disk_usage(check_path).free
    free_gb = free_bytes / (1024 ** 3)
    need_gb = min_free_bytes / (1024 ** 3)
    print(f"[disk] Stage={stage}: free={free_gb:.2f} GB, required>={need_gb:.2f} GB", flush=True)
    if free_bytes >= min_free_bytes:
        return free_bytes

    print("[disk] Free space below threshold; cleaning caches and stale job temps...", flush=True)
    cache_dirs = [
        Path("/root/.cache/pip"),
        Path("/root/.cache/uv"),
        Path("/tmp/pip-build-env"),
    ]
    for cdir in cache_dirs:
        if cdir.exists():
            shutil.rmtree(cdir, ignore_errors=True)

    jobs_dir = work_root / "jobs"
    if jobs_dir.exists():
        for child in jobs_dir.iterdir():
            if child.is_dir() and child.name != active_job_id:
                shutil.rmtree(child, ignore_errors=True)

    free_bytes = shutil.disk_usage(check_path).free
    free_gb = free_bytes / (1024 ** 3)
    print(f"[disk] After cleanup: free={free_gb:.2f} GB, required>={need_gb:.2f} GB", flush=True)
    if free_bytes < min_free_bytes:
        raise RuntimeError(
            f"DISK_SPACE_ERROR at stage={stage}: free={free_gb:.2f} GB < required={need_gb:.2f} GB"
        )
    return free_bytes


def split_file_to_chunks(
    src_path: Path,
    chunks_dir: Path,
    chunk_size: int,
    metadata: Dict[str, Any],
) -> Path:
    chunks_dir.mkdir(parents=True, exist_ok=True)
    total_size = src_path.stat().st_size
    full_hash = hashlib.sha256()
    chunks_meta: List[Dict[str, Any]] = []

    with src_path.open("rb") as f:
        idx = 0
        while True:
            data = f.read(chunk_size)
            if not data:
                break
            full_hash.update(data)
            chunk_hash = hashlib.sha256(data).hexdigest()
            chunk_name = f"chunk_{idx:05d}.bin"
            chunk_path = chunks_dir / chunk_name
            tmp_path = chunks_dir / f"{chunk_name}.part"
            tmp_path.write_bytes(data)
            tmp_path.replace(chunk_path)
            chunks_meta.append(
                {
                    "index": idx,
                    "filename": chunk_name,
                    "size": len(data),
                    "sha256": chunk_hash,
                }
            )
            idx += 1

    manifest = {
        "job_id": metadata["job_id"],
        "filename": src_path.name,
        "total_size": total_size,
        "sha256": full_hash.hexdigest(),
        "chunk_size": chunk_size,
        "chunk_count": len(chunks_meta),
        "width": metadata["width"],
        "height": metadata["height"],
        "format": metadata["format"],
        "chunks": chunks_meta,
    }
    manifest_path = chunks_dir.parent / "manifest.json"
    tmp_manifest = chunks_dir.parent / "manifest.json.part"
    tmp_manifest.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp_manifest.replace(manifest_path)
    print(
        f"[package] Manifest ready: {len(chunks_meta)} chunks, total={total_size / (1024 * 1024):.2f} MB, sha256={manifest['sha256'][:16]}",
        flush=True,
    )
    return manifest_path


def download_model(filename: str, models_dir: Path, work_root: Path, job_id: str, min_free_bytes: int) -> Path:
    models_dir.mkdir(parents=True, exist_ok=True)
    path = models_dir / filename
    if path.exists() and path.stat().st_size > 1_000_000:
        print(f"[model] Cached: {path} ({path.stat().st_size / 1e6:.1f} MB)", flush=True)
        return path

    ensure_remote_disk_space(work_root, min_free_bytes, work_root, job_id, stage=f"download_{filename}")
    url = MODEL_URLS[filename]
    tmp_path = models_dir / f"{filename}.part"
    print(f"[model] Downloading {filename} ...", flush=True)
    t0 = time.time()
    urllib.request.urlretrieve(url, tmp_path)
    tmp_path.replace(path)
    print(f"[model] Downloaded {filename} ({path.stat().st_size / 1e6:.1f} MB) in {time.time() - t0:.1f}s", flush=True)
    return path


def make_weight_mask(
    h: int,
    w: int,
    overlap: int,
    is_top: bool,
    is_bottom: bool,
    is_left: bool,
    is_right: bool,
):
    import numpy as np

    wy = np.ones(h, dtype=np.float32)
    wx = np.ones(w, dtype=np.float32)
    ramp = max(1, overlap)
    if not is_top:
        r = min(ramp, h)
        wy[:r] = np.linspace(1e-3, 1.0, r, dtype=np.float32)
    if not is_bottom:
        r = min(ramp, h)
        wy[-r:] = np.minimum(wy[-r:], np.linspace(1.0, 1e-3, r, dtype=np.float32))
    if not is_left:
        r = min(ramp, w)
        wx[:r] = np.linspace(1e-3, 1.0, r, dtype=np.float32)
    if not is_right:
        r = min(ramp, w)
        wx[-r:] = np.minimum(wx[-r:], np.linspace(1.0, 1e-3, r, dtype=np.float32))
    return wy[:, None] * wx[None, :]


def upscale_tiled(img_rgb, model_path: Path, tile_size: int = 512, overlap: int = 64):
    import numpy as np
    import torch
    from spandrel import ModelLoader

    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    use_fp16 = device.type == "cuda"

    candidates = [tile_size, 384, 256]
    tried = set()
    for cur_tile in candidates:
        if cur_tile in tried:
            continue
        tried.add(cur_tile)
        cur_overlap = min(overlap, cur_tile // 4)
        try:
            with torch.inference_mode():
                t0 = time.time()
                descriptor = ModelLoader(device=device).load_from_file(str(model_path))
                model = descriptor.model.eval().to(device)
                if use_fp16:
                    model = model.half()
                scale = descriptor.scale
                print(
                    f"[upscale] Loaded {model_path.name} (arch={descriptor.architecture.name}, scale={scale}x, fp16={use_fp16}, tile={cur_tile}) in {time.time() - t0:.1f}s",
                    flush=True,
                )

                h, w, c = img_rgb.shape
                out_h, out_w = h * scale, w * scale
                out_acc = np.zeros((out_h, out_w, c), dtype=np.float32)
                w_acc = np.zeros((out_h, out_w, 1), dtype=np.float32)

                ys = tile_positions(h, cur_tile, cur_overlap)
                xs = tile_positions(w, cur_tile, cur_overlap)
                total = len(ys) * len(xs)
                print(
                    f"[upscale] Input {w}x{h} -> {out_w}x{out_h} using {total} tiles ({len(xs)}x{len(ys)})",
                    flush=True,
                )

                t_start = time.time()
                last_beat = t_start
                done = 0
                for yi, (y0, y1) in enumerate(ys):
                    for xi, (x0, x1) in enumerate(xs):
                        tile = img_rgb[y0:y1, x0:x1, :]
                        tensor = (
                            torch.from_numpy(tile)
                            .permute(2, 0, 1)
                            .unsqueeze(0)
                            .to(device=device, dtype=torch.float32)
                            / 255.0
                        )
                        if use_fp16:
                            tensor = tensor.half()
                        out_t = model(tensor)
                        out_np = out_t.squeeze(0).permute(1, 2, 0).float().clamp(0.0, 1.0).cpu().numpy()

                        oy0, oy1 = y0 * scale, y1 * scale
                        ox0, ox1 = x0 * scale, x1 * scale
                        mask = make_weight_mask(
                            oy1 - oy0,
                            ox1 - ox0,
                            cur_overlap * scale,
                            is_top=(yi == 0),
                            is_bottom=(yi == len(ys) - 1),
                            is_left=(xi == 0),
                            is_right=(xi == len(xs) - 1),
                        )[:, :, None]

                        out_acc[oy0:oy1, ox0:ox1, :] += out_np * mask
                        w_acc[oy0:oy1, ox0:ox1, :] += mask
                        done += 1

                        now = time.time()
                        if done == total or done % max(1, total // 10) == 0 or (now - last_beat) >= 15.0:
                            print(
                                f"[heartbeat] {model_path.name}: {done}/{total} tiles ({now - t_start:.1f}s)",
                                flush=True,
                            )
                            last_beat = now

                result = np.clip(out_acc / np.maximum(w_acc, 1e-6) * 255.0 + 0.5, 0, 255).astype(np.uint8)
                del model, descriptor
                if torch.cuda.is_available():
                    torch.cuda.empty_cache()
                print(
                    f"[upscale] Pass complete in {time.time() - t_start:.1f}s -> {result.shape[1]}x{result.shape[0]}",
                    flush=True,
                )
                return result
        except RuntimeError as exc:
            if "out of memory" in str(exc).lower() and cur_tile != candidates[-1]:
                print(f"[upscale] CUDA OOM at tile={cur_tile}, retrying with smaller tile...", flush=True)
                if torch.cuda.is_available():
                    torch.cuda.empty_cache()
                continue
            raise
    raise RuntimeError("Failed to run tiled upscaling across all tile sizes.")


def resize_final(img, target_w: int, target_h: int, resize_mode: str):
    from PIL import Image, ImageOps

    if img.size == (target_w, target_h):
        return img
    mode = resize_mode.strip().lower()
    if mode == "cover":
        print(f"[resize] Cover crop+resize {img.size[0]}x{img.size[1]} -> {target_w}x{target_h}", flush=True)
        return ImageOps.fit(img, (target_w, target_h), method=Image.Resampling.LANCZOS)
    print(f"[resize] Lanczos resize {img.size[0]}x{img.size[1]} -> {target_w}x{target_h}", flush=True)
    return img.resize((target_w, target_h), Image.Resampling.LANCZOS)


def run_job(config_path: Path) -> None:
    import numpy as np
    import torch
    from PIL import Image, ImageOps

    cfg = json.loads(config_path.read_text(encoding="utf-8"))
    job_id = str(cfg["job_id"])
    work_root = Path(cfg.get("work_root", "/content/upscale_work"))
    models_dir = work_root / "models"
    job_dir = work_root / "jobs" / job_id
    job_dir.mkdir(parents=True, exist_ok=True)

    input_path = Path(cfg["input_path"])
    output_format = str(cfg.get("format", "png")).strip().lower()
    ext = "jpg" if output_format in ("jpg", "jpeg") else "png"
    output_filename = str(cfg.get("output_filename", f"output_{job_id}.{ext}"))
    output_path = job_dir / output_filename
    resolution_spec = str(cfg.get("resolution", "8k"))
    resize_mode = str(cfg.get("resize_mode", "aspect"))
    model_preset = str(cfg.get("model", "faithful")).strip().lower()
    tile_size = int(cfg.get("tile_size", 512))
    overlap = int(cfg.get("overlap", 64))
    chunk_size = int(cfg.get("chunk_size", 4 * 1024 * 1024))
    min_free_gb = float(cfg.get("min_remote_free_gb", 2.5))
    min_free_bytes = int(min_free_gb * (1024 ** 3))

    if not torch.cuda.is_available():
        raise RuntimeError("CUDA GPU not available on Colab runtime")
    gpu_name = torch.cuda.get_device_name(0)
    vram_gb = torch.cuda.get_device_properties(0).total_memory / (1024 ** 3)
    print(f"[env] GPU: {gpu_name} ({vram_gb:.1f} GB VRAM)", flush=True)

    if not input_path.exists():
        raise FileNotFoundError(f"Input image missing on Colab: {input_path}")

    img = Image.open(input_path)
    img = ImageOps.exif_transpose(img).convert("RGB")
    orig_w, orig_h = img.size
    target_w, target_h = compute_target_size(orig_w, orig_h, resolution_spec, resize_mode)
    scale_needed = max(target_w / orig_w, target_h / orig_h)
    print(
        f"[plan] Input={orig_w}x{orig_h}, Target={target_w}x{target_h} (mode={resize_mode}, scale={scale_needed:.3f}x, preset={model_preset})",
        flush=True,
    )

    est_bytes = max(min_free_bytes, int(target_w * target_h * 3 * 12))
    ensure_remote_disk_space(work_root, est_bytes, work_root, job_id, stage="preflight")

    # Skip inference if final output + manifest already exist (resume-safe)
    manifest_path = job_dir / "manifest.json"
    if output_path.exists() and manifest_path.exists():
        print(f"[resume] Reusing completed output and manifest in {job_dir}", flush=True)
        return

    pass1_checkpoint = job_dir / "pass1_checkpoint.png"
    primary_model_name = "RealESRGAN_x4plus_anime_6B.pth" if model_preset == "anime" else "RealESRGAN_x4plus.pth"

    if scale_needed <= 1.0:
        arr = np.array(img, dtype=np.uint8)
    else:
        if pass1_checkpoint.exists():
            print(f"[resume] Loading Pass 1 checkpoint: {pass1_checkpoint}", flush=True)
            arr = np.array(Image.open(pass1_checkpoint).convert("RGB"), dtype=np.uint8)
        else:
            m4 = download_model(primary_model_name, models_dir, work_root, job_id, min_free_bytes)
            arr = upscale_tiled(np.array(img, dtype=np.uint8), m4, tile_size=tile_size, overlap=overlap)
            need_pass2 = arr.shape[1] < target_w or arr.shape[0] < target_h
            if need_pass2:
                ensure_remote_disk_space(work_root, min_free_bytes, work_root, job_id, stage="pass1_checkpoint")
                Image.fromarray(arr, mode="RGB").save(pass1_checkpoint, format="PNG", compress_level=1)
                print(f"[checkpoint] Saved Pass 1 checkpoint ({arr.shape[1]}x{arr.shape[0]})", flush=True)

        if arr.shape[1] < target_w or arr.shape[0] < target_h:
            rem = max(target_w / arr.shape[1], target_h / arr.shape[0])
            ensure_remote_disk_space(work_root, min_free_bytes, work_root, job_id, stage="pass2")
            if rem <= 2.05 and model_preset != "anime":
                m2 = download_model("RealESRGAN_x2plus.pth", models_dir, work_root, job_id, min_free_bytes)
                arr = upscale_tiled(arr, m2, tile_size=tile_size, overlap=overlap)
            else:
                m4 = download_model(primary_model_name, models_dir, work_root, job_id, min_free_bytes)
                arr = upscale_tiled(arr, m4, tile_size=tile_size, overlap=overlap)

    out_img = resize_final(Image.fromarray(arr, mode="RGB"), target_w, target_h, resize_mode)

    ensure_remote_disk_space(work_root, min_free_bytes, work_root, job_id, stage="save_output")
    t_save = time.time()
    tmp_out = job_dir / f"{output_filename}.part"
    if ext == "jpg":
        out_img.save(tmp_out, format="JPEG", quality=96, subsampling=0)
    else:
        out_img.save(tmp_out, format="PNG", compress_level=6)
    tmp_out.replace(output_path)
    out_size = output_path.stat().st_size
    print(
        f"[done] Saved {output_path} ({out_img.size[0]}x{out_img.size[1]}, {out_size / (1024 * 1024):.2f} MB) in {time.time() - t_save:.1f}s",
        flush=True,
    )

    if pass1_checkpoint.exists():
        pass1_checkpoint.unlink(missing_ok=True)

    ensure_remote_disk_space(
        work_root,
        max(min_free_bytes, int(out_size * 1.5)),
        work_root,
        job_id,
        stage="split_download_chunks",
    )
    split_file_to_chunks(
        output_path,
        job_dir / "download_chunks",
        chunk_size=chunk_size,
        metadata={
            "job_id": job_id,
            "width": out_img.size[0],
            "height": out_img.size[1],
            "format": ext,
        },
    )


def run_self_test() -> int:
    assert compute_target_size(735, 1041, "8k") == (5422, 7680)
    assert compute_target_size(1920, 1080, "4k") == (3840, 2160)
    assert compute_target_size(1000, 1000, "7680x4320", "aspect") == (4320, 4320)
    assert compute_target_size(1000, 1000, "7680x4320", "cover") == (7680, 4320)
    assert tile_positions(500, 512, 64) == [(0, 500)]
    assert tile_positions(1000, 512, 64) == [(0, 512), (448, 960), (488, 1000)]

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        job_dir = root / "jobs" / "job1"
        job_dir.mkdir(parents=True)
        stale_dir = root / "jobs" / "old_job"
        stale_dir.mkdir(parents=True)
        (stale_dir / "junk.bin").write_bytes(b"x" * 1024)

        # Should pass normal disk guard
        free = ensure_remote_disk_space(root, 1024, root, active_job_id="job1", stage="test_ok")
        assert free >= 1024

        # Should fail closed when required bytes exceed total capacity and clean stale job
        failed = False
        try:
            ensure_remote_disk_space(root, 10 ** 18, root, active_job_id="job1", stage="test_fail")
        except RuntimeError as exc:
            failed = "DISK_SPACE_ERROR" in str(exc)
        assert failed and not stale_dir.exists() and job_dir.exists()

        # Chunk splitting + manifest SHA-256 verification
        src = job_dir / "sample.png"
        payload = os.urandom(250_000)
        src.write_bytes(payload)
        mpath = split_file_to_chunks(
            src,
            job_dir / "download_chunks",
            chunk_size=65_536,
            metadata={"job_id": "job1", "width": 5422, "height": 7680, "format": "png"},
        )
        manifest = json.loads(mpath.read_text(encoding="utf-8"))
        assert manifest["chunk_count"] == 4
        assert manifest["sha256"] == hashlib.sha256(payload).hexdigest()
        rebuilt = b"".join((job_dir / "download_chunks" / c["filename"]).read_bytes() for c in manifest["chunks"])
        assert rebuilt == payload

    print("remote_upscale_worker self-test PASSED")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Colab GPU tiled image upscaling worker")
    parser.add_argument("--config", default=DEFAULT_CONFIG_PATH, help="Path to job_config.json")
    parser.add_argument("--self-test", action="store_true", help="Run offline unit self-test")
    args = parser.parse_args()

    if args.self_test:
        return run_self_test()

    run_job(Path(args.config))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
