---
name: colab-image-upscale
description: >-
  Upscale images to 4K, 8K, or custom resolution on Colab GPU via colab
  --auth=adc with GPU/resolution confirmation, keep-alive, disk guard, and
  resumable transfer. Use for 高清化图片, 图片放大到8K/4K, or 用Colab超分图片.
---

# Colab Image Upscale

Run faithful GPU super-resolution on Google Colab using `colab --auth=adc`,
with mandatory user confirmation before allocating billable GPUs and built-in
keep-alive, disk guard, and resumable chunked transfer protections.

## Mandatory Pre-Flight Confirmation

Never allocate a Colab GPU before completing Steps 1 and 2:

1. **Inspect the local source image first**:
   ```bash
   python3 ~/.gemini/config/plugins/agy-harness/skills/colab-image-upscale/scripts/colab_upscale_runner.py inspect --input "<source_image_path>"
   ```
   Verify the file exists, note its exact pixel width and height, aspect ratio,
   file size, and available local disk space. If the user's path has a typo,
   search the directory and confirm the exact file first.

2. **Ask the user to confirm before provisioning Colab**:
   Always confirm at least these two choices (use `ask_question` when available):
   - **Colab GPU machine**:
     - `T4` (Recommended: economical, 16 GB VRAM, fast with FP16 tiled inference)
     - `L4` (24 GB VRAM)
     - `A100` (40/80 GB VRAM)
     - `G4` or `H100`
     - Optional: fallback GPU order and retry schedule when Colab returns HTTP 503 capacity errors (e.g., retry every 30s for up to 10 minutes).
   - **Target resolution**:
     - `8k` (long edge 7680 px, preserving original aspect ratio)
     - `4k` (long edge 3840 px, preserving original aspect ratio)
     - `2k` (long edge 2560 px, preserving original aspect ratio)
     - Exact dimensions such as `7680x4320` (confirm fit vs. center-crop) or custom long edge.
   - Optional defaults to state briefly: lossless PNG output (`--format png`) and faithful super-resolution preset (`--model faithful`, using `RealESRGAN_x4plus` + `RealESRGAN_x2plus`).

## Execution Procedure

Always authenticate with `colab --auth=adc` so macOS never triggers login
keychain `-25244` prompts.

Run the bundled orchestrator script:

```bash
python3 ~/.gemini/config/plugins/agy-harness/skills/colab-image-upscale/scripts/colab_upscale_runner.py run \
  --input "<source_image_path>" \
  --output "<output_image_path>" \
  --gpu T4 \
  --resolution 8k \
  --format png \
  --model faithful \
  --retry-interval 30 \
  --max-wait 600 \
  --chunk-mb 4 \
  --keepalive-interval 60 \
  --min-remote-free-gb 2.5
```

Useful flags:
- `--fallback-gpus L4,A100`: automatically try fallback GPUs if the primary GPU times out with HTTP 503.
- `--resize-mode aspect|cover|stretch`: controls how exact `WxH` targets handle aspect ratio differences (default `aspect`).
- `--resume --session <name>`: reattach to an existing session and resume interrupted chunk uploads, Pass 2 inference, or chunk downloads without repeating verified work.
- `--keep-on-download-fail`: keep the Colab VM alive if download fails mid-way so `resume-download` can finish without re-running GPU inference (remember to stop the VM afterward).

To resume only an interrupted download from a still-running session:

```bash
python3 ~/.gemini/config/plugins/agy-harness/skills/colab-image-upscale/scripts/colab_upscale_runner.py resume-download \
  --session "<session_name>" \
  --job-id "<job_id>" \
  --output "<output_image_path>"
```

## Built-In Reliability Mechanisms

1. **Session Keep-Alive (保活机制)**:
   - A serialized background heartbeat thread checks `colab --auth=adc status -s <session>` every `--keepalive-interval` seconds (default 60s) whenever no foreground `colab` command holds the session lock.
   - During GPU inference, [remote_upscale_worker.py](./scripts/remote_upscale_worker.py) flushes `[heartbeat]` tile progress lines to stdout so the Jupyter kernel websocket stays active and avoids Colab idle timeouts.

2. **Disk Capacity Protection (磁盘容量保护机制)**:
   - **Remote VM guard**: Before model downloads, chunk assembly, each inference pass, and final output packaging, the worker checks `/content` free space against `--min-remote-free-gb` (default 2.5 GB, dynamically scaled for large outputs). If low, it safely cleans stale temp chunks and pip/uv caches, then re-checks and aborts before writing if still below threshold.
   - **Local disk guard**: Before starting chunk downloads, the runner verifies free space on the output drive is at least `max(500 MB, 2.5 * output_size)` to hold chunks plus the assembled output file.
   - **Post-step cleanup**: Remote upload chunks are deleted immediately after full-file SHA-256 verification; local resume chunks are removed only after final output SHA-256 verification succeeds.

3. **Anti-Interruption & Resumable Chunked Transfer (上传下载防中断与断点重传机制)**:
   - Both upload and download split files into deterministic chunks (`--chunk-mb`, default 4 MB) with per-chunk and full-file SHA-256 checksums.
   - Each chunk writes to a `.part` temporary file, retries with exponential backoff (`--transfer-retries`, default 5), verifies its SHA-256 hash, and renames atomically.
   - Re-running after a network drop or timeout inspects existing remote/local chunks, skips all SHA-256-verified chunks, and transfers only missing or corrupted chunks.

## Post-Run Verification and Cleanup

1. Confirm local output exists, matches the requested pixel dimensions, and passes SHA-256 verification.
2. Visually inspect the result with `read_file` to verify crispness and absence of tile seams or distortion.
3. Verify the Colab GPU runtime was stopped and no billable sessions remain:
   ```bash
   colab --auth=adc sessions && colab --auth=adc usage
   ```
   If any orphan session remains, stop it immediately with `colab --auth=adc stop -s <session_name>`.

## Self-Test

Verify both scripts offline after any edit:

```bash
python3 ~/.gemini/config/plugins/agy-harness/skills/colab-image-upscale/scripts/remote_upscale_worker.py --self-test
python3 ~/.gemini/config/plugins/agy-harness/skills/colab-image-upscale/scripts/colab_upscale_runner.py --self-test
```
