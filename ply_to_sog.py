#!/usr/bin/env python3
"""Batch-convert large 3DGS PLY files to SOG with @playcanvas/splat-transform and validate each result.

Python port of ply-to-sog.mjs: same options, output layout, checks and report. The conversion itself is
done by the splat-transform CLI installed in ./node_modules (run `yarn install` once), so Node.js 22+ is
still required. Only --render-check needs numpy and Pillow.
"""
from __future__ import annotations

import json
import math
import os
import re
import shutil
import signal
import struct
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

HERE = Path(__file__).resolve().parent
CLI = HERE / "node_modules" / "@playcanvas" / "splat-transform" / "bin" / "cli.mjs"

HELP = """Usage: python ply_to_sog.py <input.ply|dir>... [options]

Directories are scanned recursively for *.ply (road_mesh*.ply and files under --min-mb are skipped).

Options:
  --format <sog|unbundled|streamed|lod|auto>
                          sog = one bundled .sog (default; fails on very large scenes because a single
                          WebP image gets too big); unbundled = meta.json + WebP images (what the browser
                          loads as a single SOG); streamed = chunked Streamed SOG, LOD 0 only, full
                          fidelity (lod-meta.json); lod = Streamed SOG with --lod-levels levels, each
                          decimated to --lod-ratio of the previous one (what lodStreaming loads);
                          auto = unbundled up to --streamed-above-m splats, streamed above
  --lod-levels <n>        lod: number of LOD levels including LOD 0 (default: 4)
  --lod-ratio <r>         lod: splat fraction kept per level, 0 < r < 1 (default: 0.3)
  --streamed-above-m <n>  auto: splat count (millions) above which streamed is used (default: 30)
  --beside                Write next to each input as <input dir>/sog/{meta.json|lod-meta.json}
  --lod-chunk-count <k>   Streamed: gaussians per chunk in K (tool default: 512)
  --lod-chunk-extent <m>  Streamed: chunk size in world units (tool default: 16)
  --out <dir>             Output directory (default: ./out)
  --overwrite             Re-convert even if the output already exists
  --verify-only           Only verify existing outputs, never convert
  --gpu <n|cpu>           GPU adapter index for SOG compression (default: auto)
  --sh-color-error <n>    SH palette colour-error target in 8-bit levels (default: tool default)
  --sh-palette-size <n>   Fixed SH palette size (overrides --sh-color-error)
  --sh-iterations <n>     k-means iterations when --sh-palette-size is set
  --filter-harmonics <n>  Drop SH bands above n (lossy, off by default)
  --webp-effort <0-9>     Lossless WebP effort (higher = smaller, slower)
  --max-workers <n>       Encoder worker threads (0 = inline); fewer lowers peak memory
  --verbose               Pass --verbose to splat-transform
  --skip-stats            Skip the per-column drift comparison (reads both files in full); count, SH bands and model are still checked
  --max-drift <x>         Max mean drift of non-SH, non-rotation columns, as a fraction of stdDev (default: 0.02)
  --max-sh-levels <n>     Max mean drift of f_rest_* columns in 8-bit colour levels (default: 2)
  --render-check          Render PLY and SOG from fixed cameras and compare (PSNR; needs numpy and Pillow)
  --render-max-m <n>      Above n million splats the render check uses a sphere cut instead (default: 20)
  --render-radius <m>     Radius of that sphere around the scene median (default: 40)
  --views "x,y,z;..."     Camera offsets from the scene median (default: 15,0,15;-15,0,15;15,0,-15)
  --min-psnr <db>         Minimum acceptable PSNR for --render-check (default: 35)
  --min-mb <n>            Directory scan size floor in MB (default: 100)
  --keep-renders          Keep rendered WebP images
  --report <file>         JSON report path (default: <out>/report.json)
"""

# Largest SH-band-1 basis magnitude, converting an SH coefficient error into colour levels.
SH_BASIS_MAX = 0.4886

FORMATS = ("sog", "unbundled", "streamed", "lod", "auto")


class UsageError(Exception):
    pass


