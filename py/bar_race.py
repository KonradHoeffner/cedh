#!/usr/bin/env python3
"""Create bar-chart-race presentation videos from the cEDH gh-pages history.

The script reads `data/cards.json` and `data/decks.json` from a git branch
(by default the repaired `backfill-history` branch), filters cards, ranks them
per snapshot by one of the metrics stored in cards.json, and renders a
1920x1080 video with pycairo + ffmpeg.

Requirements:
  - python3 with pycairo (`import cairo`)
  - ffmpeg
  - git checkout containing the branch with data/cards.json history

Examples:
  # Top 20 mono-blue cards by Supercent (0-100% scale)
  python3 py/bar_race.py \
    --metric supercent --identity U --top 20 \
    --title "Top 20 Mono-Blue Cards — cEDH Supercent" \
    --output dist/cedh-top20-blue-supercent-race.mp4

  # Top 10 cards overall by inclusion rate in all tracked decks
  python3 py/bar_race.py \
    --metric percent --identity any --top 10 \
    --title "Top 10 Cards — cEDH Inclusion Rate" \
    --output dist/cedh-top10-overall-percent.mp4

  # Limit the time range and render a landscape or vertical/short variant
  python3 py/bar_race.py \
    --metric supercent --identity U --top 10 \
    --start 2025-01-01 --end 2026-12-21 --width 1080 --height 1920 \
    --output dist/short-blue-2025-2026.mp4
"""

import argparse
import colorsys
import json
import math
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import cairo

# ---------------------------------------------------------------------------
# Styling
# ---------------------------------------------------------------------------

BG = (0.055, 0.086, 0.165)
CARD_LINE = (0.20, 0.27, 0.40)
TEXT = (0.93, 0.95, 0.98)
DIM = (0.58, 0.65, 0.76)
GRID = (0.16, 0.22, 0.34)
PROGRESS = (0.38, 0.65, 0.98)
FONT = "Adwaita Sans"

COLOR_NAMES = {
    "W": "White",
    "U": "Blue",
    "B": "Black",
    "R": "Red",
    "G": "Green",
}


class CatFileBatch:
    """Persistent `git cat-file --batch` reader for fast blob access."""

    def __init__(self, cwd):
        self.proc = subprocess.Popen(
            ["git", "cat-file", "--batch"],
            cwd=cwd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        )

    def get(self, spec):
        self.proc.stdin.write((spec + "\n").encode())
        self.proc.stdin.flush()
        header = self.proc.stdout.readline().decode().strip()
        if header.endswith(" missing"):
            return None
        parts = header.split()
        size = int(parts[2])
        data = self.proc.stdout.read(size)
        self.proc.stdout.read(1)
        return data

    def close(self):
        self.proc.stdin.close()
        self.proc.wait()


def rgb(ctx, color, alpha=1.0):
    ctx.set_source_rgba(color[0], color[1], color[2], alpha)


def select_font(ctx, size, bold=False):
    ctx.select_font_face(
        FONT,
        cairo.FONT_SLANT_NORMAL,
        cairo.FONT_WEIGHT_BOLD if bold else cairo.FONT_WEIGHT_NORMAL,
    )
    ctx.set_font_size(size)


def text(ctx, s, x, y, size, color=TEXT, bold=False, align="left", alpha=1.0):
    select_font(ctx, size, bold)
    ext = ctx.text_extents(s)
    advance = ext.x_advance
    if align == "right":
        x -= advance
    elif align == "center":
        x -= advance / 2.0
    rgb(ctx, color, alpha)
    ctx.move_to(x, y)
    ctx.show_text(s)
    return advance


def fitted_text(
    ctx,
    s,
    x,
    y,
    size,
    max_width,
    color=TEXT,
    bold=False,
    align="left",
    alpha=1.0,
    min_size=11,
):
    """Draw text shrunk/ellipsized to fit in max_width pixels."""
    current_size = size
    label = s
    while True:
        select_font(ctx, current_size, bold)
        if ctx.text_extents(label).x_advance <= max_width or current_size <= min_size:
            break
        current_size -= 1
    select_font(ctx, current_size, bold)
    if ctx.text_extents(label).x_advance > max_width:
        ellipsis = "…"
        while len(label) > 1:
            candidate = label[:-1].rstrip() + ellipsis
            if ctx.text_extents(candidate).x_advance <= max_width:
                label = candidate
                break
            label = label[:-1]
        else:
            label = ellipsis
    return text(ctx, label, x, y, current_size, color=color, bold=bold, align=align, alpha=alpha)


