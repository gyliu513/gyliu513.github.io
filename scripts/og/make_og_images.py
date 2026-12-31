#!/usr/bin/env python3
"""Generate 1200x630 Open Graph / Twitter share cards for every post.

GitHub Pages builds this site in classic mode (no custom plugins), so the
cards are rendered here, committed under images/og/, and picked up at build
time by _includes/og-image.html.

Only files in _posts/ are read. One PNG per post is written to
images/og/<key>.png, where <key> is the post URL path with the ".html"
suffix dropped, slashes turned into "-" and leading/trailing "-" trimmed:

  /llm-d-series/m07-predicted-latency-routing/
      -> llm-d-series-m07-predicted-latency-routing.png
  /jekyll/update/2019/05/16/three-factors-for-successful-open-source-contributions.html
      -> jekyll-update-2019-05-16-three-factors-for-successful-open-source-contributions.png

images/og/default.png is written too, for pages without a card.

The URL is computed the way Jekyll does for this site: an explicit
`permalink:` wins; otherwise the default "date" style
/:categories/:year/:month/:day/:title.html, with categories downcased and
the date converted to the build time zone. GitHub Pages builds in UTC, so
UTC is the default (--tz). A local `jekyll build` uses the machine's time
zone unless _config.yml sets `timezone:`, so a post dated late in the
evening may get a different day locally than in production.

Usage:
  python3 scripts/og/make_og_images.py                 # (re)write all cards
  python3 scripts/og/make_og_images.py --only-missing  # only new posts
  python3 scripts/og/make_og_images.py --list          # print url -> key

Requires Pillow and PyYAML. Fonts: Inter (Bold, Medium) from the official
release, looked up in --font-dir / $OG_FONT_DIR, else downloaded once into
~/.cache/og-fonts (never into the repo).
"""

from __future__ import annotations

import argparse
import datetime as dt
import io
import os
import re
import sys
import urllib.request
import zipfile
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml
from PIL import Image, ImageDraw, ImageFont

REPO = Path(__file__).resolve().parents[2]
POSTS_DIR = REPO / "_posts"
OUT_DIR = REPO / "images" / "og"

W, H = 1200, 630
MARGIN_X = 88
TITLE_MAX_W = W - 2 * MARGIN_X

BG_POST = (17, 20, 24)        # #111418 near-black
BG_SERIES = (13, 118, 128)    # #0d7680 deep teal
ACCENT = (13, 118, 128)       # teal bar on the near-black cards
LABEL_ON_DARK = (110, 196, 204)
LABEL_ON_TEAL = (196, 236, 239)
TITLE = (255, 255, 255)
FOOTER_ON_DARK = (160, 168, 176)
FOOTER_ON_TEAL = (214, 238, 240)
RULE_ON_DARK = (44, 50, 58)
RULE_ON_TEAL = (52, 142, 151)

AUTHOR = "Guangya Liu"
SITE = "gyliu513.github.io"
FOOTER = f"{AUTHOR}  \u00b7  {SITE}"
TAGLINE = "LLM inference \u00b7 AI infrastructure \u00b7 Observability"
SERIES_PREFIX = "/llm-d-series/"
SERIES_NAME = "llm-d Deep Dive"

INTER_ZIP = "https://github.com/rsms/inter/releases/download/v4.1/Inter-4.1.zip"
FONT_FILES = {"bold": "Inter-Bold.ttf", "medium": "Inter-Medium.ttf"}

FILENAME_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})-(.+)\.(md|markdown|html)$")


# --------------------------------------------------------------------------
# Fonts
# --------------------------------------------------------------------------

