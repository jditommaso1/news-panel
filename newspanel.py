"""News Panel: regional trending-story rankings built from major outlets' RSS feeds.

How it works
  1. Fetch the top-stories feed of every outlet in feeds.json (grouped by region).
  2. Group articles about the same story together (TF-IDF similarity of headline + summary).
  3. For each region, score every story by how many of that region's outlets carry it,
     how prominently (position in the feed) and how recently. Many outlets leading with the
     same story is the proxy for "generating the most interest".
  4. Write a static HTML panel with the top stories per region.

Usage
  python newspanel.py            # build site/index.html
  python newspanel.py --open     # build, then open it in your browser
  python newspanel.py --check    # only test every feed and report which ones work
"""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import html
import json
import math
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) NewsPanel/0.1 (personal RSS reader)"
FETCH_TIMEOUT = 20
HOST_SPACING = 1.0          # seconds between requests to the same host
MAX_AGE_HOURS = 48          # ignore articles older than this
MAX_ITEMS_PER_FEED = 40     # feeds are ordered by editorial priority; the tail adds noise
SIMILARITY_THRESHOLD = 0.35 # cosine similarity needed to join an existing story cluster
MERGE_THRESHOLD = 0.50      # centroid similarity needed to merge two clusters afterwards
TOP_N = 5


# --------------------------------------------------------------------------- data types

@dataclass
class Article:
    source: str
    region: str
    weight: float
    title: str
    link: str
    summary: str
    published: datetime | None
    position: int                      # 0 = top of the feed
    group: str = ""                    # feeds in one group count as a single outlet per region
    vector: dict[str, float] = field(default_factory=dict)


@dataclass
class Cluster:
    articles: list[Article] = field(default_factory=list)
    centroid: dict[str, float] = field(default_factory=dict)

    def add(self, art: Article) -> None:
        self.articles.append(art)
        for t, w in art.vector.items():
            self.centroid[t] = self.centroid.get(t, 0.0) + w


# --------------------------------------------------------------------------- fetching

_host_locks: dict[str, threading.Lock] = defaultdict(threading.Lock)
_host_locks_guard = threading.Lock()


def _host_lock(url: str) -> threading.Lock:
    with _host_locks_guard:
        return _host_locks[urllib.parse.urlsplit(url).hostname or ""]


def fetch(url: str) -> bytes:
    """GET a feed. Requests to the same host run one at a time, spaced out, so aggregators
    like Google News that serve several regional editions don't rate-limit us."""
    req = urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT,
        "Accept": "application/rss+xml, application/atom+xml, application/xml;q=0.9, text/xml;q=0.8, */*;q=0.5",
    })
    with _host_lock(url):
        for attempt in range(3):
            try:
                with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT) as resp:
                    data = resp.read()
                time.sleep(HOST_SPACING)
                return data
            except urllib.error.HTTPError as e:
                if e.code not in (429, 503) or attempt == 2:
                    raise
                time.sleep(5 * (attempt + 1))
    raise RuntimeError("unreachable")


def local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


TAG_RE = re.compile(r"<[^>]+>")
WS_RE = re.compile(r"\s+")


def clean_text(s: str | None) -> str:
    if not s:
        return ""
    s = html.unescape(TAG_RE.sub(" ", html.unescape(s)))
    return WS_RE.sub(" ", s).strip()


def parse_date(s: str | None) -> datetime | None:
    if not s:
        return None
    s = s.strip()
    try:
        d = parsedate_to_datetime(s)
    except (TypeError, ValueError, IndexError):
        try:
            d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.astimezone(timezone.utc)


def parse_feed(data: bytes) -> list[dict]:
    """Parse RSS 2.0, RSS 1.0 (RDF) or Atom into a list of {title, link, summary, date}."""
    try:
        root = ET.fromstring(data)
    except ET.ParseError:
        return parse_feed_loose(data.decode("utf-8", errors="replace"))
    items = []
    for el in root.iter():
        if local(el.tag) not in ("item", "entry"):
            continue
        rec = {"title": "", "link": "", "summary": "", "date": None}
        for child in el:
            name = local(child.tag)
            text = (child.text or "").strip()
            if name == "title":
                rec["title"] = clean_text(text)
            elif name == "link":
                href = child.get("href")
                if href and child.get("rel", "alternate") == "alternate":
                    rec["link"] = href
                elif text and not rec["link"]:
                    rec["link"] = text
            elif name in ("description", "summary") and not rec["summary"]:
                rec["summary"] = clean_text(text)
            elif name in ("encoded", "content") and not rec["summary"]:
                rec["summary"] = clean_text(text)
            elif name in ("pubdate", "published", "date", "updated") and not rec["date"]:
                rec["date"] = parse_date(text)
        if rec["title"]:
            items.append(rec)
    return items