def make_color(index):
    """Deterministic pleasant color from a golden-angle HSV sequence."""
    hue = (index * 0.618033988749895 + 0.05) % 1.0
    sat = 0.55 if index % 2 == 0 else 0.70
    val = 0.98 if index % 2 == 0 else 0.88
    return colorsys.hsv_to_rgb(hue, sat, val)


BLUE_SHADES = [
    (0.72, 0.93, 1.00),
    (0.45, 0.84, 0.98),
    (0.25, 0.72, 0.95),
    (0.18, 0.62, 0.90),
    (0.10, 0.52, 0.84),
    (0.32, 0.78, 0.95),
    (0.06, 0.42, 0.75),
    (0.40, 0.68, 0.96),
    (0.20, 0.55, 0.82),
    (0.55, 0.88, 1.00),
    (0.08, 0.35, 0.68),
    (0.28, 0.65, 0.92),
    (0.00, 0.48, 0.78),
    (0.48, 0.76, 0.98),
    (0.15, 0.58, 0.88),
    (0.35, 0.82, 0.95),
    (0.05, 0.32, 0.60),
    (0.60, 0.92, 1.00),
    (0.12, 0.45, 0.72),
    (0.25, 0.75, 0.90),
]


def make_blue_color(index):
    """Blue-family bar colours for the classic blue card theme."""
    return BLUE_SHADES[index % len(BLUE_SHADES)]


def make_classic_blue_background(W, H):
    """Paint an original classic blue-cardframe-inspired background."""
    surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, W, H)
    ctx = cairo.Context(surface)

    def rounded_rect(x, y, w, h, r):
        ctx.new_sub_path()
        ctx.arc(x + w - r, y + r, r, -math.pi / 2, 0)
        ctx.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
        ctx.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
        ctx.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
        ctx.close_path()

    scale = min(W / 1920.0, H / 1080.0)
    ctx.set_source_rgb(0.018, 0.045, 0.072)
    ctx.paint()

    margin = max(8.0, 14.0 * scale)
    radius = margin * 2.8
    rounded_rect(margin, margin, W - 2 * margin, H - 2 * margin, radius)
    ctx.set_source_rgb(0.018, 0.055, 0.090)
    ctx.fill_preserve()
    ctx.set_source_rgb(0.010, 0.030, 0.050)
    ctx.set_line_width(margin * 1.15)
    ctx.stroke()

    inset = margin * 2.0
    inner_w = W - 2 * inset
    inner_h = H - 2 * inset
    inner_r = radius * 0.62

    ctx.save()
    rounded_rect(inset, inset, inner_w, inner_h, inner_r)
    ctx.clip()

    grad = cairo.LinearGradient(0, inset, 0, H - inset)
    grad.add_color_stop_rgb(0.0, 0.11, 0.38, 0.52)
    grad.add_color_stop_rgb(0.42, 0.065, 0.27, 0.43)
    grad.add_color_stop_rgb(1.0, 0.025, 0.14, 0.27)
    ctx.set_source(grad)
    ctx.paint()

    # Deterministic mottled smokey/watery texture.
    palettes = [
        (0.025, 0.21, 0.34),
        (0.07, 0.33, 0.51),
        (0.20, 0.52, 0.64),
        (0.045, 0.17, 0.29),
        (0.14, 0.42, 0.56),
    ]
    for i in range(210):
        fx = (math.sin(i * 12.9898 + 1.3) * 43758.5453) % 1.0
        fy = (math.sin(i * 78.233 + 2.7) * 24634.6345) % 1.0
        fr = (math.sin(i * 39.425 + 0.4) * 56445.2345) % 1.0
        cx = inset + fx * inner_w
        cy = inset + fy * inner_h
        rx = inner_w * (0.035 + 0.15 * fr)
        ry = rx * (0.30 + 0.42 * ((fr * 7.13) % 1.0))
        cr, cg, cb = palettes[i % len(palettes)]
        ctx.save()
        ctx.translate(cx, cy)
        ctx.rotate((fr - 0.5) * 2.2)
        ctx.scale(rx, ry)
        ctx.arc(0, 0, 1.0, 0, 2 * math.pi)
        ctx.restore()
        ctx.set_source_rgba(cr, cg, cb, 0.045 + 0.045 * ((i % 5) / 4.0))
        ctx.fill()

    radial = cairo.RadialGradient(
        W * 0.5, H * 0.30, W * 0.04,
        W * 0.5, H * 0.52, W * 0.72,
    )
    radial.add_color_stop_rgba(0.0, 0.45, 0.78, 0.90, 0.11)
    radial.add_color_stop_rgba(0.55, 0.10, 0.35, 0.50, 0.02)
    radial.add_color_stop_rgba(1.0, 0.008, 0.045, 0.085, 0.50)
    ctx.set_source(radial)
    ctx.paint()
    ctx.restore()

    rounded_rect(inset, inset, inner_w, inner_h, inner_r)
    ctx.set_source_rgba(0.58, 0.84, 0.94, 0.22)
    ctx.set_line_width(max(1.2, 1.8 * scale))
    ctx.stroke()

    return surface


