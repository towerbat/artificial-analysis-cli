#!/usr/bin/env python3
# /// script
# requires-python = ">=3.8"
# dependencies = ["rich>=13"]
# ///
"""artificial-analysis-cli - the Artificial Analysis Intelligence Index in your terminal (truecolor TUI).

Unofficial: not affiliated with or endorsed by Artificial Analysis.

Data comes from the Next.js flight payload embedded in https://artificialanalysis.ai/
(no API key needed). Data credit: Artificial Analysis (artificialanalysis.ai).
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import select
import shutil
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from rich.cells import cell_len
from rich.color import Color
from rich.console import Console, Group
from rich.live import Live
from rich.style import Style
from rich.text import Text

try:  # POSIX raw keyboard input
    import termios
    import tty
except ImportError:  # Windows
    termios = tty = None
try:  # Windows keyboard input
    import msvcrt
except ImportError:  # POSIX
    msvcrt = None
HAVE_KEYS = termios is not None or msvcrt is not None

URL = "https://artificialanalysis.ai/"
APP = "artificial-analysis-cli"


def cache_dir() -> Path:
    """Per-user cache folder: $XDG_CACHE_HOME if set, else the platform default."""
    xdg = os.environ.get("XDG_CACHE_HOME")
    if xdg:
        return Path(xdg) / APP
    try:
        home = Path.home()
    except (RuntimeError, KeyError):  # no resolvable home directory
        return Path(tempfile.gettempdir()) / APP
    if os.name == "nt":
        return Path(os.environ.get("LOCALAPPDATA") or home / "AppData" / "Local") / APP
    if sys.platform == "darwin":
        return home / "Library" / "Caches" / APP
    return home / ".cache" / APP


CACHE_FILE = cache_dir() / "models.json"
CACHE_TTL = 600
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/130.0 Safari/537.36")

# --------------------------------------------------------------------------- data

def http_get(url: str, timeout: int = 40) -> str:
    errors = []
    try:
        from curl_cffi import requests as cr
        r = cr.get(url, impersonate="chrome", timeout=timeout)
        if r.status_code == 200 and r.text:
            return r.text
        errors.append(f"curl_cffi http {r.status_code}")
    except Exception as e:  # noqa: BLE001
        errors.append(f"curl_cffi: {e}")
    try:
        import requests
        r = requests.get(url, headers={"User-Agent": UA}, timeout=timeout)
        if r.status_code == 200 and r.text:
            return r.text
        errors.append(f"requests http {r.status_code}")
    except Exception as e:  # noqa: BLE001
        errors.append(f"requests: {e}")
    try:
        import urllib.request
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read().decode("utf-8", "replace")
    except Exception as e:  # noqa: BLE001
        errors.append(f"urllib: {e}")
    msg = "; ".join(errors)
    if "CERTIFICATE_VERIFY_FAILED" in msg:  # python.org builds for macOS ship without root certificates
        msg += " (fix: pip install requests, or run 'Install Certificates.command' in your Python folder)"
    raise RuntimeError(msg)


def extract(html: str):
    """Pull the leaderboard array out of the Next.js RSC flight data."""
    chunks = re.findall(r"<script>self\.__next_f\.push\((\[.*?\])\)</script>", html, re.S)
    parts = []
    for c in chunks:
        try:
            arr = json.loads(c)
        except ValueError:
            continue
        if len(arr) > 1 and isinstance(arr[1], str):
            parts.append(arr[1])
    blob = "".join(parts)
    if not blob:
        raise RuntimeError("no Next.js flight payload found (site layout changed?)")
    dec = json.JSONDecoder()
    best = None
    for m in re.finditer(r'"initialData":', blob):
        try:
            obj, _ = dec.raw_decode(blob, m.end())
        except ValueError:
            continue
        if isinstance(obj, list) and obj and isinstance(obj[0], dict) and "intelligenceIndex" in obj[0]:
            score = (len(obj[0]), len(obj))
            if best is None or score > best[0]:
                best = (score, obj)
    if best is None:
        raise RuntimeError("leaderboard array not found in payload (site layout changed?)")
    v = re.search(r"Intelligence Index v(\d+(?:\.\d+){1,2})", html)
    return best[1], (v.group(1) if v else "")


def fetch_live():
    return extract(http_get(URL))


def read_cache():
    try:
        return json.loads(CACHE_FILE.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None


def write_cache(raws, version):
    try:
        CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        CACHE_FILE.write_text(json.dumps({"fetched_at": time.time(), "version": version, "models": raws}),
                              encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass


def load(args):
    if args.html:
        raws, ver = extract(Path(args.html).read_text(encoding="utf-8"))
        return raws, ver, time.time(), "file"
    cached = read_cache()
    if cached and not args.refresh and time.time() - cached.get("fetched_at", 0) < CACHE_TTL:
        return cached["models"], cached.get("version", ""), cached["fetched_at"], "cache"
    try:
        raws, ver = fetch_live()
    except Exception as e:  # noqa: BLE001
        if cached:
            return cached["models"], cached.get("version", ""), cached["fetched_at"], "stale cache"
        raise RuntimeError(f"fetch failed: {e}") from e
    write_cache(raws, ver)
    return raws, ver, time.time(), "live"


LB_URL = "https://artificialanalysis.ai/leaderboards/models"
ALL_CACHE_FILE = CACHE_FILE.with_name("all.json")
SRC = {"all_html": None}
EFFORTS = {"minimal", "low", "medium", "high", "xhigh", "max"}
LB_MAP = {  # homepage key -> leaderboard "scores" key
    "briefcaseElo": "aa-briefcase",
    "automationBenchPartialScore": "automationbench-aa",
    "terminalBench41": "terminalbench-4-1",
    "frontierCode20": "frontiercode-2-0",
    "omniscienceAccuracy": "omniscience-accuracy",
    "gdpPdfAllPass": "gdp-pdf",
    "hleDiamond": "hle-diamond",
    "critptAgenticHard": "critpt-v2-hard",
    "terminalBenchScience": "terminal-bench-science",
}


def _flight(html):
    parts = []
    for c in re.findall(r"<script>self\.__next_f\.push\((\[.*?\])\)</script>", html, re.S):
        try:
            arr = json.loads(c)
        except ValueError:
            continue
        if len(arr) > 1 and isinstance(arr[1], str):
            parts.append(arr[1])
    return "".join(parts)


def extract_all(html):
    """Full leaderboard (every effort level) from /leaderboards/models."""
    blob = _flight(html)
    if not blob:
        raise RuntimeError("no Next.js flight payload found (site layout changed?)")
    dec = json.JSONDecoder()

    def grab(key, pred):
        best = None
        for m in re.finditer('"%s":' % key, blob):
            try:
                obj, _ = dec.raw_decode(blob, m.end())
            except ValueError:
                continue
            if isinstance(obj, list) and obj and isinstance(obj[0], dict) and pred(obj[0]):
                if best is None or len(obj) > len(best):
                    best = obj
        return best

    rows = grab("initialModels", lambda o: "modelCreatorName" in o)
    if not rows:
        raise RuntimeError("full model list not found (site layout changed?)")
    rel = grab("releases", lambda o: "releaseDate" in o) or []
    dates = {r.get("slug"): r.get("releaseDate") for r in rel}
    keep = []
    for r in rows:
        if isinstance(r.get("intelligenceIndex"), (int, float)):
            r["_releaseDate"] = dates.get((r.get("release") or {}).get("slug"))
            keep.append(r)
    v = re.search(r"Intelligence Index v(\d+(?:\.\d+){1,2})", html)
    return keep, (v.group(1) if v else "")


def read_all_cache():
    try:
        d = json.loads(ALL_CACHE_FILE.read_text(encoding="utf-8"))
        if time.time() - d.get("fetched_at", 0) < CACHE_TTL:
            return d["rows"], d.get("version", "")
    except Exception:  # noqa: BLE001
        pass
    return None


def write_all_cache(rows, version):
    try:
        ALL_CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        ALL_CACHE_FILE.write_text(json.dumps({"fetched_at": time.time(), "version": version, "rows": rows}),
                                  encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass


def fetch_all_live():
    if SRC["all_html"]:
        return extract_all(Path(SRC["all_html"]).read_text(encoding="utf-8"))
    return extract_all(http_get(LB_URL))


def load_all(refresh=False):
    if not SRC["all_html"] and not refresh:
        c = read_all_cache()
        if c:
            return c[0]
    rows, ver = fetch_all_live()
    if not SRC["all_html"]:
        write_all_cache(rows, ver)
    return rows


def lb_to_raw(r):
    """Convert a leaderboard row into the homepage row schema."""
    sc = r.get("scores") or {}
    cost = r.get("intelligenceIndexCostPerTask")
    raw = {
        "id": r.get("id"),
        "name": r.get("name"),
        "shortName": r.get("shortName"),
        "releaseDate": r.get("_releaseDate"),
        "isReasoning": r.get("isReasoning"),
        "isOpenWeights": r.get("isOpenWeights"),
        "sizeClass": r.get("paramClass"),
        "intelligenceIndex": r.get("intelligenceIndex"),
        "intelligenceIndexCostPerTask": {"total": cost} if cost is not None else None,
        "intelligenceIndexTimePerTask": r.get("intelligenceIndexTimePerTask"),
        "creator": {"name": r.get("modelCreatorName"), "color": r.get("modelCreatorColor")},
        "contextWindowTokens": r.get("contextWindowTokens"),
        "price1mInputTokens": r.get("price1mInputTokens"),
        "price1mOutputTokens": r.get("price1mOutputTokens"),
        "outputSpeed": r.get("outputSpeed"),
    }
    for hk, lk in LB_MAP.items():
        raw[hk] = sc.get(lk)
    nh = sc.get("omniscience-non-hallucination")
    if isinstance(nh, (int, float)):
        raw["omniscienceHallucinationRate"] = 1.0 - nh
    m = re.search(r"\(([^()]+)\)\s*$", r.get("shortName") or "")
    if m and m.group(1).lower() in EFFORTS:
        raw["effort"] = {"label": m.group(1).lower()}
    return raw


def merge_all(rows, home_raws):
    """Leaderboard rows, enriched with the richer homepage data where a model matches by name."""
    hmap = {}
    for h in home_raws:
        for k in (h.get("name"), h.get("shortName")):
            if k:
                hmap.setdefault(k.lower(), h)
    out = []
    for r in rows:
        raw = lb_to_raw(r)
        h = hmap.get((r.get("name") or "").lower()) or hmap.get((r.get("shortName") or "").lower())
        if h:
            raw.update({k: v for k, v in h.items() if v is not None})
        out.append(raw)
    return out


@dataclass
class Model:
    slug: str
    name: str
    creator: str
    color: tuple
    index: float | None
    cost: float | None
    minutes: float | None
    tokens: float | None
    released: str
    reasoning: bool
    open_weights: bool
    raw: dict = field(repr=False)
    rank: int = 0


def _num(x):
    return float(x) if isinstance(x, (int, float)) and not isinstance(x, bool) else None


def _obj(x):
    if isinstance(x, str):
        try:
            x = json.loads(x)
        except ValueError:
            return {}
    return x if isinstance(x, dict) else {}


def hex_rgb(h: str):
    try:
        h = h.lstrip("#")
        if len(h) == 3:
            h = "".join(c * 2 for c in h)
        return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))
    except Exception:  # noqa: BLE001
        return (154, 160, 166)


def normalize(raws):
    models = []
    for r in raws:
        cr = r.get("creator") or {}
        secs = _num(r.get("intelligenceIndexTimePerTask"))
        models.append(Model(
            slug=str(r.get("name") or r.get("slug") or r.get("id") or "?"),
            name=r.get("shortName") or r.get("name") or "?",
            creator=cr.get("name") or "?",
            color=hex_rgb(cr.get("color") or "#9aa0a6"),
            index=_num(r.get("intelligenceIndex")),
            cost=(_num(_obj(r.get("intelligenceIndexCostPerTask")).get("total")) or None),
            minutes=None if secs is None else secs / 60.0,
            tokens=_num(_obj(r.get("intelligenceIndexOutputTokensPerTask")).get("output")),
            released=r.get("releaseDate") or "",
            reasoning=bool(r.get("isReasoning")),
            open_weights=bool(r.get("isOpenWeights")),
            raw=r,
        ))
    ranked = sorted((m for m in models if m.index is not None), key=lambda m: -m.index)
    for i, m in enumerate(ranked, 1):
        m.rank = i
    return models


# --------------------------------------------------------------------------- colors

FG = (226, 229, 236)
DIM = (122, 128, 142)
MUTED = (82, 88, 102)
ACCENT = (130, 170, 255)
SELBG = (38, 43, 64)
TRACK = (33, 36, 48)

SCORE = [(0.0, (244, 63, 94)), (0.30, (251, 146, 60)), (0.50, (250, 204, 21)),
         (0.72, (132, 225, 60)), (1.0, (45, 212, 191))]
HEAT = [(0.0, (74, 222, 128)), (0.5, (250, 204, 21)), (1.0, (248, 113, 113))]
TITLE = [(0.0, (96, 165, 250)), (0.5, (167, 139, 250)), (1.0, (244, 114, 182))]
PARTIAL = " ▏▎▍▌▋▊▉"


def lerp(a, b, t):
    return tuple(round(a[i] + (b[i] - a[i]) * t) for i in range(3))


def ramp(stops, t):
    t = min(1.0, max(0.0, t))
    for (t0, c0), (t1, c1) in zip(stops, stops[1:]):
        if t <= t1:
            return lerp(c0, c1, 0.0 if t1 == t0 else (t - t0) / (t1 - t0))
    return stops[-1][1]


def visible_color(c, floor=120):
    lum = 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2]
    if lum >= floor:
        return tuple(c)
    t = (floor - lum) / (255 - lum)
    return tuple(round(v + (255 - v) * t) for v in c)


@lru_cache(maxsize=None)
def S(fg=None, bg=None, bold=False, dim=False):
    return Style(color=Color.from_rgb(*fg) if fg else None,
                 bgcolor=Color.from_rgb(*bg) if bg else None,
                 bold=True if bold else None, dim=True if dim else None)


def T():
    return Text(no_wrap=True, overflow="crop")


def fit(s, w, right=False):
    s = str(s)
    if cell_len(s) > w:
        out = ""
        for ch in s:
            if cell_len(out + ch) > w - 1:
                break
            out += ch
        s = out.rstrip() + "…"
    pad = max(0, w - cell_len(s))
    return (" " * pad + s) if right else (s + " " * pad)


def _lin(v):
    v /= 255.0
    return v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4


def rel_lum(c):
    return 0.2126 * _lin(c[0]) + 0.7152 * _lin(c[1]) + 0.0722 * _lin(c[2])


def badge_colors(c, floor=0.07):
    """Brand colour as a badge background, plus the text colour with the best contrast."""
    c = tuple(c)
    for _ in range(24):
        if rel_lum(c) >= floor:
            break
        c = lerp(c, (255, 255, 255), 0.12)
    L = rel_lum(c)
    white = 1.05 / (L + 0.05)
    black = (L + 0.05) / 0.05
    return c, ((255, 255, 255) if white >= black else (12, 14, 20))


def fit_name(s, w):
    """Left-aligned fit that keeps a trailing '(effort)' suffix visible."""
    if cell_len(s) <= w:
        return s + " " * (w - cell_len(s))
    s = s.replace("non-reasoning", "non-reas.")
    if cell_len(s) <= w:
        return s + " " * (w - cell_len(s))
    m = re.match(r"^(.*?)(\s*\([^()]*\))$", s)
    if m and cell_len(m.group(2)) + 4 < w:
        base, suf = m.group(1), m.group(2)
        room = w - cell_len(suf) - 1
        out = ""
        for ch in base:
            if cell_len(out + ch) > room:
                break
            out += ch
        s2 = out.rstrip() + "\u2026" + suf
        return s2 + " " * max(0, w - cell_len(s2))
    return fit(s, w)


def add_bar(t, frac, width, stops=SCORE):
    frac = min(1.0, max(0.0, frac))
    full, part = divmod(round(frac * width * 8), 8)
    for i in range(width):
        c = ramp(stops, i / max(1, width - 1))
        if i < full:
            t.append("█", S(fg=c))
        elif i == full and part:
            t.append(PARTIAL[part], S(fg=c, bg=TRACK))
        else:
            t.append(" ", S(bg=TRACK))


def fmt_cost(v):
    if v is None:
        return "—"
    if v < 0.01:
        return f"${v:.3f}"
    if v < 10:
        return f"${v:.2f}"
    if v < 100:
        return f"${v:.1f}"
    return f"${v:,.0f}"


def fmt_min(v):
    if v is None:
        return "—"
    return f"{v:.1f}m" if v < 10 else f"{v:.0f}m"


def fmt_tok(v):
    if v is None:
        return "—"
    if v >= 1e6:
        return f"{v / 1e6:.1f}M"
    if v >= 1e3:
        return f"{v / 1e3:.0f}k"
    return f"{v:.0f}"


def heat_t(v, lo, hi):
    if v is None or lo is None or hi is None or v <= 0 or lo <= 0 or hi <= lo:
        return 0.5
    return (math.log(v) - math.log(lo)) / (math.log(hi) - math.log(lo))


def age(ts):
    d = max(0, time.time() - ts)
    if d < 60:
        return "just now"
    if d < 3600:
        return f"{d / 60:.0f}m ago"
    return f"{d / 3600:.1f}h ago"


# --------------------------------------------------------------------------- state

SORTS = [  # label, key, default-descending
    ("Intelligence Index", lambda m: m.index, True),
    ("Cost / task", lambda m: m.cost, False),
    ("Time / task", lambda m: m.minutes, False),
    ("Output tokens / task", lambda m: m.tokens, False),
    ("Release date", lambda m: (m.released or None), True),
    ("Name", lambda m: m.name.lower(), False),
]
SORT_IDS = {"index": 0, "cost": 1, "time": 2, "tokens": 3, "date": 4, "name": 5}

EVALS = [  # label, raw key, kind
    ("AA-Briefcase", "briefcaseElo", "elo"),
    ("AutomationBench-AA", "automationBenchPartialScore", "pct"),
    ("Terminal-Bench 4.1", "terminalBench41", "pct"),
    ("FrontierCode-AA 2.0", "frontierCode20", "pct"),
    ("AA-Omniscience (accuracy)", "omniscienceAccuracy", "pct"),
    ("GDP.pdf", "gdpPdfAllPass", "pct"),
    ("HLE-Diamond", "hleDiamond", "pct"),
    ("CritPt (Hard subset)", "critptAgenticHard", "pct"),
    ("Terminal-Bench-Science", "terminalBenchScience", "pct"),
]


@dataclass
class State:
    models: list
    version: str
    fetched_at: float
    source: str = ""
    sort: int = 0
    invert: bool = False
    sel: int = 0
    top: int = 0
    detail: bool = False
    open_only: bool = False
    thinking_only: bool = False
    creator: str | None = None
    query: str = ""
    typing: bool = False
    status: str = ""
    status_until: float = 0.0
    loading: bool = False
    home_models: list = field(default_factory=list)
    home_raws: list = field(default_factory=list)
    full_rows: list | None = None
    all_models: list | None = None
    expanded: bool = False
    want_expand: bool = False


def visible(st: State):
    ms = st.models
    if st.open_only:
        ms = [m for m in ms if m.open_weights]
    if st.thinking_only:
        ms = [m for m in ms if m.reasoning]
    if st.creator:
        ms = [m for m in ms if m.creator == st.creator]
    q = st.query.strip().lower()
    if q:
        toks = q.split()
        ms = [m for m in ms if all(t in f"{m.name} {m.creator}".lower() for t in toks)]
    _, key, desc = SORTS[st.sort]
    desc = desc != st.invert
    have = [m for m in ms if key(m) is not None]
    miss = [m for m in ms if key(m) is None]
    have.sort(key=key, reverse=desc)
    return have + miss


def creators_by_best(st: State):
    best = {}
    for m in st.models:
        best[m.creator] = max(best.get(m.creator, -1), m.index or -1)
    return sorted(best, key=lambda c: -best[c])


def flash(st: State, msg: str, secs: float = 2.5):
    st.status = msg
    st.status_until = time.time() + secs


# --------------------------------------------------------------------------- rendering

OPTIONAL = [("creator", 14), ("cost", 8), ("time", 6), ("access", 8), ("tokens", 7), ("date", 11)]
PRIORITY = ["cost", "access", "creator", "time", "tokens", "date"]


@dataclass
class Spec:
    name_w: int
    bar_w: int
    cols: tuple


def tokens_ok(models):
    return sum(1 for m in models if m.tokens) * 2 >= max(1, len(models))


def make_spec(width, models):
    name_w = max(14, max((cell_len(m.name) for m in models), default=14))
    name_w = max(10, min(34, name_w, width - 28, max(26, width - 58)))
    fixed = name_w + 13
    tok_ok = tokens_ok(models)
    widths = dict(OPTIONAL)
    chosen, used = set(), 0
    for key in PRIORITY:
        if key == "tokens" and not tok_ok:
            continue
        w = widths[key]
        if fixed + used + w + 10 <= width:
            chosen.add(key)
            used += w
    bar_w = max(4, min(64, width - fixed - used))
    return Spec(name_w, bar_w, tuple(k for k, _ in OPTIONAL if k in chosen))


def scale_max(models):
    mx = max((m.index for m in models if m.index is not None), default=10)
    return max(10, math.ceil(mx / 10) * 10)


def title_text(st):
    t = T()
    t.append(" ◆ ", S(fg=(167, 139, 250), bold=True))
    word = "ARTIFICIAL ANALYSIS"
    for i, ch in enumerate(word):
        t.append(ch, S(fg=ramp(TITLE, i / (len(word) - 1)), bold=True))
    t.append("  Intelligence Index", S(fg=FG, bold=True))
    if st.version:
        t.append(f" v{st.version}", S(fg=DIM))
    return t


def subtitle_text(st, vis, width=None):
    label, _, desc = SORTS[st.sort]
    arrow = "▼" if (desc != st.invert) else "▲"
    t = T()
    t.append(f" {len(vis)}", S(fg=FG, bold=True))
    t.append(f"/{len(st.models)} models" + (" (expanded)" if st.expanded else ""), S(fg=DIM))
    t.append("  ·  sort ", S(fg=DIM))
    t.append(f"{label} {arrow}", S(fg=ACCENT, bold=True))
    for on, txt in ((st.open_only, "open weights"), (st.thinking_only, "reasoning")):
        if on:
            t.append(f"  ·  {txt}", S(fg=(120, 230, 140)))
    if st.creator:
        t.append(f"  ·  {st.creator}", S(fg=(250, 204, 21)))
    if st.query:
        t.append(f"  ·  /{st.query}", S(fg=(250, 204, 21)))
    for extra in (f"  ·  {age(st.fetched_at)} ({st.source})", f"  ·  {age(st.fetched_at)}"):
        if width is None or t.cell_len + cell_len(extra) <= width:
            t.append(extra, S(fg=MUTED))
            break
    if st.loading:
        frames = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
        t.append(f"  {frames[int(time.time() * 10) % len(frames)]} loading", S(fg=ACCENT))
    return t


def header_line(st, spec, vmax):
    t = T()
    hi = {0: "idx", 1: "cost", 2: "time", 3: "tokens", 4: "date", 5: "name"}[st.sort]

    def a(s, key=None):
        t.append(s, S(fg=ACCENT if key == hi else DIM, bold=True))

    a(" ")
    a(fit("#", 4, True))
    a(" ")
    a(fit("Model", spec.name_w), "name")
    if "creator" in spec.cols:
        a(" "); a(fit(" Creator", 13))
    a(" ")
    a(fit("Index", 5, True), "idx")
    a(" ")
    scale = f"0{' ' * max(0, spec.bar_w - 1 - len(str(vmax)))}{vmax}"
    t.append(scale[:spec.bar_w], S(fg=MUTED))
    if "cost" in spec.cols:
        a(" "); a(fit("$/task", 7, True), "cost")
    if "time" in spec.cols:
        a(" "); a(fit("Time", 5, True), "time")
    if "tokens" in spec.cols:
        a(" "); a(fit("Tokens", 6, True), "tokens")
    if "date" in spec.cols:
        a(" "); a(fit("Released", 10), "date")
    if "access" in spec.cols:
        a(" "); a(fit("Weights", 7))
    return t


def row_line(m, spec, vmax, sel, rng):
    bg = SELBG if sel else None
    t = T()

    def a(s, fg=None, bold=False, dim=False):
        t.append(s, S(fg=fg, bg=bg, bold=bold, dim=dim))

    a("▌" if sel else " ", ACCENT)
    a(fit(f"#{m.rank}" if m.rank else "—", 4, True), DIM)
    a(" ")
    a(fit_name(m.name, spec.name_w), FG, bold=sel)
    if "creator" in spec.cols:
        bgc, fgc = badge_colors(m.color)
        a(" ")
        t.append(" " + fit(m.creator, 11) + " ", S(fg=fgc, bg=bgc, bold=True))
    a(" ")
    if m.index is None:
        a(fit("—", 5, True), DIM)
        a(" ")
        a(" " * spec.bar_w)
    else:
        a(fit(f"{m.index:.2f}", 5, True), ramp(SCORE, m.index / vmax), bold=True)
        a(" ")
        add_bar(t, m.index / vmax, spec.bar_w)
    if "cost" in spec.cols:
        a(" "); a(fit(fmt_cost(m.cost), 7, True), ramp(HEAT, heat_t(m.cost, *rng["cost"])) if m.cost else DIM)
    if "time" in spec.cols:
        a(" "); a(fit(fmt_min(m.minutes), 5, True), ramp(HEAT, heat_t(m.minutes, *rng["time"])) if m.minutes else DIM)
    if "tokens" in spec.cols:
        a(" "); a(fit(fmt_tok(m.tokens), 6, True), ramp(HEAT, heat_t(m.tokens, *rng["tokens"])) if m.tokens else DIM)
    if "date" in spec.cols:
        a(" "); a(fit(m.released or "—", 10), DIM)
    if "access" in spec.cols:
        a(" ")
        a(fit("Open" if m.open_weights else "Closed", 7),
          (120, 230, 140) if m.open_weights else (140, 148, 170))
    return t


def ranges(models):
    def rg(vals):
        vals = [v for v in vals if v]
        return (min(vals), max(vals)) if vals else (None, None)
    return {"cost": rg(m.cost for m in models), "time": rg(m.minutes for m in models),
            "tokens": rg(m.tokens for m in models)}


HINTS = [("↑↓", "move"), ("⏎", "details"), ("e", "expand"), ("s", "sort"), ("/", "search"), ("r", "refresh"),
         ("o", "open"), ("t", "reasoning"), ("c", "creator"), ("i", "invert"), ("x", "reset"), ("q", "quit")]


def hints_text(width=200, expanded=False, mixed=True):
    def size(its):
        return 1 + sum(cell_len(k) + 1 + cell_len(l) + 2 for k, l in its)
    quit_hint = HINTS[-1]
    keep = [(k, "collapse" if (k == "e" and expanded) else l) for k, l in HINTS[:-1]
            if not (k == "t" and not mixed)]
    while keep and size(keep + [quit_hint]) > width:
        keep.pop()
    t = T()
    t.append(" ")
    for k, label in keep + [quit_hint]:
        t.append(k, S(fg=ACCENT, bold=True))
        t.append(f" {label}  ", S(fg=DIM))
    return t


def status_text(st, vis, rows):
    t = T()
    if st.typing:
        t.append(" / ", S(fg=ACCENT, bold=True))
        t.append(st.query, S(fg=FG))
        t.append("█", S(fg=ACCENT))
        t.append("   Enter accept · Esc clear", S(fg=DIM))
    elif st.status and time.time() < st.status_until:
        t.append(f" {st.status}", S(fg=(250, 204, 21)))
    else:
        if vis:
            t.append(f" rows {st.top + 1}-{min(st.top + rows, len(vis))} of {len(vis)}", S(fg=DIM))
        else:
            t.append(" no matches (x to reset filters)", S(fg=(248, 113, 113)))
        t.append("   data: artificialanalysis.ai", S(fg=MUTED))
    return t


def render_list(st, width, height=None):
    vis = visible(st)
    spec = make_spec(width, st.models)
    vmax = scale_max(st.models)
    rng = ranges(st.models)
    static = height is None
    rows = len(vis) if static else max(1, height - 5)
    if not static:
        st.sel = max(0, min(st.sel, len(vis) - 1))
        if st.sel < st.top:
            st.top = st.sel
        if st.sel >= st.top + rows:
            st.top = st.sel - rows + 1
        st.top = max(0, min(st.top, max(0, len(vis) - rows)))
    else:
        st.top = 0
    lines = [title_text(st), subtitle_text(st, vis, width), header_line(st, spec, vmax)]
    for i, m in enumerate(vis[st.top: st.top + rows], st.top):
        lines.append(row_line(m, spec, vmax, (not static) and i == st.sel, rng))
    if static:
        f = T()
        f.append(" data: artificialanalysis.ai", S(fg=MUTED))
        lines.append(f)
    else:
        while len(lines) < height - 2:
            lines.append(T())
        lines.append(status_text(st, vis, rows))
        lines.append(hints_text(width, st.expanded, st.thinking_only or any(not m.reasoning for m in st.models)))
    return lines


def fmt_eval(kind, v):
    return f"{v:,.0f} Elo" if kind == "elo" else f"{v * 100:.1f}%"


def render_detail(st, width, height):
    vis = visible(st)
    if not vis:
        st.detail = False
        return render_list(st, width, height)
    st.sel = max(0, min(st.sel, len(vis) - 1))
    m = vis[st.sel]
    vmax = scale_max(st.models)
    nrank = sum(1 for x in st.models if x.index is not None)
    c = visible_color(m.color)
    L = [title_text(st), T()]

    t = T()
    bgc, fgc = badge_colors(m.color)
    t.append("  ")
    t.append(m.name, S(fg=FG, bold=True))
    t.append("   ")
    t.append(" " + m.creator + " ", S(fg=fgc, bg=bgc, bold=True))
    if m.rank:
        t.append(f"   rank #{m.rank} of {nrank}", S(fg=DIM))
    L.append(t)

    t = T()
    t.append("  Intelligence Index  ", S(fg=DIM))
    if m.index is not None:
        t.append(f"{m.index:.2f} ", S(fg=ramp(SCORE, m.index / vmax), bold=True))
        add_bar(t, m.index / vmax, max(10, min(60, width - 34)))
    L.append(t)

    raw = m.raw
    facts = [m.released or "release n/a", "reasoning" if m.reasoning else "non-reasoning",
             "open weights" + (f" ({raw.get('openSourceCategorization')})" if raw.get("openSourceCategorization") else "")
             if m.open_weights else "proprietary"]
    p = _num(raw.get("parameters"))
    if p:
        facts.append(f"{p / 1000:.2f}T params" if p >= 1000 else f"{p:g}B params")
    if raw.get("sizeClass"):
        facts.append(f"{raw['sizeClass']} class")
    eff = raw.get("effort")
    if isinstance(eff, dict):
        eff = eff.get("label") or eff.get("slug")
    if eff:
        facts.append(f"effort {eff}")
    sep, cur, fact_lines = "  ·  ", "", []
    for f in facts:
        cand = f if not cur else cur + sep + f
        if cur and cell_len(cand) > width - 4:
            fact_lines.append(cur)
            cur = f
        else:
            cur = cand
    if cur:
        fact_lines.append(cur)
    for fl in fact_lines:
        t = T()
        t.append("  " + fl, S(fg=DIM))
        L.append(t)
    L.append(T())

    t = T()
    t.append("  INDEX COMPONENTS", S(fg=ACCENT, bold=True))
    t.append("  (value · rank among models · relative standing)", S(fg=MUTED))
    L.append(t)
    bw = max(8, min(40, width - 2 - 26 - 12 - 9 - 3))
    for label, key, kind in EVALS:
        v = _num(raw.get(key))
        vals = [_num(x.raw.get(key)) for x in st.models]
        vals = [x for x in vals if x is not None]
        t = T()
        t.append("  " + fit(label, 26), S(fg=FG))
        if v is None:
            t.append(fit("—", 12, True), S(fg=MUTED))
        else:
            lo, hi = min(vals), max(vals)
            frac = 0.5 if hi == lo else (v - lo) / (hi - lo)
            rank = 1 + sum(1 for x in vals if x > v)
            t.append(fit(fmt_eval(kind, v), 12, True), S(fg=ramp(SCORE, frac), bold=True))
            t.append(fit(f"#{rank}/{len(vals)}", 9, True), S(fg=DIM))
            t.append("  ")
            add_bar(t, frac, bw)
        L.append(t)
    L.append(T())

    t = T()
    t.append("  COST & SPEED PER INDEX TASK", S(fg=ACCENT, bold=True))
    L.append(t)
    cost = _obj(raw.get("intelligenceIndexCostPerTask"))
    toks = _obj(raw.get("intelligenceIndexOutputTokensPerTask"))
    rng = ranges(st.models)

    def kv(label, val, color):
        t = T()
        t.append("  " + fit(label, 26), S(fg=FG))
        t.append(val, S(fg=color, bold=True))
        L.append(t)

    kv("cost per task", fmt_cost(m.cost), ramp(HEAT, heat_t(m.cost, *rng["cost"])) if m.cost else DIM)
    extra = [f"{k} {fmt_cost(_num(cost.get(k)))}" for k in ("input", "output", "reasoning") if _num(cost.get(k))]
    if extra:
        t = T()
        t.append("  " + fit("", 26) + "   ".join(extra), S(fg=DIM))
        L.append(t)
    kv("time per task", fmt_min(m.minutes), ramp(HEAT, heat_t(m.minutes, *rng["time"])) if m.minutes else DIM)
    out = fmt_tok(m.tokens)
    parts = [f"{k} {fmt_tok(_num(toks.get(k)))}" for k in ("reasoning", "answer") if _num(toks.get(k))]
    kv("output tokens per task", out + ("   (" + ", ".join(parts) + ")" if parts else ""),
       ramp(HEAT, heat_t(m.tokens, *rng["tokens"])) if m.tokens else DIM)
    h = _num(raw.get("omniscienceHallucinationRate"))
    if h is not None:
        kv("omniscience hallucination", f"{h * 100:.1f}%  (lower is better)", ramp(HEAT, h))
    spd = _num(raw.get("outputSpeed"))
    if spd:
        kv("output speed", f"{spd:.0f} tok/s", FG)
    pin, pout = _num(raw.get("price1mInputTokens")), _num(raw.get("price1mOutputTokens"))
    if pin is not None and pout is not None:
        kv("price per 1M tokens", f"${pin:g} in  /  ${pout:g} out", FG)
    ctx = _num(raw.get("contextWindowTokens"))
    if ctx:
        kv("context window", fmt_tok(ctx), FG)
    mods = ["text"] + [n for n, k in (("image", "inputModalityImage"), ("speech", "inputModalitySpeech"),
                                      ("video", "inputModalityVideo")) if raw.get(k)]
    if "inputModalityImage" in raw:
        kv("input modalities", ", ".join(mods), DIM)

    L = L[: max(1, height - 2)]
    while len(L) < height - 2:
        L.append(T())
    t = T()
    t.append(f" {st.sel + 1}/{len(vis)}", S(fg=DIM))
    if st.status and time.time() < st.status_until:
        t.append(f"   {st.status}", S(fg=(250, 204, 21)))
    L.append(t)
    t = T()
    t.append(" ")
    for k, label in (("←→", "prev/next"), ("Esc/⏎", "back"), ("r", "refresh"), ("q", "quit")):
        t.append(k, S(fg=ACCENT, bold=True))
        t.append(f" {label}  ", S(fg=DIM))
    L.append(t)
    return L


def frame(st, width, height):
    return render_detail(st, width, height) if st.detail else render_list(st, width, height)


# --------------------------------------------------------------------------- input

ESC_MAP = {"A": "up", "B": "down", "C": "right", "D": "left", "H": "home", "F": "end",
           "5~": "pgup", "6~": "pgdn", "1~": "home", "4~": "end", "7~": "home", "8~": "end"}


def tokenize(data: str):
    i = 0
    while i < len(data):
        c = data[i]
        if c == "\x1b":
            if i + 1 < len(data) and data[i + 1] in "[O":
                j = i + 2
                while j < len(data) and not (data[j].isalpha() or data[j] == "~"):
                    j += 1
                yield ESC_MAP.get(data[i + 2: j + 1], "unknown")
                i = j + 1
            else:
                yield "esc"
                i += 1
        elif c in "\r\n":
            yield "enter"; i += 1
        elif c in "\x7f\b":
            yield "backspace"; i += 1
        elif c == "\x03":
            yield "ctrl-c"; i += 1
        else:
            yield c; i += 1


# Windows console navigation keys (the code after a \x00 or \xe0 prefix) as the ANSI sequences tokenize() knows
WIN_KEYS = {"H": "\x1b[A", "P": "\x1b[B", "M": "\x1b[C", "K": "\x1b[D", "G": "\x1b[H", "O": "\x1b[F",
            "I": "\x1b[5~", "Q": "\x1b[6~"}


class RawKeys:
    """Unbuffered keyboard input: termios + select on POSIX, msvcrt on Windows."""

    def __enter__(self):
        if msvcrt is None:
            self.fd = sys.stdin.fileno()
            self.old = termios.tcgetattr(self.fd)
            tty.setcbreak(self.fd)
        return self

    def __exit__(self, *exc):
        if msvcrt is None:
            termios.tcsetattr(self.fd, termios.TCSADRAIN, self.old)

    def read(self, timeout):
        """Pending input as text; None if nothing arrived within `timeout`; "" at end of input."""
        if msvcrt is None:
            r, _, _ = select.select([self.fd], [], [], timeout)
            if not r:
                return None
            return os.read(self.fd, 64).decode("utf-8", "ignore")
        deadline = time.monotonic() + timeout
        while True:
            out = ""
            while msvcrt.kbhit():
                ch = msvcrt.getwch()
                if ch in ("\x00", "\xe0"):  # special key: the next call returns its code
                    out += WIN_KEYS.get(msvcrt.getwch(), "")
                else:
                    out += ch
            if out:
                return out
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.02)


def handle(st: State, key: str, page: int):
    vis = visible(st)
    cur = vis[st.sel].slug if vis and 0 <= st.sel < len(vis) else None

    def reselect():
        v = visible(st)
        st.sel = next((i for i, m in enumerate(v) if m.slug == cur), 0)
        st.top = 0

    if st.typing:
        if key == "enter":
            st.typing = False
        elif key == "esc":
            st.typing = False; st.query = ""; reselect()
        elif key == "backspace":
            st.query = st.query[:-1]; reselect()
        elif key == "ctrl-c":
            return "quit"
        elif len(key) == 1 and key.isprintable():
            st.query += key; reselect()
        return None

    if key in ("q", "ctrl-c"):
        return "quit"
    if key == "r":
        return "refresh"
    if key == "e" and not st.detail:
        return "expand"
    n = len(vis)
    if st.detail:
        if key in ("esc", "enter", "backspace", "b"):
            st.detail = False
        elif key in ("right", "l", "n", "down", "j"):
            st.sel = min(n - 1, st.sel + 1)
        elif key in ("left", "h", "p", "up", "k"):
            st.sel = max(0, st.sel - 1)
        return None

    if key in ("down", "j"):
        st.sel = min(n - 1, st.sel + 1)
    elif key in ("up", "k"):
        st.sel = max(0, st.sel - 1)
    elif key == "pgdn":
        st.sel = min(n - 1, st.sel + page)
    elif key == "pgup":
        st.sel = max(0, st.sel - page)
    elif key in ("home", "g"):
        st.sel = 0
    elif key in ("end", "G"):
        st.sel = max(0, n - 1)
    elif key in ("enter", " ", "right", "l"):
        if vis:
            st.detail = True
    elif key == "s":
        st.sort = (st.sort + 1) % len(SORTS)
        if SORTS[st.sort][0].startswith("Output tokens") and not tokens_ok(st.models):
            st.sort = (st.sort + 1) % len(SORTS)
        reselect()
        flash(st, f"sort: {SORTS[st.sort][0]}")
    elif key == "i":
        st.invert = not st.invert; reselect()
    elif key == "o":
        st.open_only = not st.open_only; reselect()
    elif key == "t":
        st.thinking_only = not st.thinking_only; reselect()
    elif key == "c":
        opts = [None] + creators_by_best(st)
        st.creator = opts[(opts.index(st.creator) + 1) % len(opts)] if st.creator in opts else None
        reselect()
    elif key == "/":
        st.typing = True
    elif key == "x":
        st.open_only = st.thinking_only = False
        st.creator = None; st.query = ""; st.invert = False; st.sort = 0
        reselect(); flash(st, "filters reset")
    elif key == "esc":
        if st.query or st.creator or st.open_only or st.thinking_only:
            st.query = ""; st.creator = None; st.open_only = st.thinking_only = False; reselect()
        else:
            return "quit"
    return None


class Fetch(threading.Thread):
    def __init__(self, home=False, full=False):
        super().__init__(daemon=True)
        self.home, self.full = home, full
        self.result = {}
        self.error = None

    def run(self):
        try:
            if self.home:
                self.result["home"] = fetch_live()
            if self.full:
                self.result["full"] = fetch_all_live()
        except Exception as e:  # noqa: BLE001
            self.error = e


def swap_models(st: State, models, expanded: bool):
    vis = visible(st)
    cur = vis[st.sel].slug if vis and 0 <= st.sel < len(vis) else None
    st.models, st.expanded = models, expanded
    if st.creator and not any(m.creator == st.creator for m in models):
        st.creator = None
    if SORTS[st.sort][0].startswith("Output tokens") and not tokens_ok(models):
        st.sort = 0
    v = visible(st)
    st.sel = next((i for i, m in enumerate(v) if m.slug == cur), 0)
    st.top = 0


def rebuild_all(st: State):
    if st.full_rows is not None:
        st.all_models = normalize(merge_all(st.full_rows, st.home_raws))


def do_expand(st: State, worker):
    if st.expanded:
        swap_models(st, st.home_models, False)
        flash(st, f"collapsed: {len(st.models)} default models")
        return worker
    if st.all_models is None and not SRC["all_html"]:
        c = read_all_cache()
        if c:
            st.full_rows = c[0]
            rebuild_all(st)
    if st.all_models is not None:
        swap_models(st, st.all_models, True)
        flash(st, f"expanded: {len(st.models)} models, all effort levels")
        return worker
    if worker is not None:
        flash(st, "busy, try again in a moment")
        return worker
    st.loading = True
    st.want_expand = True
    w = Fetch(full=True)
    w.start()
    return w


def finish_fetch(st: State, w: Fetch):
    st.loading = False
    want = st.want_expand
    st.want_expand = False
    if w.error or not w.result:
        flash(st, f"fetch failed: {w.error}", 5)
        return
    res = w.result
    if "home" in res:
        raws, ver = res["home"]
        st.home_raws = raws
        st.home_models = normalize(raws)
        st.version = ver or st.version
        st.fetched_at = time.time()
        st.source = "live"
        write_cache(raws, ver)
    if "full" in res:
        rows, ver = res["full"]
        st.full_rows = rows
        if not SRC["all_html"]:
            write_all_cache(rows, ver)
    if st.full_rows is not None:
        rebuild_all(st)
    go = st.expanded or (want and st.all_models is not None)
    swap_models(st, st.all_models if (go and st.all_models is not None) else st.home_models, go)
    flash(st, f"expanded: {len(st.models)} models, all effort levels" if (want and go) else "data updated")


# ----- main -----

def make_console(mode, width=None):
    if mode == "none":
        return Console(color_system=None, width=width, highlight=False)
    # "auto" lets Rich choose truecolor, 256 or 16 colours from the terminal (COLORTERM, Windows build, pipes)
    return Console(color_system=mode, force_terminal=(None if mode == "auto" else True),
                   width=width, highlight=False)


def run_tui(args, st: State):
    console = make_console(args.color)
    worker = None
    try:
        with RawKeys() as keys, Live(console=console, screen=True, auto_refresh=False) as live:
            last, dirty = None, True
            while True:
                size = console.size
                if worker is not None and not worker.is_alive():
                    finish_fetch(st, worker); worker = None; dirty = True
                if dirty or st.loading or size != last:
                    live.update(Group(*frame(st, size.width, size.height)), refresh=True)
                    last, dirty = size, False
                data = keys.read(0.15 if st.loading else 0.3)
                if data is None:
                    if st.status and time.time() > st.status_until:
                        st.status = ""; dirty = True
                    continue
                if data == "":
                    return
                page = max(1, size.height - 6)
                for key in tokenize(data):
                    act = handle(st, key, page)
                    if act == "quit":
                        return
                    if act == "refresh" and worker is None:
                        st.loading = True
                        worker = Fetch(home=True, full=st.expanded); worker.start()
                    elif act == "expand":
                        worker = do_expand(st, worker)
                dirty = True
    except KeyboardInterrupt:
        pass


def parse_args():
    ap = argparse.ArgumentParser(description="Artificial Analysis Intelligence Index TUI (truecolor)")
    ap.add_argument("--once", action="store_true", help="print a static table and exit")
    ap.add_argument("--top", type=int, default=0, help="limit rows in static mode")
    ap.add_argument("--refresh", action="store_true", help="ignore the cache")
    ap.add_argument("--html", help="parse a saved homepage HTML file instead of fetching")
    ap.add_argument("--json", action="store_true", help="dump normalized data as JSON and exit")
    ap.add_argument("--color", choices=["auto", "truecolor", "256", "none"], default="auto")
    ap.add_argument("--width", type=int, default=0, help="force width in static mode")
    ap.add_argument("--sort", choices=list(SORT_IDS), default="index")
    ap.add_argument("--invert", action="store_true")
    ap.add_argument("--open", dest="open_only", action="store_true", help="open-weights models only")
    ap.add_argument("--reasoning", action="store_true", help="reasoning models only")
    ap.add_argument("--creator", help="filter by creator name (exact)")
    ap.add_argument("--search", default="", help="initial search text")
    ap.add_argument("--expand", action="store_true", help="start with every effort-level variant (leaderboard list)")
    ap.add_argument("--all-html", help="parse a saved /leaderboards/models HTML file for the expanded list")
    return ap.parse_args()


def main():
    for stream in (sys.stdout, sys.stderr):  # Windows pipes and legacy locales default to a non-UTF-8 code page
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    args = parse_args()
    SRC["all_html"] = args.all_html
    try:
        raws, ver, ts, src = load(args)
    except Exception as e:  # noqa: BLE001
        print(f"error: {e}", file=sys.stderr)
        return 1
    home_models = normalize(raws)
    models, expanded, full_rows, all_models = home_models, False, None, None
    if args.expand:
        try:
            full_rows = load_all(args.refresh)
            all_models = normalize(merge_all(full_rows, raws))
            models, expanded = all_models, True
        except Exception as e:  # noqa: BLE001
            print(f"warning: full list unavailable ({e}); showing the default models", file=sys.stderr)
    if args.json:
        print(json.dumps([{"name": m.name, "creator": m.creator, "index": m.index, "cost_per_task": m.cost,
                           "minutes_per_task": m.minutes, "output_tokens_per_task": m.tokens,
                           "released": m.released, "reasoning": m.reasoning,
                           "open_weights": m.open_weights} for m in models], indent=2))
        return 0
    st = State(models=models, version=ver, fetched_at=ts, source=src, sort=SORT_IDS[args.sort],
               invert=args.invert, open_only=args.open_only, thinking_only=args.reasoning,
               creator=args.creator, query=args.search, home_models=home_models, home_raws=raws,
               full_rows=full_rows, all_models=all_models, expanded=expanded)
    interactive = (not args.once and sys.stdin.isatty() and sys.stdout.isatty() and HAVE_KEYS)
    if interactive:
        run_tui(args, st)
        return 0
    width = args.width or shutil.get_terminal_size((120, 24)).columns
    console = make_console(args.color, width)
    lines = render_list(st, width)
    if args.top:
        keep = 3 + args.top
        lines = lines[:keep] + lines[-1:]
    for ln in lines:
        console.print(ln)
    return 0


if __name__ == "__main__":
    sys.exit(main())