ITEM_RE = re.compile(r"<(item|entry)\b.*?</\1>", re.S | re.I)


def _field(block: str, *names: str) -> str:
    for n in names:
        m = re.search(rf"<{n}\b[^>]*>(.*?)</{n}>", block, re.S | re.I)
        if m:
            v = m.group(1).strip()
            cdata = re.match(r"<!\[CDATA\[(.*)\]\]>$", v, re.S)
            return cdata.group(1) if cdata else v
    return ""


def parse_feed_loose(text: str) -> list[dict]:
    """Fallback for feeds that are not well-formed XML."""
    items = []
    for m in ITEM_RE.finditer(text):
        block = m.group(0)
        link = _field(block, "link")
        if not link:
            hm = re.search(r'<link\b[^>]*href="([^"]+)"', block, re.I)
            link = hm.group(1) if hm else ""
        title = clean_text(_field(block, "title"))
        if title:
            items.append({
                "title": title,
                "link": html.unescape(link.strip()),
                "summary": clean_text(_field(block, "description", "summary", "content:encoded")),
                "date": parse_date(_field(block, "pubDate", "published", "dc:date", "updated")),
            })
    return items


GOOGLE_SUFFIX_RE = re.compile(r"\s+[-–|]\s+[^-–|]{2,60}$")
# Leading emoji / "VIDEO:" / "LIVE:" style labels that outlets prepend to headlines.
TITLE_PREFIX_RE = re.compile(
    r"^(?:[^\w\s'\"‘“($£€]+\s*|(?:video|watch|live|breaking|exclusive|opinion|analysis|explainer|photos?|listen)\s*[:|–-]\s*)+",
    re.I | re.U,
)


def load_source(region: str, feed: dict, now: datetime) -> tuple[dict, list[Article]]:
    name = feed["name"]
    status = {"region": region, "name": name, "url": feed["url"], "ok": False, "items": 0, "error": ""}
    try:
        raw = parse_feed(fetch(feed["url"]))
    except Exception as e:  # noqa: BLE001 - any failure just marks the feed as down
        status["error"] = f"{type(e).__name__}: {e}"[:200]
        return status, []

    arts = []
    is_google = "news.google.com" in feed["url"]
    for pos, it in enumerate(raw[:MAX_ITEMS_PER_FEED]):
        if it["date"] and (now - it["date"]).total_seconds() > MAX_AGE_HOURS * 3600:
            continue
        title = it["title"]
        summary = it["summary"]
        if is_google:
            # "Headline - Outlet": drop the outlet; the summary is just a list of links.
            title = GOOGLE_SUFFIX_RE.sub("", title)
            summary = ""
        title = TITLE_PREFIX_RE.sub("", title).strip()
        if not title:
            continue
        arts.append(Article(
            source=name, region=region, weight=float(feed.get("weight", 1.0)),
            title=title, link=it["link"], summary=summary[:400],
            published=it["date"], position=pos, group=feed.get("group", name),
        ))
    status["ok"] = True
    status["items"] = len(arts)
    if not raw:
        status["ok"] = False
        status["error"] = "feed parsed but contained no items"
    elif not arts:
        status["error"] = f"no items newer than {MAX_AGE_HOURS}h"
    return status, arts


def load_all(config: dict) -> tuple[list[dict], list[Article]]:
    now = datetime.now(timezone.utc)
    jobs = [(rk, f) for rk, r in config["regions"].items() for f in r["feeds"]]
    statuses, articles = [], []
    with cf.ThreadPoolExecutor(max_workers=24) as pool:
        for status, arts in pool.map(lambda j: load_source(j[0], j[1], now), jobs):
            statuses.append(status)
            articles.extend(arts)
    return statuses, articles


# --------------------------------------------------------------------------- text similarity

STOPWORDS = set("""
a about above after again against all also am an and any are as at be because been before being
below between both but by can could did do does doing down during each few for from further had has
have having he her here hers herself him himself his how i if in into is it its itself just me more
most my myself no nor not now of off on once only or other our ours ourselves out over own same she
should so some such than that the their theirs them themselves then there these they this those
through to too under until up very was we were what when where which while who whom why will with
would you your yours yourself yourselves amid among says said say new news live latest update updates
watch video videos photos photo pictures report reports breaking first last year years day days week
weeks one two three us via get gets got make makes made back may might must per still yet like
according told tells after year's today yesterday tomorrow week's how why what's s t don't won't
can't it's he's she's they're we're
""".split())

TOKEN_RE = re.compile(r"[^\W_]+(?:['’][^\W_]+)?", re.U)