def find_fonts(font_dir: str | None) -> dict[str, Path]:
    candidates = []
    if font_dir:
        candidates.append(Path(font_dir))
    if os.environ.get("OG_FONT_DIR"):
        candidates.append(Path(os.environ["OG_FONT_DIR"]))
    cache = Path.home() / ".cache" / "og-fonts"
    candidates.append(cache)
    for d in candidates:
        paths = {k: d / v for k, v in FONT_FILES.items()}
        if all(p.is_file() for p in paths.values()):
            return paths
    # Download the official Inter release once into the cache dir.
    print(f"Inter not found; downloading {INTER_ZIP} into {cache}", file=sys.stderr)
    cache.mkdir(parents=True, exist_ok=True)
    with urllib.request.urlopen(INTER_ZIP) as r:
        data = r.read()
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        for name in FONT_FILES.values():
            (cache / name).write_bytes(z.read(f"extras/ttf/{name}"))
    return {k: cache / v for k, v in FONT_FILES.items()}


# --------------------------------------------------------------------------
# Posts and URLs
# --------------------------------------------------------------------------

def read_front_matter(path: Path) -> dict | None:
    text = path.read_text(encoding="utf-8")
    if not text.startswith("---"):
        return None
    end = text.find("\n---", 3)
    if end < 0:
        return None
    # Keep dates as strings so the offset is handled explicitly below.
    data = yaml.load(text[3:end], Loader=_StrDateLoader) or {}
    return data if isinstance(data, dict) else None


class _StrDateLoader(yaml.SafeLoader):
    pass


_StrDateLoader.add_constructor(
    "tag:yaml.org,2002:timestamp",
    lambda loader, node: loader.construct_scalar(node),
)


def parse_date(raw, fallback: dt.date, tz: dt.tzinfo) -> dt.datetime:
    """Jekyll semantics: a time without offset is site-local; convert to tz."""
    if raw is None or raw == "":
        return dt.datetime(fallback.year, fallback.month, fallback.day, tzinfo=tz)
    s = str(raw).strip()
    m = re.match(
        r"^(\d{4})-(\d{1,2})-(\d{1,2})"
        r"(?:[ T](\d{1,2}):(\d{2})(?::(\d{2})(?:\.\d+)?)?)?"
        r"\s*(Z|[+-]\d{2}:?\d{2})?$",
        s,
    )
    if not m:
        raise ValueError(f"unparsable date {s!r}")
    y, mo, d, hh, mi, ss, off = m.groups()
    naive = dt.datetime(int(y), int(mo), int(d), int(hh or 0), int(mi or 0), int(ss or 0))
    if off is None:
        return naive.replace(tzinfo=tz)
    if off == "Z":
        offset = dt.timezone.utc
    else:
        sign = 1 if off[0] == "+" else -1
        digits = off[1:].replace(":", "")
        offset = dt.timezone(sign * dt.timedelta(hours=int(digits[:2]), minutes=int(digits[2:])))
    return naive.replace(tzinfo=offset).astimezone(tz)


def categories_of(fm: dict) -> list[str]:
    cats: list[str] = []
    for key in ("category", "categories"):
        v = fm.get(key)
        if v is None:
            continue
        if isinstance(v, str):
            cats.extend(v.split())
        elif isinstance(v, (list, tuple)):
            cats.extend(str(x) for x in v)
        else:
            cats.append(str(v))
    seen, out = set(), []
    for c in cats:
        c = c.lower()
        if c and c not in seen:
            seen.add(c)
            out.append(c)
    return out


def post_url(fm: dict, slug: str, date: dt.datetime) -> str:
    permalink = fm.get("permalink")
    if permalink:
        url = str(permalink)
        return url if url.startswith("/") else "/" + url
    parts = categories_of(fm) + [f"{date:%Y}", f"{date:%m}", f"{date:%d}", f"{slug}.html"]
    return "/" + "/".join(parts)


def url_key(url: str) -> str:
    # Mirrors _includes/og-image.html.
    return url.replace(".html", "").replace("/", " ").strip().replace(" ", "-")