@dataclass
class Options:
    inputs: list[Path] = field(default_factory=list)
    out: Path = HERE / "out"
    format: str = "sog"
    streamed_above_m: float = 30
    beside: bool = False
    lod_chunk_count: Optional[str] = None
    lod_chunk_extent: Optional[str] = None
    lod_levels: int = 4
    lod_ratio: float = 0.3
    overwrite: bool = False
    verify_only: bool = False
    gpu: Optional[str] = None
    sh_color_error: Optional[str] = None
    sh_palette_size: Optional[str] = None
    sh_iterations: Optional[str] = None
    filter_harmonics: Optional[str] = None
    webp_effort: Optional[str] = None
    max_workers: Optional[str] = None
    verbose: bool = False
    max_drift: float = 0.02
    max_sh_levels: float = 2
    skip_stats: bool = False
    render_check: bool = False
    render_max_m: float = 20
    render_radius: float = 40
    views: list[str] = field(default_factory=lambda: ["15,0,15", "-15,0,15", "15,0,-15"])
    min_psnr: float = 35
    min_mb: float = 100
    keep_renders: bool = False
    report: Optional[Path] = None


def _number(flag: str, value: str) -> float:
    try:
        return float(value)
    except ValueError:
        raise UsageError(f"{flag} needs a number, got {value!r}") from None


def _lod_levels(value: str) -> int:
    number = _number("--lod-levels", value)
    if number != int(number) or number < 2:
        raise UsageError("--lod-levels must be an integer >= 2")
    return int(number)


def _lod_ratio(value: str) -> float:
    number = _number("--lod-ratio", value)
    if not 0 < number < 1:
        raise UsageError("--lod-ratio must be between 0 and 1")
    return number


def _format(value: str) -> str:
    if value not in FORMATS:
        raise UsageError("--format must be sog, unbundled, streamed, lod or auto")
    return value


# Options that take a value: flag -> (attribute, converter).
VALUE_OPTIONS: dict[str, tuple[str, Callable[[str], Any]]] = {
    "--out": ("out", lambda v: Path(v).resolve()),
    "--format": ("format", _format),
    "--lod-levels": ("lod_levels", _lod_levels),
    "--lod-ratio": ("lod_ratio", _lod_ratio),
    "--streamed-above-m": ("streamed_above_m", lambda v: _number("--streamed-above-m", v)),
    "--lod-chunk-count": ("lod_chunk_count", str),
    "--lod-chunk-extent": ("lod_chunk_extent", str),
    "--gpu": ("gpu", str),
    "--sh-color-error": ("sh_color_error", str),
    "--sh-palette-size": ("sh_palette_size", str),
    "--sh-iterations": ("sh_iterations", str),
    "--filter-harmonics": ("filter_harmonics", str),
    "--webp-effort": ("webp_effort", str),
    "--max-workers": ("max_workers", str),
    "--max-drift": ("max_drift", lambda v: _number("--max-drift", v)),
    "--max-sh-levels": ("max_sh_levels", lambda v: _number("--max-sh-levels", v)),
    "--render-max-m": ("render_max_m", lambda v: _number("--render-max-m", v)),
    "--render-radius": ("render_radius", lambda v: _number("--render-radius", v)),
    "--views": ("views", lambda v: [s.strip() for s in v.split(";") if s.strip()]),
    "--min-psnr": ("min_psnr", lambda v: _number("--min-psnr", v)),
    "--min-mb": ("min_mb", lambda v: _number("--min-mb", v)),
    "--report": ("report", lambda v: Path(v).resolve()),
}

FLAG_OPTIONS = {
    "--overwrite": "overwrite",
    "--beside": "beside",
    "--verify-only": "verify_only",
    "--skip-stats": "skip_stats",
    "--render-check": "render_check",
    "--keep-renders": "keep_renders",
    "--verbose": "verbose",
}


def parse_args(argv: list[str]) -> Options:
    opts = Options()
    i = 0
    while i < len(argv):
        arg = argv[i]
        i += 1
        if arg in ("-h", "--help"):
            sys.stdout.write(HELP)
            sys.exit(0)
        if not arg.startswith("--"):
            opts.inputs.append(Path(arg).resolve())
        elif arg in VALUE_OPTIONS:
            if i >= len(argv):
                raise UsageError(f"{arg} needs a value")
            attr, convert = VALUE_OPTIONS[arg]
            setattr(opts, attr, convert(argv[i]))
            i += 1
        elif arg in FLAG_OPTIONS:
            setattr(opts, FLAG_OPTIONS[arg], True)
        else:
            raise UsageError(f"Unknown option {arg}\n\n{HELP}")
    if not opts.inputs:
        raise UsageError(f"No input given\n\n{HELP}")
    if opts.skip_stats and opts.render_check:
        raise UsageError("--skip-stats cannot be combined with --render-check")
    if opts.report is None:
        opts.report = opts.out / "report.json"
    return opts


