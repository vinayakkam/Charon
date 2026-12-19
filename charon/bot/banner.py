"""Repo banner image for /ask overviews: name, language bar, activity, stats.

Drawn with Pillow at 2x and scaled down, so edges stay crisp in Discord. Colours
follow GitHub's own language palette and Discord's dark theme, so the image sits
naturally inside an embed. Rendering is CPU work: call it via `asyncio.to_thread`.
"""

from __future__ import annotations

import io
from functools import lru_cache

from PIL import Image, ImageDraw, ImageFont

from charon.services.digest import DigestReport
from charon.services.overview import RepoOverview

# GitHub linguist colours for the languages DevNation repos actually use.
LANGUAGE_COLORS = {
    "TypeScript": "#3178c6", "JavaScript": "#f1e05a", "Python": "#3572A5", "Rust": "#dea584",
    "Go": "#00ADD8", "Java": "#b07219", "Kotlin": "#A97BFF", "C++": "#f34b7d", "C": "#555555",
    "C#": "#178600", "HTML": "#e34c26", "CSS": "#663399", "SCSS": "#c6538c", "Shell": "#89e051",
    "PowerShell": "#012456", "Batchfile": "#C1F12E", "Swift": "#F05138", "Dart": "#00B4AB",
    "Vue": "#41b883", "Svelte": "#ff3e00", "Astro": "#ff5a03", "PHP": "#4F5D95",
    "Ruby": "#701516", "Jupyter Notebook": "#DA5B0B", "Lua": "#000080", "Dockerfile": "#384d54",
    "Makefile": "#427819", "MDX": "#fcb32c", "Solidity": "#AA6746", "GDScript": "#355570",
}  # fmt: skip
OTHER_COLOR = "#8b949e"

SCALE = 2
WIDTH, HEIGHT = 1000, 350
BG = "#1e1f24"
PANEL = "#2b2d34"
TEXT = "#f2f3f5"
MUTED = "#a3a6ad"
FAINT = "#6d7079"


def language_color(language: str | None) -> str:
    return LANGUAGE_COLORS.get(language or "", OTHER_COLOR)


@lru_cache(maxsize=16)
def _font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    names = (
        ("segoeuib.ttf", "seguisb.ttf", "DejaVuSans-Bold.ttf", "arialbd.ttf")
        if bold
        else ("segoeui.ttf", "DejaVuSans.ttf", "arial.ttf")
    )
    for name in names:
        try:
            return ImageFont.truetype(name, size * SCALE)
        except OSError:
            continue
    return ImageFont.load_default(size=size * SCALE)  # bundled font: works on any server


def _s(value: float) -> int:
    return int(value * SCALE)


def _fit(draw: ImageDraw.ImageDraw, text: str, font: object, width: int) -> str:
    if draw.textlength(text, font=font) <= _s(width):  # type: ignore[arg-type]
        return text
    while text and draw.textlength(text + "…", font=font) > _s(width):  # type: ignore[arg-type]
        text = text[:-1]
    return text.rstrip() + "…"


def _wrap(draw: ImageDraw.ImageDraw, text: str, font: object, width: int, lines: int) -> list[str]:
    words, out, current = text.split(), [], ""
    for word in words:
        candidate = f"{current} {word}".strip()
        if draw.textlength(candidate, font=font) <= _s(width):  # type: ignore[arg-type]
            current = candidate
            continue
        out.append(current)
        current = word
        if len(out) == lines:
            break
    if len(out) < lines and current:
        out.append(current)
    if len(out) == lines and " ".join(out) != text:
        out[-1] = _fit(draw, out[-1] + " …", font, width)
    return [line for line in out if line]


def _hex_to_rgba(color: str, alpha: int) -> tuple[int, int, int, int]:
    color = color.lstrip("#")
    r, g, b = (int(color[i : i + 2], 16) for i in (0, 2, 4))
    return r, g, b, alpha