def load_posts(tz: dt.tzinfo) -> list[dict]:
    posts = []
    for path in sorted(POSTS_DIR.iterdir()):
        m = FILENAME_RE.match(path.name)
        if not m:
            continue
        fm = read_front_matter(path)
        if fm is None or fm.get("published") is False:
            continue
        y, mo, d, slug = m.group(1), m.group(2), m.group(3), m.group(4)
        date = parse_date(fm.get("date"), dt.date(int(y), int(mo), int(d)), tz)
        slug = str(fm.get("slug") or slug)
        url = post_url(fm, slug, date)
        posts.append({
            "file": path.name,
            "title": str(fm.get("title") or slug.replace("-", " ")),
            "date": date,
            "url": url,
            "key": url_key(url),
        })
    return posts


# --------------------------------------------------------------------------
# Card text
# --------------------------------------------------------------------------

SERIES_TITLE_RE = re.compile(
    r"^\s*llm-d Deep Dive(?:\s+([A-Z]\d{2}))?\s*:\s*(.+)$", re.IGNORECASE
)


def card_text(post: dict) -> tuple[str, str, bool]:
    """Return (label, title, is_series)."""
    title = post["title"].strip()
    if post["url"].startswith(SERIES_PREFIX):
        m = SERIES_TITLE_RE.match(title)
        slug = post["url"][len(SERIES_PREFIX):].strip("/")
        sid = None
        if m:
            sid, title = m.group(1), m.group(2).strip()
        if not sid:
            m2 = re.match(r"^([a-z]\d{2})-", slug)
            sid = m2.group(1).upper() if m2 else None
        if not sid:
            sid = slug.replace("-", " ").title() or None
        label = f"{SERIES_NAME}  \u00b7  {sid}" if sid else SERIES_NAME
        title = title[:1].upper() + title[1:]
        return label, title, True
    return f"{post['date']:%Y}", title, False


# --------------------------------------------------------------------------
# Rendering
# --------------------------------------------------------------------------

def text_w(font: ImageFont.FreeTypeFont, s: str) -> float:
    return font.getlength(s)


def wrap(text: str, font: ImageFont.FreeTypeFont, max_w: int) -> list[str] | None:
    words = text.split()
    lines: list[str] = []
    cur = ""
    for w in words:
        trial = f"{cur} {w}".strip()
        if text_w(font, trial) <= max_w:
            cur = trial
            continue
        if not cur:  # single word wider than the line
            return None
        lines.append(cur)
        cur = w
        if text_w(font, cur) > max_w:
            return None
    if cur:
        lines.append(cur)
    return lines


def fit_title(text: str, font_path: Path) -> tuple[ImageFont.FreeTypeFont, list[str]]:
    # Prefer large type in <=3 lines; allow a 4th line only at smaller sizes.
    for max_lines, sizes in ((3, range(76, 47, -2)), (4, range(54, 39, -2))):
        for size in sizes:
            font = ImageFont.truetype(str(font_path), size)
            lines = wrap(text, font, TITLE_MAX_W)
            if lines is not None and len(lines) <= max_lines:
                return font, lines
    font = ImageFont.truetype(str(font_path), 40)
    lines = wrap(text, font, TITLE_MAX_W) or [text]
    if len(lines) > 4:
        lines = lines[:4]
        while lines[3] and text_w(font, lines[3] + "\u2026") > TITLE_MAX_W:
            lines[3] = lines[3].rsplit(" ", 1)[0] if " " in lines[3] else lines[3][:-1]
        lines[3] += "\u2026"
    return font, lines


def draw_spaced(draw, xy, text, font, fill, tracking=0.0):
    x, y = xy
    for ch in text:
        draw.text((x, y), ch, font=font, fill=fill)
        x += font.getlength(ch) + tracking