def node_executable() -> str:
    node = os.environ.get("PLY_TO_SOG_NODE") or shutil.which("node")
    if not node:
        raise RuntimeError("Node.js not found; install Node 22+ or set PLY_TO_SOG_NODE")
    return node


# Dawn/Vulkan can crash while tearing down once the work is finished; the output is complete if the final "done in" line printed.
NATIVE_CRASH = {signal.SIGSEGV, signal.SIGABRT, signal.SIGILL}
DONE_LINE = re.compile(r"^done in [\dhms. ]+(\[.*\])?$")


def run_cli(args: list[str]) -> str:
    """Run splat-transform and return its combined output."""
    if not CLI.exists():
        raise RuntimeError(f"{CLI} not found; run `yarn install` in {HERE}")
    result = subprocess.run(
        [node_executable(), str(CLI), "--no-tty", *args],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        encoding="utf-8",
        errors="replace",
    )
    if result.returncode == 0:
        return result.stdout
    sig = signal.Signals(-result.returncode) if result.returncode < 0 else None
    lines = result.stdout.rstrip().split("\n")
    if sig in NATIVE_CRASH and DONE_LINE.match(lines[-1].strip()):
        sys.stderr.write(f"   warn splat-transform crashed with {sig.name} after finishing; output kept\n")
        return result.stdout
    how = f"was killed by {sig.name}" if sig else f"exited with {result.returncode}"
    raise RuntimeError(f"splat-transform {how}\n" + "\n".join(lines[-15:]))


def extract_json(text: str) -> Any:
    start = text.find("{\n")
    end = text.rfind("}")
    if start < 0 or end < start:
        raise RuntimeError(f"No JSON in output:\n{text[-500:]}")
    return json.loads(text[start : end + 1])


def source(file: Path, actions: Optional[list[str]] = None) -> list[str]:
    """Streamed SOG indexes hold several LODs; always read LOD 0 so counts and stats match the source PLY."""
    actions = actions or []
    if file.name == "lod-meta.json":
        return [str(file), "-L", "0", *actions]
    return [str(file), *actions]


def info(file: Path) -> dict:
    return extract_json(run_cli([*source(file), "--info", "json", "null"]))


def stats(file: Path) -> dict:
    return extract_json(run_cli([*source(file), "--stats", "json", "null"]))


def size_of(path: Path) -> int:
    if path.is_file():
        return path.stat().st_size
    return sum(f.stat().st_size for f in path.rglob("*") if f.is_file())


def scan(path: Path, min_bytes: float) -> list[Path]:
    if path.is_file():
        return [path]
    found: list[Path] = []
    for entry in sorted(path.iterdir()):
        if entry.is_dir():
            found.extend(scan(entry, min_bytes))
        elif (
            entry.suffix.lower() == ".ply"
            and not entry.name.lower().startswith("road_mesh")
            and entry.stat().st_size >= min_bytes
        ):
            found.append(entry)
    return found


def output_stem(input_path: Path) -> str:
    parent = input_path.parent
    return parent.parent.name if parent.name == "point_cloud" else input_path.stem


def convert_args(opts: Options, fmt: str, input_path: Path, output: Path, extra_lods: list[Path]) -> list[str]:
    args = ["-w"]
    if opts.gpu is not None:
        args += ["-g", opts.gpu]
    if opts.webp_effort is not None:
        args += ["--webp-effort", opts.webp_effort]
    if opts.max_workers is not None:
        args += ["--max-workers", opts.max_workers]
    if opts.verbose:
        args.append("--verbose")
    if opts.sh_palette_size is not None:
        args += ["--sh-palette-size", opts.sh_palette_size]
    elif opts.sh_color_error is not None:
        args += ["--sh-color-error", opts.sh_color_error]
    if opts.sh_iterations is not None:
        args += ["-i", opts.sh_iterations]
    if opts.lod_chunk_count is not None:
        args += ["--lod-chunk-count", opts.lod_chunk_count]
    if opts.lod_chunk_extent is not None:
        args += ["--lod-chunk-extent", opts.lod_chunk_extent]
    args += ["--memory", str(input_path)]
    if fmt in ("streamed", "lod"):
        args += ["-l", "0"]
    # Coarser levels are separate PLY files, tagged with their level.
    for level, file in enumerate(extra_lods, start=1):
        args += [str(file), "-l", str(level)]
    args.append("--filter-nan")
    if opts.filter_harmonics is not None:
        args += ["-H", opts.filter_harmonics]
    args.append(str(output))
    return args