def render_repo_banner(overview: RepoOverview) -> bytes:
    image = Image.new("RGBA", (_s(WIDTH), _s(HEIGHT)), BG)
    draw = ImageDraw.Draw(image)
    accent = language_color(overview.languages[0][0] if overview.languages else None)
    left, right = 48, WIDTH - 48

    # Accent stripe in the main language's colour.
    draw.rectangle((0, 0, _s(WIDTH), _s(6)), fill=accent)

    weeks = overview.weekly_commits
    has_spark = bool(weeks) and any(weeks)
    name_width = (right - left) - (260 if has_spark else 0)

    owner, _, name = overview.full_name.partition("/")
    owner_font, name_font = _font(22), _font(46, bold=True)
    draw.text((_s(left), _s(34)), f"{owner} /", font=owner_font, fill=MUTED)
    draw.text((_s(left), _s(60)), _fit(draw, name, name_font, name_width), font=name_font,
              fill=TEXT)  # fmt: skip

    body_font = _font(20)
    y = 134
    for line in _wrap(draw, overview.what or "No description yet.", body_font, right - left, 2):
        draw.text((_s(left), _s(y)), line, font=body_font, fill=MUTED)
        y += 28

    # Language bar with a legend underneath.
    bar_top, bar_height = 204, 12
    draw.rounded_rectangle((_s(left), _s(bar_top), _s(right), _s(bar_top + bar_height)),
                           radius=_s(6), fill=PANEL)  # fmt: skip
    languages = overview.languages or []
    total = sum(pct for _, pct in languages) or 1
    x = float(left)
    segments = []
    for language, pct in languages:
        width = (right - left) * pct / total
        segments.append((x, x + width, language_color(language)))
        x += width
    if segments:
        mask = Image.new("L", image.size, 0)
        ImageDraw.Draw(mask).rounded_rectangle(
            (_s(left), _s(bar_top), _s(right), _s(bar_top + bar_height)), radius=_s(6), fill=255
        )
        bars = Image.new("RGBA", image.size, (0, 0, 0, 0))
        bar_draw = ImageDraw.Draw(bars)
        for start, end, color in segments:
            bar_draw.rectangle((_s(start), _s(bar_top), _s(end) + 1, _s(bar_top + bar_height)),
                               fill=color)  # fmt: skip
        image.paste(bars, (0, 0), Image.composite(bars, Image.new("RGBA", image.size), mask))

    legend_font = _font(17)
    x, legend_y = float(left), bar_top + 26
    for language, pct in languages[:5]:
        label = f"{language} {pct}%"
        draw.ellipse((_s(x), _s(legend_y + 5), _s(x + 11), _s(legend_y + 16)),
                     fill=language_color(language))  # fmt: skip
        draw.text((_s(x + 17), _s(legend_y)), label, font=legend_font, fill=MUTED)
        x += 17 + draw.textlength(label, font=legend_font) / SCALE + 22
        if x > right - 120:
            break

    # Stats strip, under a faint divider.
    draw.line((_s(left), _s(266), _s(right), _s(266)), fill="#34363d", width=_s(1))
    stats = overview.stats
    items = [
        (f"{overview.stars:,}", "stars"),
        (f"{overview.forks:,}", "forks"),
        (f"{stats.contributor_total:,}", "contributors"),
        (f"{stats.commits:,}", "commits"),
        (f"{stats.merged_prs:,}", "merged PRs"),
    ]
    number_font, label_font = _font(24, bold=True), _font(17)
    x, stats_y = float(left), 284
    for number, label in items:
        draw.text((_s(x), _s(stats_y)), number, font=number_font, fill=TEXT)
        number_width = draw.textlength(number, font=number_font) / SCALE
        draw.text((_s(x + number_width + 7), _s(stats_y + 6)), label, font=label_font, fill=FAINT)
        x += number_width + 7 + draw.textlength(label, font=label_font) / SCALE + 30

    # Commit activity sparkline, top right, beside the name.
    if has_spark:
        spark_left, spark_right, spark_top, spark_bottom = right - 230, right, 42, 96
        peak = max(weeks) or 1
        step = (spark_right - spark_left) / max(1, len(weeks) - 1)
        points = [
            (_s(spark_left + i * step), _s(spark_bottom - (spark_bottom - spark_top) * w / peak))
            for i, w in enumerate(weeks)
        ]
        overlay = Image.new("RGBA", image.size, (0, 0, 0, 0))
        overlay_draw = ImageDraw.Draw(overlay)
        area = [(points[0][0], _s(spark_bottom)), *points, (points[-1][0], _s(spark_bottom))]
        overlay_draw.polygon(area, fill=_hex_to_rgba(accent, 56))
        overlay_draw.line(points, fill=_hex_to_rgba(accent, 255), width=_s(2.5), joint="curve")
        image = Image.alpha_composite(image, overlay)
        draw = ImageDraw.Draw(image)
        caption = f"{sum(weeks):,} commits in {len(weeks)} weeks"
        caption_font = _font(14)
        width = draw.textlength(caption, font=caption_font) / SCALE
        draw.text(
            (_s(spark_right - width), _s(spark_bottom + 6)), caption, font=caption_font, fill=FAINT
        )

    final = image.resize((WIDTH, HEIGHT), Image.Resampling.LANCZOS).convert("RGB")
    buffer = io.BytesIO()
    final.save(buffer, format="PNG", optimize=True)
    return buffer.getvalue()