def render(label: str, title: str, series: bool, fonts: dict[str, Path],
           subtitle: str | None = None, footer: str = FOOTER) -> bytes:
    bg = BG_SERIES if series else BG_POST
    img = Image.new("RGB", (W, H), bg)
    draw = ImageDraw.Draw(img)

    label_c = LABEL_ON_TEAL if series else LABEL_ON_DARK
    footer_c = FOOTER_ON_TEAL if series else FOOTER_ON_DARK
    rule_c = RULE_ON_TEAL if series else RULE_ON_DARK

    # Accent bar on the left edge (lighter tint on teal cards).
    draw.rectangle([0, 0, 12, H], fill=(LABEL_ON_TEAL if series else ACCENT))

    # Label line.
    label_font = ImageFont.truetype(str(fonts["medium"]), 28)
    label_y = 84
    if label:
        draw_spaced(draw, (MARGIN_X, label_y), label, label_font, label_c, tracking=0.6)

    # Footer.
    footer_font = ImageFont.truetype(str(fonts["medium"]), 26)
    footer_y = H - 84 - 26
    rule_y = footer_y - 30
    draw.line([(MARGIN_X, rule_y), (W - MARGIN_X, rule_y)], fill=rule_c, width=2)
    draw.text((MARGIN_X, footer_y), footer, font=footer_font, fill=footer_c)

    # Title block, vertically centred between label and footer rule.
    font, lines = fit_title(title, fonts["bold"])
    size = font.size
    line_h = round(size * 1.18)
    block_h = line_h * (len(lines) - 1) + size
    sub_font = None
    if subtitle:
        sub_font = ImageFont.truetype(str(fonts["medium"]), 34)
        block_h += 28 + 34
    top = label_y + 28 + 40
    bottom = rule_y - 40
    y = top + max(0, (bottom - top - block_h) // 2)
    # Pillow draws text from the ascender line; nudge so caps sit on y.
    asc_off = font.getbbox("H")[1]
    for line in lines:
        draw.text((MARGIN_X - 2, y - asc_off), line, font=font, fill=TITLE)
        y += line_h
    if subtitle and sub_font:
        y = y - line_h + size + 28
        draw.text((MARGIN_X, y - sub_font.getbbox("H")[1]), subtitle, font=sub_font, fill=label_c)

    q = img.quantize(colors=48, method=Image.Quantize.MEDIANCUT, dither=Image.Dither.NONE)
    buf = io.BytesIO()
    q.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def write_if_changed(path: Path, data: bytes) -> str:
    if path.exists() and path.read_bytes() == data:
        return "unchanged"
    path.write_bytes(data)
    return "written"


# --------------------------------------------------------------------------

def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--only-missing", action="store_true",
                    help="skip posts whose card already exists")
    ap.add_argument("--tz", default="UTC",
                    help="build time zone used for date URLs (GitHub Pages: UTC)")
    ap.add_argument("--font-dir", help="directory holding Inter-Bold.ttf and Inter-Medium.ttf")
    ap.add_argument("--list", action="store_true", help="print url -> key and exit")
    args = ap.parse_args()

    tz = ZoneInfo(args.tz)
    posts = load_posts(tz)
    if args.list:
        for p in posts:
            print(f"{p['url']}\t{p['key']}.png")
        return 0

    fonts = find_fonts(args.font_dir)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    counts = {"written": 0, "unchanged": 0, "skipped": 0}

    keys = set()
    for p in posts:
        if p["key"] in keys:
            print(f"warning: duplicate key {p['key']} ({p['file']})", file=sys.stderr)
        keys.add(p["key"])
        out = OUT_DIR / f"{p['key']}.png"
        if args.only_missing and out.exists():
            counts["skipped"] += 1
            continue
        label, title, series = card_text(p)
        counts[write_if_changed(out, render(label, title, series, fonts))] += 1

    default = OUT_DIR / "default.png"
    if not (args.only_missing and default.exists()):
        counts[write_if_changed(default, render("", AUTHOR, False, fonts,
                                                    subtitle=TAGLINE, footer=SITE))] += 1

    orphans = sorted(f.name for f in OUT_DIR.glob("*.png")
                     if f.stem != "default" and f.stem not in keys)
    for o in orphans:
        print(f"note: {o} matches no post (renamed or removed?)", file=sys.stderr)

    print(f"{len(posts)} posts; written {counts['written']}, unchanged {counts['unchanged']}, "
          f"skipped {counts['skipped']}; output {OUT_DIR.relative_to(REPO)}/")
    return 0


if __name__ == "__main__":
    sys.exit(main())