def stem(tok: str) -> str:
    tok = tok.replace("’", "'")
    if tok.endswith("'s"):
        tok = tok[:-2]
    if len(tok) > 4 and tok.endswith("ies"):
        return tok[:-3] + "y"
    if len(tok) > 3 and tok.endswith("s") and not tok.endswith(("ss", "us", "is")):
        return tok[:-1]
    return tok


def tokens(text: str) -> list[str]:
    out = []
    for t in TOKEN_RE.findall(text.lower()):
        if t in STOPWORDS or len(t) < 2 or t.isdigit() and len(t) < 3:
            continue
        t = stem(t)
        if t and t not in STOPWORDS:
            out.append(t)
    return out


def vectorize(articles: list[Article]) -> None:
    """TF-IDF vectors; headline words count double, only the first ~40 summary words are used."""
    raw = []
    for a in articles:
        tf = Counter()
        for t in tokens(a.title):
            tf[t] += 2.0
        for t in tokens(a.summary)[:40]:
            tf[t] += 1.0
        raw.append(tf)
    df = Counter()
    for tf in raw:
        df.update(tf.keys())
    n = len(articles) or 1
    for a, tf in zip(articles, raw):
        vec = {}
        for t, c in tf.items():
            if df[t] < 2:
                continue  # a word nobody else uses can't link two articles
            vec[t] = (1 + math.log(c)) * math.log(n / df[t])
        norm = math.sqrt(sum(v * v for v in vec.values())) or 1.0
        a.vector = {t: v / norm for t, v in vec.items()}


def cosine(a: dict[str, float], b: dict[str, float]) -> float:
    if len(a) > len(b):
        a, b = b, a
    dot = sum(v * b.get(t, 0.0) for t, v in a.items())
    nb = math.sqrt(sum(v * v for v in b.values())) or 1.0
    na = math.sqrt(sum(v * v for v in a.values())) or 1.0
    return dot / (na * nb)


def cluster(articles: list[Article]) -> list[Cluster]:
    """Single pass: each article joins the most similar existing story or starts a new one.

    Articles are visited most-prominent first so clusters are seeded by lead stories.
    An inverted index keeps it from comparing every pair.
    """
    clusters: list[Cluster] = []
    index: dict[str, set[int]] = defaultdict(set)
    order = sorted(articles, key=lambda a: (a.position, -a.weight))
    for art in order:
        if not art.vector:
            continue
        candidates = set()
        for t in art.vector:
            candidates |= index[t]
        best, best_sim = None, SIMILARITY_THRESHOLD
        for ci in candidates:
            c = clusters[ci]
            if any(x.source == art.source for x in c.articles) and len(c.articles) < 2:
                continue
            sim = cosine(art.vector, c.centroid)
            if sim > best_sim:
                best, best_sim = ci, sim
        if best is None:
            clusters.append(Cluster())
            best = len(clusters) - 1
        clusters[best].add(art)
        for t in art.vector:
            index[t].add(best)
    return merge_clusters(clusters)


def merge_clusters(clusters: list[Cluster]) -> list[Cluster]:
    """Second pass: a single pass can split one story in two when outlets phrase it two ways
    ("$83m verdict" vs "Supreme Court to hear appeal"). Merge clusters whose centroids are close,
    largest first, until nothing changes."""
    clusters = sorted(clusters, key=lambda c: -len(c.articles))
    changed = True
    while changed:
        changed = False
        index: dict[str, set[int]] = defaultdict(set)
        for i, c in enumerate(clusters):
            for t in c.centroid:
                index[t].add(i)
        absorbed: set[int] = set()
        for i, c in enumerate(clusters):
            if i in absorbed:
                continue
            candidates = set()
            for t in c.centroid:
                candidates |= index[t]
            for j in sorted(candidates):
                if j <= i or j in absorbed:
                    continue
                if cosine(c.centroid, clusters[j].centroid) >= MERGE_THRESHOLD:
                    for a in clusters[j].articles:
                        c.add(a)
                    absorbed.add(j)
                    changed = True
        clusters = [c for k, c in enumerate(clusters) if k not in absorbed]
    return clusters


# --------------------------------------------------------------------------- ranking

def prominence(a: Article, now: datetime) -> float:
    pos = 1.0 / (1.0 + a.position / 8.0)
    if a.published:
        age_h = max(0.0, (now - a.published).total_seconds() / 3600)
        rec = 0.5 + 0.5 * math.exp(-age_h / 18.0)
    else:
        rec = 0.75
    return a.weight * pos * rec


def region_score(c: Cluster, region: str, now: datetime) -> tuple[float, list[Article]]:
    """Sum, over the region's distinct outlets carrying the story, of each outlet's best placement.

    Returns the score and one article per source (for display), strongest first.
    """
    best: dict[str, Article] = {}
    for a in c.articles:
        if a.region != region:
            continue
        if a.source not in best or prominence(a, now) > prominence(best[a.source], now):
            best[a.source] = a
    arts = sorted(best.values(), key=lambda a: -prominence(a, now))
    per_group: dict[str, float] = {}
    for a in arts:
        per_group[a.group] = max(per_group.get(a.group, 0.0), prominence(a, now))
    return sum(per_group.values()), arts