def write_lod_levels(opts: Options, input_path: Path, directory: Path) -> list[Path]:
    """Write LOD levels 1..n-1 as PLY files, each decimated from the previous level, in level order."""
    files: list[Path] = []
    previous = input_path
    gpu = ["-g", opts.gpu] if opts.gpu is not None else []
    for level in range(1, opts.lod_levels):
        file = directory / f"lod{level}.ply"
        run_cli(["-w", *gpu, str(previous), "--filter-nan", "--decimate", f"{opts.lod_ratio * 100:g}%", str(file)])
        files.append(file)
        previous = file
    return files


def compare_stats(a: dict, b: dict) -> dict:
    """Worst per-column mean drift: core columns in stdDevs, SH-rest columns in 8-bit colour levels.

    rot_* is skipped: SOG stores q and -q as the same rotation, so those marginals legitimately differ.
    """
    sa = a["stats"][0]
    sb = b["stats"][0]
    worst = {"core": {"column": "", "drift": 0.0}, "sh": {"column": "", "drift": 0.0}}
    for i, column in enumerate(sa["columns"]):
        if column not in sb["columns"] or column.startswith("rot_"):
            continue
        j = sb["columns"].index(column)
        # Mean only: splat-transform's median is a histogram estimate, off by metres on scenes with outliers.
        delta = abs(sa["data"]["mean"][i] - sb["data"]["mean"][j])
        is_sh = column.startswith("f_rest_")
        drift = delta * 255 * SH_BASIS_MAX if is_sh else delta / max(sa["data"]["stdDev"][i], 1e-9)
        group = worst["sh" if is_sh else "core"]
        if drift > group["drift"]:
            group["column"] = column
            group["drift"] = drift
    return worst


def psnr_of(file_a: Path, file_b: Path) -> dict:
    try:
        import numpy as np
        from PIL import Image
    except ImportError as err:
        raise RuntimeError("--render-check needs numpy and Pillow: pip install numpy pillow") from err

    def load(path: Path) -> Any:
        with Image.open(path) as image:
            return np.asarray(image.convert("RGB"), dtype=np.float64)

    a = load(file_a)
    b = load(file_b)
    if a.shape != b.shape:
        raise RuntimeError("Rendered images differ in size")
    mse = float(np.mean((a - b) ** 2))
    return {
        "psnr": math.inf if mse == 0 else 10 * math.log10(255 * 255 / mse),
        "flat": float(np.var(a)) < 4,
    }