def identity_description(identity):
    if not identity:
        return ""
    if identity == "none":
        return "colorless "
    colors = list(identity)
    if len(colors) == 1:
        name = COLOR_NAMES.get(colors[0], colors[0])
        return f"mono-{name} "
    names = "/".join(COLOR_NAMES.get(c, c) for c in colors)
    return f"{names} "


def git_head(repo, branch):
    return subprocess.run(
        ["git", "rev-parse", branch],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def parse_date(value):
    if not value:
        return None
    return datetime.strptime(value, "%Y-%m-%d").date()


def parse_identity(value):
    if value is None:
        return None
    value = value.strip()
    if value.lower() in ("", "any", "all"):
        return None
    if value.lower() in ("none", "colorless", "c"):
        return "none"
    return "".join(sorted(set(ch.upper() for ch in value if ch.isalpha())))


def metric_value(info, metric):
    count = info.get("count", 0)
    if metric == "supercent":
        return float(info.get("supercent", 0))
    if metric == "percent":
        if "percent" in info:
            return float(info["percent"])
        return float(count)
    if metric == "count":
        return float(count)
    raise ValueError(f"unknown metric: {metric}")


def load_frames(args):
    repo = str(Path(args.repo).resolve())
    start_date = parse_date(args.start)
    end_date = parse_date(args.end)
    identity = parse_identity(args.identity)
    metric = args.metric

    log = subprocess.run(
        [
            "git",
            "log",
            "--reverse",
            "--format=%H%x09%cI",
            args.branch,
            "--",
            "data/cards.json",
        ],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    ).stdout

    commits = []
    for line in log.splitlines():
        if not line.strip():
            continue
        sha, ts = line.split("\t")
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        dt = dt.astimezone(timezone.utc)
        d = dt.date()
        if start_date and d < start_date:
            continue
        if end_date and d > end_date:
            continue
        commits.append((sha, dt))

    batch = CatFileBatch(repo)
    frames = []
    try:
        for i, (sha, dt) in enumerate(commits):
            cards_raw = batch.get(f"{sha}:data/cards.json")
            decks_raw = batch.get(f"{sha}:data/decks.json")
            if cards_raw is None or decks_raw is None:
                continue
            cards = json.loads(cards_raw)
            decks = json.loads(decks_raw)
            deck_count = len(decks)
            if deck_count == 0:
                continue

            candidates = []
            for name, info in cards.items():
                if not isinstance(info, dict):
                    continue
                count = info.get("count", 0)
                if count <= 0:
                    continue
                if identity is not None:
                    card_colors = info.get("color_identity") or []
                    if identity == "none":
                        if card_colors:
                            continue
                    elif set(card_colors) != set(identity):
                        continue
                value = metric_value(info, metric)
                candidates.append((value, float(count), name))
            candidates.sort(key=lambda x: (-x[0], -x[1], x[2]))
            top = [
                {"name": name, "value": value, "count": int(count)}
                for value, count, name in candidates[: args.top]
            ]
            frames.append({"date": dt.strftime("%Y-%m-%d"), "decks": deck_count, "top": top})

            if (i + 1) % 250 == 0:
                print(f"parsed {i + 1}/{len(commits)} snapshots", file=sys.stderr)
    finally:
        batch.close()

    if not frames:
        raise SystemExit("No snapshots matched the selected branch/date range.")

    return frames


def maybe_load_cache(args):
    if not args.cache:
        return None
    cache_path = Path(args.cache)
    if not cache_path.exists():
        return None
    try:
        cached = json.loads(cache_path.read_text(encoding="utf-8"))
    except Exception:
        return None
    expected = {
        "branch_tip": git_head(args.repo, args.branch),
        "metric": args.metric,
        "identity": parse_identity(args.identity),
        "top": args.top,
        "start": args.start,
        "end": args.end,
    }
    if all(cached.get(k) == v for k, v in expected.items()):
        print(f"loaded frames from cache {cache_path}", file=sys.stderr)
        return cached["frames"]
    return None


def maybe_save_cache(args, frames):
    if not args.cache:
        return
    payload = {
        "branch_tip": git_head(args.repo, args.branch),
        "metric": args.metric,
        "identity": parse_identity(args.identity),
        "top": args.top,
        "start": args.start,
        "end": args.end,
        "frames": frames,
    }
    cache_path = Path(args.cache)
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")


def render_video(frames, args):
    W, H = args.width, args.height
    FPS = args.fps
    N_TOP = args.top
    output = str(Path(args.output).resolve())

    # Layout derived from the 1920x1080 reference design, scaled for other
    # resolutions. For 1920x1080: x0=600, x1=1760, chart_top=156, bottom=976.
    sx = W / 1920.0
    sy = H / 1080.0
    S = min(sx, sy)

    x0 = int(600 * sx)
    x1 = int(1760 * sx)
    chart_top = int(156 * sy)
    chart_bottom = int(976 * sy)
    row_h = min(67 * sy, (chart_bottom - chart_top) / max(1, N_TOP))
    row_area_bottom = chart_top + N_TOP * row_h
    bar_h = max(10.0, row_h * 0.634)
    rank_x = int(48 * sx)
    name_right = x0 - int(24 * sx)
    name_max_w = max(80.0, name_right - (rank_x + int(36 * sx)))

    if args.xmax is not None:
        xmax = float(args.xmax)
    elif args.metric in ("percent", "supercent"):
        xmax = 100.0
    else:
        data_max = max(
            (item["value"] for fr in frames for item in fr["top"]),
            default=1.0,
        )
        # Round up to a sensible nice number
        magnitude = 10 ** max(0, len(str(int(max(1, data_max)))) - 1)
        xmax = max(10.0, ((data_max * 1.08 + magnitude - 1) // magnitude) * magnitude)

    metric_is_percent = args.metric in ("percent", "supercent")
    metric_label = {
        "supercent": "Supercent",
        "percent": "Inclusion Rate",
        "count": "Deck Count",
    }[args.metric]
    identity = parse_identity(args.identity)
    identity_desc = identity_description(identity)

    if args.title:
        title = args.title
    else:
        title = f"Top {N_TOP} {identity_desc}Cards — cEDH {metric_label}"

    if args.subtitle is not None:
        subtitle = args.subtitle
    elif args.metric == "supercent":
        subtitle = (
            f"Share of eligible {identity_desc}cEDH decklists playing the card"
            " · repaired history from the cEDH decklist database"
        )
    elif args.metric == "percent":
        subtitle = (
            "Share of all tracked cEDH decklists playing the card"
            " · repaired history from the cEDH decklist database"
        )
    else:
        subtitle = (
            "Number of tracked cEDH decklists playing the card"
            " · repaired history from the cEDH decklist database"
        )

    all_names = sorted({item["name"] for fr in frames for item in fr["top"]})
    theme = getattr(args, "theme", "dark")
    if theme == "classic-blue":
        colors = {name: make_blue_color(i) for i, name in enumerate(all_names)}
        text_color = (0.97, 0.94, 0.83)
        dim_color = (0.79, 0.88, 0.90)
        grid_color = (0.48, 0.73, 0.82)
        grid_alpha = 0.38
        progress_color = (0.62, 0.91, 1.00)
        track_color = (0.01, 0.07, 0.12, 0.42)
        bg_surface = make_classic_blue_background(W, H)
    else:
        colors = {name: make_color(i) for i, name in enumerate(all_names)}
        text_color = TEXT
        dim_color = DIM
        grid_color = GRID
        grid_alpha = 0.9
        progress_color = PROGRESS
        track_color = (1.0, 1.0, 1.0, 0.035)
        bg_surface = None

    # State for smooth vertical transitions
    positions = {}
    last_values = {}
    last_counts = {}
    removed = set()

    def step_positions(rank_of):
        for name in list(positions):
            if name in rank_of:
                target_y = chart_top + rank_of[name] * row_h
                positions[name] += (target_y - positions[name]) * 0.32
            else:
                target_y = chart_top + (N_TOP + 0.2) * row_h
                positions[name] += (target_y - positions[name]) * 0.24
                if positions[name] > chart_top + (N_TOP + 1.3) * row_h:
                    del positions[name]
        for name, rank in rank_of.items():
            if name not in positions:
                positions[name] = chart_top + rank * row_h + row_h * 1.6

    def draw_frame(frame, rank_of, progress):
        if bg_surface is not None:
            ctx.set_source_surface(bg_surface, 0, 0)
            ctx.paint()
        else:
            ctx.set_source_rgb(*BG)
            ctx.paint()

        # Header
        fitted_text(ctx, title, int(70 * sx), int(72 * sy), 42 * S, W - int(140 * sx), color=text_color, bold=True)
        fitted_text(
            ctx,
            subtitle,
            int(70 * sx),
            int(108 * sy),
            20 * S,
            W - int(140 * sx),
            color=dim_color,
        )
        date_obj = datetime.strptime(frame["date"], "%Y-%m-%d")
        text(
            ctx,
            date_obj.strftime(args.date_format),
            W - int(70 * sx),
            int(76 * sy),
            46 * S,
            color=text_color,
            bold=True,
            align="right",
        )
        text(
            ctx,
            f"{frame['decks']} decks",
            W - int(70 * sx),
            int(114 * sy),
            21 * S,
            color=dim_color,
            align="right",
        )

        # Grid and x-axis labels
        for tick in range(11):
            frac = tick / 10.0
            tick_value = xmax * frac
            gx = x0 + (x1 - x0) * frac
            rgb(ctx, grid_color, grid_alpha)
            ctx.set_line_width(1.5 * S)
            ctx.move_to(gx, chart_top - int(24 * sy))
            ctx.line_to(gx, row_area_bottom + int(8 * sy))
            ctx.stroke()
            label = f"{tick_value:.0f}%" if metric_is_percent else f"{tick_value:.0f}"
            text(
                ctx,
                label,
                gx,
                row_area_bottom + int(28 * sy),
                18 * S,
                color=dim_color,
                align="center",
            )

        # Clip visible rows
        ctx.save()
        ctx.rectangle(0, chart_top - int(30 * sy), W, N_TOP * row_h + int(30 * sy))
        ctx.clip()

        visible = []
        for name, y in positions.items():
            if y < chart_top - row_h * 1.2:
                continue
            if y > chart_top + (N_TOP + 0.7) * row_h:
                continue
            visible.append((y, name))
        visible.sort()

        for y, name in visible:
            in_top = name in rank_of
            value = last_values.get(name, 0.0)
            count = last_counts.get(name, 0)
            if in_top:
                alpha = 1.0
                rank = rank_of[name] + 1
            else:
                alpha = (chart_top + (N_TOP + 0.3) * row_h - y) / (1.2 * row_h)
                alpha = max(0.0, min(1.0, alpha))
                rank = None
            if alpha <= 0.02:
                continue

            color = colors.get(name, (0.6, 0.65, 0.75))
            bar_y = y + (row_h - bar_h) / 2.0
            frac = max(0.0, min(1.0, value / xmax)) if xmax > 0 else 0.0
            bw = (x1 - x0) * frac

            # track
            track_r, track_g, track_b, track_a = track_color
            ctx.set_source_rgba(track_r, track_g, track_b, track_a * alpha)
            ctx.rectangle(x0, bar_y, x1 - x0, bar_h)
            ctx.fill()

            # bar
            rgb(ctx, color, alpha)
            ctx.rectangle(x0, bar_y, max(0.0, bw), bar_h)
            ctx.fill()

            # rank number
            if rank is not None:
                text(
                    ctx,
                    str(rank),
                    rank_x,
                    y + row_h / 2 + 7 * S,
                    19 * S,
                    color=dim_color,
                    bold=True,
                    alpha=alpha,
                )

            # card name (shrunk/ellipsized if needed so it never reaches rank)
            fitted_text(
                ctx,
                name,
                name_right,
                y + row_h / 2 + 8 * S,
                22 * S,
                name_max_w,
                color=text_color,
                bold=True,
                align="right",
                alpha=alpha,
            )

            # value
            value_label = f"{value:.0f}%" if metric_is_percent else f"{value:.0f}"
            text(
                ctx,
                value_label,
                x0 + bw + 12 * S,
                y + row_h / 2 + 8 * S,
                22 * S,
                color=text_color,
                bold=True,
                alpha=alpha,
            )
        ctx.restore()

        # Timeline
        ty = int(1034 * sy)
        rgb(ctx, grid_color, 0.8)
        ctx.set_line_width(3 * S)
        ctx.move_to(x0, ty)
        ctx.line_to(x1, ty)
        ctx.stroke()
        px = x0 + (x1 - x0) * max(0.0, min(1.0, progress))
        rgb(ctx, progress_color, 1.0)
        ctx.set_line_width(4 * S)
        ctx.move_to(x0, ty)
        ctx.line_to(px, ty)
        ctx.stroke()
        ctx.arc(px, ty, 8 * S, 0, 2 * 3.141592653589793)
        ctx.fill()
        start_text = datetime.strptime(frames[0]["date"], "%Y-%m-%d").strftime("%d %b %Y")
        end_text = datetime.strptime(frames[-1]["date"], "%Y-%m-%d").strftime("%d %b %Y")
        text(ctx, start_text, x0, ty + 28 * sy, 18 * S, color=dim_color)
        text(ctx, end_text, x1, ty + 28 * sy, 18 * S, color=dim_color, align="right")

    Path(output).parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg",
        "-y",
        "-f",
        "rawvideo",
        "-vcodec",
        "rawvideo",
        "-pix_fmt",
        "bgra",
        "-s",
        f"{W}x{H}",
        "-r",
        str(FPS),
        "-i",
        "-",
        "-an",
        "-c:v",
        "libx264",
        "-preset",
        args.preset,
        "-crf",
        str(args.crf),
        "-pix_fmt",
        "yuv420p",
        "-movflags",
        "+faststart",
        output,
    ]
    ffmpeg = subprocess.Popen(cmd, stdin=subprocess.PIPE)
    surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, W, H)
    ctx = cairo.Context(surface)
    frame_no = 0
    try:
        for fi, frame in enumerate(frames):
            rank_of = {item["name"]: rank for rank, item in enumerate(frame["top"])}
            for item in frame["top"]:
                last_values[item["name"]] = item["value"]
                last_counts[item["name"]] = item["count"]
            step_positions(rank_of)
            progress = fi / max(1, len(frames) - 1)
            draw_frame(frame, rank_of, progress)
            ffmpeg.stdin.write(surface.get_data())
            frame_no += 1
            if frame_no % 100 == 0:
                print(f"rendered {frame_no}/{len(frames)} frames", file=sys.stderr)

        # Settle final positions before holding, so crossing cards do not
        # overlap in the last frame of the video.
        final_frame = frames[-1]
        final_rank_of = {item["name"]: rank for rank, item in enumerate(final_frame["top"])}
        for name, rank in final_rank_of.items():
            positions[name] = chart_top + rank * row_h
        for name in list(positions):
            if name not in final_rank_of:
                del positions[name]
        for item in final_frame["top"]:
            last_values[item["name"]] = item["value"]
            last_counts[item["name"]] = item["count"]
        # Refresh the surface with the clean final state, then repeat it.
        draw_frame(final_frame, final_rank_of, 1.0)
        hold_frames = max(0, int(round(args.hold_seconds * FPS)))
        final_bytes = bytes(surface.get_data())
        for _ in range(hold_frames):
            ffmpeg.stdin.write(final_bytes)
            frame_no += 1
    finally:
        ffmpeg.stdin.close()
        rc = ffmpeg.wait()
        if rc != 0:
            raise SystemExit(f"ffmpeg exited with status {rc}")

    frames_rendered = frame_no
    print(f"wrote {output} ({frames_rendered} frames, {frames_rendered / FPS:.1f}s)")
    print(
        f"snapshots={len(frames)} decks_latest={frames[-1]['decks']} "
        f"range={frames[0]['date']}..{frames[-1]['date']}"
    )
    for item in frames[-1]["top"][:5]:
        value_label = (
            f"{item['value']:.0f}%"
            if metric_is_percent
            else f"{item['value']:.0f}"
        )
        print(f"  latest #{frames[-1]['top'].index(item) + 1}: {item['name']} ({value_label})")


def build_parser():
    default_repo = str(Path(__file__).resolve().parent.parent)
    p = argparse.ArgumentParser(
        description="Render a cEDH bar-chart-race presentation video from git history.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--repo", default=default_repo, help="Path to the cEDH git repository")
    p.add_argument("--branch", default="backfill-history", help="Git branch with data/cards.json history")
    p.add_argument(
        "--metric",
        choices=("supercent", "percent", "count"),
        default="supercent",
        help="Metric used to rank cards per snapshot",
    )
    p.add_argument(
        "--identity",
        default="U",
        help="Exact card color identity filter: e.g. U, UB, WUBRG, any, or none/colorless",
    )
    p.add_argument("--top", type=int, default=20, help="Number of bars to show")
    p.add_argument("--start", help="First snapshot date (YYYY-MM-DD)")
    p.add_argument("--end", help="Last snapshot date (YYYY-MM-DD)")
    p.add_argument("--title", help="Video title (default derived from metric/identity/top)")
    p.add_argument("--subtitle", help="Video subtitle (default derived from metric/identity)")
    p.add_argument("--date-format", default="%d %b %Y", help="strftime format for the big date in the header")
    p.add_argument("--output", default="dist/bar-race.mp4", help="Output MP4 path")
    p.add_argument("--width", type=int, default=1920, help="Output width in pixels")
    p.add_argument("--height", type=int, default=1080, help="Output height in pixels")
    p.add_argument("--fps", type=int, default=30, help="Frames per second")
    p.add_argument("--hold-seconds", type=float, default=2.5, help="Seconds to hold the final frame")
    p.add_argument("--crf", type=int, default=18, help="libx264 quality (lower is better)")
    p.add_argument("--preset", default="medium", help="libx264 preset")
    p.add_argument("--xmax", type=float, help="Fixed x-axis max (default 100 for percent/supercent)")
    p.add_argument("--cache", help="Optional JSON frame cache path")
    p.add_argument(
        "--theme",
        choices=("dark", "classic-blue"),
        default="dark",
        help="Visual theme for the video",
    )
    return p


def main():
    args = build_parser().parse_args()
    if args.top < 1:
        raise SystemExit("--top must be >= 1")
    frames = maybe_load_cache(args)
    if frames is None:
        frames = load_frames(args)
        maybe_save_cache(args, frames)
    render_video(frames, args)


if __name__ == "__main__":
    main()