def headline_for(c: Cluster, arts: list[Article]) -> Article:
    """The article closest to the story's centroid, preferring real outlets over aggregators."""
    pool = [a for a in arts if "Google News" not in a.source] or arts
    return max(pool, key=lambda a: cosine(a.vector, c.centroid) + 0.05 * bool(a.summary))


def rank(config: dict, clusters: list[Cluster]) -> dict:
    now = datetime.now(timezone.utc)
    result = {}
    for rk, region in config["regions"].items():
        scored = []
        for ci, c in enumerate(clusters):
            score, arts = region_score(c, rk, now)
            if len({a.group for a in arts}) >= 2:  # a story only one outlet runs isn't "trending"
                scored.append((score, ci, arts))
        scored.sort(key=lambda x: -x[0])
        if len(scored) < TOP_N:  # thin region: fall back to single-outlet lead stories
            seen = {ci for _, ci, _ in scored}
            extra = []
            for ci, c in enumerate(clusters):
                if ci in seen:
                    continue
                score, arts = region_score(c, rk, now)
                if arts:
                    extra.append((score, ci, arts))
            extra.sort(key=lambda x: -x[0])
            scored += extra[: TOP_N - len(scored)]
        result[rk] = scored[:TOP_N]

    # Which regions each story made the top list in, for the "also trending in" badges.
    placements: dict[int, list[tuple[str, int]]] = defaultdict(list)
    for rk, rows in result.items():
        for i, (_, ci, _) in enumerate(rows):
            placements[ci].append((rk, i + 1))

    out = {}
    for rk, rows in result.items():
        stories = []
        for i, (score, ci, arts) in enumerate(rows):
            c = clusters[ci]
            lead = headline_for(c, arts)
            dates = [a.published for a in c.articles if a.published]
            stories.append({
                "rank": i + 1,
                "title": lead.title,
                "link": lead.link,
                "summary": lead.summary[:280],
                "score": round(score, 2),
                "region_outlets": len(arts),
                "global_outlets": len({a.source for a in c.articles}),
                "first_seen": min(dates).isoformat() if dates else None,
                "sources": [{"name": a.source, "title": a.title, "link": a.link} for a in arts],
                "also": [{"region": r, "rank": n} for r, n in placements[ci] if r != rk],
            })
        out[rk] = {"label": config["regions"][rk]["label"], "stories": stories}
    return out


# --------------------------------------------------------------------------- output

def render(data: dict, path: Path) -> None:
    template = (ROOT / "template.html").read_text(encoding="utf-8")
    payload = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(template.replace("/*__DATA__*/null", payload), encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default=str(ROOT / "feeds.json"))
    ap.add_argument("--out", default=str(ROOT / "site" / "index.html"))
    ap.add_argument("--open", action="store_true", help="open the panel in your browser when done")
    ap.add_argument("--check", action="store_true", help="only report which feeds work")
    args = ap.parse_args()

    config = json.loads(Path(args.config).read_text(encoding="utf-8"))
    t0 = time.time()
    statuses, articles = load_all(config)

    if args.check:
        for s in sorted(statuses, key=lambda s: (s["region"], s["name"])):
            mark = "ok  " if s["ok"] and s["items"] else "FAIL" if not s["ok"] else "old "
            print(f"{mark} {s['region']:8} {s['name']:28} {s['items']:3}  {s['error']}")
        bad = sum(1 for s in statuses if not s["ok"])
        print(f"\n{len(statuses) - bad}/{len(statuses)} feeds OK, {len(articles)} recent articles")
        return 0

    vectorize(articles)
    clusters = cluster(articles)
    regions = rank(config, clusters)
    data = {
        "generated": datetime.now(timezone.utc).isoformat(),
        "regions": regions,
        "feeds": statuses,
        "stats": {
            "articles": len(articles),
            "stories": len(clusters),
            "feeds_ok": sum(1 for s in statuses if s["ok"]),
            "feeds_total": len(statuses),
            "seconds": round(time.time() - t0, 1),
        },
    }
    out = Path(args.out)
    render(data, out)
    (out.parent / "data.json").write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    st = data["stats"]
    print(f"{st['feeds_ok']}/{st['feeds_total']} feeds, {st['articles']} articles, "
          f"{st['stories']} stories, {st['seconds']}s -> {out}")
    if args.open:
        webbrowser.open(out.as_uri())
    return 0


if __name__ == "__main__":
    sys.exit(main())