def sample_center(ply_path: Path, count: int) -> list[float]:
    """A real splat near the scene middle: of ~1000 evenly sampled splats, the one closest to their per-axis median."""
    with open(ply_path, "rb") as handle:
        text = handle.read(16384).decode("latin1")
        marker = "end_header\n"
        found = text.find(marker)
        props = re.findall(r"^property float (\w+)$", text[: found + len(marker)], re.M) if found >= 0 else []
        stride = len(props) * 4
        if found < 0 or stride == 0 or any(p not in props for p in ("x", "y", "z")):
            raise RuntimeError("unsupported PLY layout for sampling")
        end = found + len(marker)
        ix, iy, iz = (props.index(p) for p in ("x", "y", "z"))
        samples: list[tuple[float, float, float]] = []
        step = max(1, count // 1000)
        for i in range(0, count, step):
            handle.seek(end + i * stride)
            row = handle.read(stride)
            samples.append(
                (
                    struct.unpack_from("<f", row, ix * 4)[0],
                    struct.unpack_from("<f", row, iy * 4)[0],
                    struct.unpack_from("<f", row, iz * 4)[0],
                )
            )
    median = [sorted(s[k] for s in samples)[len(samples) >> 1] for k in range(3)]
    best = min(samples, key=lambda s: math.dist(s, median))
    return [round(v, 3) for v in best]


def fmt(value: float) -> str:
    """Compact decimal text for CLI arguments (1.5, -226, 0.001)."""
    return f"{value:.3f}".rstrip("0").rstrip(".") or "0"


def render_check(opts: Options, input_path: Path, output: Path, median: list[float], stem: str, sphere: bool) -> list[dict]:
    centre = ",".join(fmt(v) for v in median)
    # Scenes too big for the renderer's GPU residency are cut to a sphere around the views (same cut on both sides).
    actions = ["-S", f"{centre},{fmt(opts.render_radius)}"] if sphere else []
    results = []
    for index, view in enumerate(opts.views):
        dx, dy, dz = (float(v) for v in view.split(","))
        cam = ",".join(fmt(m + d) for m, d in zip(median, (dx, dy, dz)))
        cam_args = ["--camera-pos", cam, "--camera-target", centre, "--resolution", "1280x720"]
        a = opts.out / f"{stem}.ply.{index}.webp"
        b = opts.out / f"{stem}.sog.{index}.webp"
        run_cli(["-w", *source(input_path, actions), str(a), *cam_args])
        run_cli(["-w", *source(output, actions), str(b), *cam_args])
        results.append({"view": view, **psnr_of(a, b)})
        if not opts.keep_renders:
            a.unlink(missing_ok=True)
            b.unlink(missing_ok=True)
    return results


def resolve_format(opts: Options, splat_count: int) -> str:
    """`auto` from the splat count: a single WebP image per attribute fails on very large scenes."""
    if opts.format != "auto":
        return opts.format
    return "streamed" if splat_count > opts.streamed_above_m * 1e6 else "unbundled"


def output_path(opts: Options, fmt_name: str, input_path: Path, stem: str) -> Path:
    directory = input_path.parent / "sog" if opts.beside else opts.out / stem
    if fmt_name in ("streamed", "lod"):
        return directory / "lod-meta.json"
    if fmt_name == "unbundled":
        return directory / "meta.json"
    return directory / f"{stem}.sog" if opts.beside else opts.out / f"{stem}.sog"


def round1(value: float) -> float:
    return math.floor(value * 10 + 0.5) / 10


def process_one(opts: Options, input_path: Path) -> dict:
    stem = output_stem(input_path)
    row: dict[str, Any] = {"input": str(input_path), "checks": [], "ok": True}

    def fail(msg: str) -> None:
        row["ok"] = False
        row["checks"].append(f"FAIL {msg}")

    def note(msg: str) -> None:
        row["checks"].append(f"ok   {msg}")

    timings: dict[str, float] = {}
    row["timings"] = timings

    def timed(name: str, fn: Callable[[], Any]) -> Any:
        started = time.monotonic()
        try:
            return fn()
        finally:
            timings[name] = round1(time.monotonic() - started)

    in_size = input_path.stat().st_size
    in_info = timed("info", lambda: info(input_path))
    fmt_name = resolve_format(opts, in_info["numGaussians"])
    output = output_path(opts, fmt_name, input_path, stem)
    row.update(
        format=fmt_name,
        output=str(output),
        inputBytes=in_size,
        count=in_info["numGaussians"],
        shBands=in_info["shBands"],
    )

    exists = output.exists()
    if not opts.verify_only and (opts.overwrite or not exists):
        started = time.monotonic()
        output.parent.mkdir(parents=True, exist_ok=True)
        level_dir: Optional[Path] = None
        level_files: list[Path] = []
        try:
            if fmt_name == "lod":
                level_dir = opts.out / f".lod-{stem}"
                level_dir.mkdir(parents=True, exist_ok=True)
                level_files = write_lod_levels(opts, input_path, level_dir)
            log = run_cli(convert_args(opts, fmt_name, input_path, output, level_files))
            peak = re.search(r"\[(peak[^\]]*)\]", log)
            row["peak"] = peak.group(1) if peak else None
        finally:
            if level_dir is not None:
                shutil.rmtree(level_dir, ignore_errors=True)
        row["convertSeconds"] = round1(time.monotonic() - started)
        timings["convert"] = row["convertSeconds"]
    elif not exists:
        raise RuntimeError(f"{output} does not exist (--verify-only)")

    out_size = size_of(output if fmt_name == "sog" else output.parent)
    row["outputBytes"] = out_size
    row["ratio"] = round1(in_size / out_size)

    out_info = timed("info-out", lambda: info(output))
    expected_bands = (
        min(in_info["shBands"], int(opts.filter_harmonics)) if opts.filter_harmonics is not None else in_info["shBands"]
    )
    if out_info["numGaussians"] != in_info["numGaussians"]:
        fail(f"count {in_info['numGaussians']} -> {out_info['numGaussians']}")
    else:
        note(f"count {in_info['numGaussians']:,} preserved")
    if out_info["shBands"] != expected_bands:
        fail(f"SH bands {in_info['shBands']} -> {out_info['shBands']}")
    else:
        note(f"SH bands {out_info['shBands']}")
    if out_info.get("model") != in_info.get("model"):
        fail(f"model {in_info.get('model')} -> {out_info.get('model')}")

    if fmt_name == "lod":
        lod_meta = json.loads(output.read_text(encoding="utf-8"))
        if lod_meta.get("lodLevels") != opts.lod_levels:
            fail(f"LOD levels {opts.lod_levels} -> {lod_meta.get('lodLevels')}")
        else:
            counts = lod_meta.get("counts")
            detail = f" ({' / '.join(f'{c:,}' for c in counts)} splats)" if counts else ""
            note(f"{lod_meta['lodLevels']} LOD levels{detail}")
        row["lodCounts"] = lod_meta.get("counts")

    s_in: Optional[dict] = None
    if opts.skip_stats:
        note("drift comparison skipped (--skip-stats)")
    else:
        s_in = timed("stats-in", lambda: stats(input_path))
        s_out = timed("stats-out", lambda: stats(output))
        worst = compare_stats(s_in, s_out)
        row["worstDrift"] = worst
        for group, limit, unit in (("core", opts.max_drift, " (x stdDev)"), ("sh", opts.max_sh_levels, " colour levels")):
            w = worst[group]
            if not w["column"]:
                continue
            if w["drift"] > limit:
                fail(f"{group} drift {w['drift']:.4f}{unit} on {w['column']} > {fmt_limit(limit)}")
            else:
                note(f"{group} drift {w['drift']:.5f}{unit} ({w['column']}) <= {fmt_limit(limit)}")

    if opts.render_check:
        assert s_in is not None
        big = in_info["numGaussians"] / 1e6 > opts.render_max_m
        columns = s_in["stats"][0]["columns"]
        ix = columns.index("x")
        stats_median = [round(s_in["stats"][0]["data"]["median"][ix + k], 3) for k in range(3)]
        median = sample_center(input_path, in_info["numGaussians"]) if big else stats_median
        renders = render_check(opts, input_path, output, median, stem, big)
        row["renders"] = [
            {"view": r["view"], "psnr": None if math.isinf(r["psnr"]) else round(r["psnr"], 2), "flat": r["flat"]}
            for r in renders
        ]
        worst_psnr = min(r["psnr"] for r in renders)
        scope = f" ({fmt_limit(opts.render_radius)} m sphere)" if big else ""
        if all(r["flat"] for r in renders):
            fail(f"render views are blank{scope}; adjust --views")
        elif worst_psnr < opts.min_psnr:
            fail(f"PSNR {worst_psnr:.2f} dB < {fmt_limit(opts.min_psnr)}{scope}")
        else:
            note(f"PSNR min {worst_psnr:.2f} dB over {len(renders)} views{scope}")
    return row


def fmt_limit(value: float) -> str:
    return f"{value:g}"


def gb(n: float) -> str:
    return f"{n / 1073741824:.2f} GB"


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except AttributeError:
            pass
    try:
        opts = parse_args(sys.argv[1:])
        opts.out.mkdir(parents=True, exist_ok=True)
        files: list[Path] = []
        for path in opts.inputs:
            files.extend(scan(path, opts.min_mb * 1048576))
        if not files:
            raise RuntimeError("No PLY files found")
    except (UsageError, RuntimeError, OSError) as err:
        sys.stderr.write(f"{err}\n")
        return 2

    rows = []
    for file in files:
        sys.stdout.write(f"\n== {file}\n")
        sys.stdout.flush()
        try:
            row = process_one(opts, file)
            rows.append(row)
            seconds = f", {row['convertSeconds']}s" if row.get("convertSeconds") else ""
            peak = f", {row['peak']}" if row.get("peak") else ""
            sys.stdout.write(f"   {gb(row['inputBytes'])} -> {gb(row['outputBytes'])} (x{row['ratio']:g}){seconds}{peak}\n")
            phases = ", ".join(f"{k} {v}s" for k, v in row.get("timings", {}).items())
            if phases:
                sys.stdout.write(f"   phases: {phases}\n")
            for check in row["checks"]:
                sys.stdout.write(f"   {check}\n")
        except (RuntimeError, OSError, ValueError, KeyError) as err:
            rows.append({"input": str(file), "ok": False, "checks": [f"FAIL {err}"]})
            sys.stdout.write(f"   FAIL {err}\n")
        sys.stdout.flush()

    assert opts.report is not None
    opts.report.parent.mkdir(parents=True, exist_ok=True)
    opts.report.write_text(json.dumps(rows, indent=2), encoding="utf-8")
    failed = sum(1 for r in rows if not r["ok"])
    sys.stdout.write(f"\n{len(rows) - failed}/{len(rows)} passed. Report: {opts.report}\n")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