# --- digest activity chart ----------------------------------------------------------

DIGEST_BLUE = "#1f6feb"


def render_digest_chart(report: DigestReport, *, title: str) -> bytes:
    """Commits per day as bars, with the window's headline numbers underneath."""
    image = Image.new("RGBA", (_s(WIDTH), _s(HEIGHT)), BG)
    draw = ImageDraw.Draw(image)
    left, right = 48, WIDTH - 48
    draw.rectangle((0, 0, _s(WIDTH), _s(6)), fill=DIGEST_BLUE)

    draw.text((_s(left), _s(30)), "DevNation activity", font=_font(20), fill=MUTED)
    draw.text(
        (_s(left), _s(56)),
        _fit(draw, title, _font(36, bold=True), right - left),
        font=_font(36, bold=True),
        fill=TEXT,
    )

    days = report.commits_by_day
    chart_top, chart_bottom = 118, 226
    peak = max((n for _, n in days), default=0)
    if days:
        slot = (right - left) / len(days)
        bar = min(46.0, slot * 0.62)
        label_font, value_font = _font(14), _font(14, bold=True)
        many = len(days) > 14  # long windows: label every few days so text doesn't collide
        for i, (day, count) in enumerate(days):
            centre = left + slot * i + slot / 2
            height = (chart_bottom - chart_top - 22) * (count / peak) if peak else 0
            top = chart_bottom - max(height, 3 if count else 2)
            draw.rounded_rectangle(
                (_s(centre - bar / 2), _s(top), _s(centre + bar / 2), _s(chart_bottom)),
                radius=_s(min(4, bar / 3)),
                fill=DIGEST_BLUE if count else PANEL,
            )
            if count and not many:
                text = str(count)
                width = draw.textlength(text, font=value_font) / SCALE
                draw.text((_s(centre - width / 2), _s(top - 19)), text, font=value_font, fill=TEXT)
            if not many or i % max(1, len(days) // 7) == 0:
                label = day.strftime("%a") if len(days) <= 7 else day.strftime("%d %b")
                width = draw.textlength(label, font=label_font) / SCALE
                draw.text(
                    (_s(centre - width / 2), _s(chart_bottom + 8)),
                    label,
                    font=label_font,
                    fill=FAINT,
                )
    if not peak:
        draw.text(
            (_s(left), _s(chart_top + 40)), "No commits in this window", font=_font(17), fill=FAINT
        )

    draw.line((_s(left), _s(266), _s(right), _s(266)), fill="#34363d", width=_s(1))

    def stat(count: int, one: str, many: str) -> tuple[str, str]:
        return f"{count:,}", one if count == 1 else many

    items = [
        stat(report.merged_total, "merged", "merged"),
        stat(report.in_review_total, "in review", "in review"),
        stat(report.issues_total, "issue", "issues"),
        stat(report.commits_total, "commit", "commits"),
        stat(len(report.decisions), "decision", "decisions"),
        stat(report.messages_total, "message", "messages"),
    ]
    number_font, word_font = _font(24, bold=True), _font(17)
    x = float(left)
    for number, label in items:
        draw.text((_s(x), _s(284)), number, font=number_font, fill=TEXT)
        number_width = draw.textlength(number, font=number_font) / SCALE
        draw.text((_s(x + number_width + 7), _s(290)), label, font=word_font, fill=FAINT)
        x += number_width + 7 + draw.textlength(label, font=word_font) / SCALE + 26

    final = image.resize((WIDTH, HEIGHT), Image.Resampling.LANCZOS).convert("RGB")
    buffer = io.BytesIO()
    final.save(buffer, format="PNG", optimize=True)
    return buffer.getvalue()
