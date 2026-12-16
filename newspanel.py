"""News Panel: the top trending stories in each of the world's 40 largest economies.

How it works
  1. Fetch the top-stories RSS feeds of every country's major outlets (countries.json), in the
     country's own language(s), plus its Google News edition.
  2. Within each country, group articles about the same story together (TF-IDF similarity of
     headline + summary; character bigrams for Chinese, Japanese, Korean and Thai).
  3. Score every story by how many of the country's outlets carry it, how prominently (position
     in the feed) and how recently. Many outlets leading with the same story is the proxy for
     "generating the most interest".
  4. Translate the top stories into English and link the same story across countries.
  5. Write a static HTML panel.

Usage
  python newspanel.py                  # build site/index.html
  python newspanel.py --open           # build, then open it in your browser
  python newspanel.py --check          # only test every feed and report which ones work
  python newspanel.py --no-translate   # skip translation (headlines stay in their own language)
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
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) NewsPanel/0.2 (personal RSS reader)"
FETCH_TIMEOUT = 20
HOST_SPACING = {"news.google.com": 1.0, "translate.googleapis.com": 0.3}  # seconds between requests
MAX_AGE_HOURS = 48          # ignore articles older than this
MAX_ITEMS_PER_FEED = 40     # feeds are ordered by editorial priority; the tail adds noise
# Cosine similarity needed to join an existing story cluster, and to merge two clusters afterwards.
# Languages written without spaces are compared by character pairs, which match more loosely.
THRESHOLDS = {"default": (0.35, 0.50), "nospace": (0.40, 0.55)}
NOSPACE_LANGS = {"zh", "ja", "ko", "th"}
LINK_THRESHOLD = 0.35       # similarity of translated text needed to call two stories the same...
LINK_RARE_COUNTRIES = 3     # ...plus 2 shared names, or 1 name found in at most this many countries
TOP_N = 5
TOP_CANDIDATES = 8          # ranked per country before merging language-split duplicates
TRANSLATION_CACHE = ROOT / "cache" / "translations.json"
TRANSLATION_CACHE_DAYS = 7


# --------------------------------------------------------------------------- data types

@dataclass
class Article:
    source: str
    country: str
    lang: str
    weight: float
    title: str
    link: str
    summary: str                       # shown to the reader
    published: datetime | None
    position: int                      # 0 = top of the feed
    group: str                         # feeds in one group count as a single outlet
    match_text: str = ""               # extra text used only for grouping (Google News related headlines)
    breadth: int = 1                   # outlets Google News lists for this story (1 for ordinary feeds)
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


def _host(url: str) -> str:
    return urllib.parse.urlsplit(url).hostname or ""


def _host_lock(url: str) -> threading.Lock:
    with _host_locks_guard:
        return _host_locks[_host(url)]


def fetch(url: str, data: bytes | None = None, headers: dict | None = None) -> bytes:
    """GET (or POST, with data) a URL. Requests to the same host run one at a time and, for hosts
    in HOST_SPACING, spaced out, so services we call many times don't rate-limit us."""
    req = urllib.request.Request(url, data=data, headers={
        "User-Agent": USER_AGENT,
        "Accept": "application/rss+xml, application/atom+xml, application/xml;q=0.9, text/xml;q=0.8, */*;q=0.5",
        **(headers or {}),
    })
    with _host_lock(url):
        for attempt in range(3):
            try:
                with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT) as resp:
                    body = resp.read()
                time.sleep(HOST_SPACING.get(_host(url), 0))
                return body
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
    """Parse RSS 2.0, RSS 1.0 (RDF) or Atom into a list of {title, link, summary, raw, date}."""
    try:
        root = ET.fromstring(data)
    except ET.ParseError:
        return parse_feed_loose(decode(data))
    items = []
    for el in root.iter():
        if local(el.tag) not in ("item", "entry"):
            continue
        rec = {"title": "", "link": "", "summary": "", "raw": "", "date": None}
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
            elif name in ("description", "summary", "encoded", "content") and not rec["summary"]:
                rec["raw"] = text
                rec["summary"] = clean_text(text)
            elif name in ("pubdate", "published", "date", "updated") and not rec["date"]:
                rec["date"] = parse_date(text)
        if rec["title"]:
            items.append(rec)
    return items


ITEM_RE = re.compile(r"<(item|entry)\b.*?</\1>", re.S | re.I)
XML_ENCODING_RE = re.compile(rb"""^\s*<\?xml[^>]*encoding=["']([\w.-]+)["']""")


def decode(data: bytes) -> str:
    """Bytes of a malformed feed to text: its declared encoding, else UTF-8, else Windows-1252."""
    m = XML_ENCODING_RE.match(data)
    for enc in ([m.group(1).decode()] if m else []) + ["utf-8"]:
        try:
            return data.decode(enc)
        except (LookupError, UnicodeDecodeError):
            pass
    return data.decode("cp1252", errors="replace")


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
        raw = _field(block, "description", "summary", "content:encoded")
        if title:
            items.append({
                "title": title,
                "link": html.unescape(link.strip()),
                "summary": clean_text(raw),
                "raw": raw,
                "date": parse_date(_field(block, "pubDate", "published", "dc:date", "updated")),
            })
    return items


GOOGLE_SUFFIX_RE = re.compile(r"\s+[-–|]\s+[^-–|]{2,60}$")
GOOGLE_RELATED_RE = re.compile(r"<a [^>]*>(.*?)</a>(?:&nbsp;|\s)*<font[^>]*>(.*?)</font>", re.S)
# Leading emoji / "VIDEO:" / "LIVE:" style labels that outlets prepend to headlines.
TITLE_PREFIX_RE = re.compile(
    r"^(?:[^\w\s'\"‘“«„「『(\[$£€]+\s*|(?:video|watch|live|breaking|exclusive|opinion|analysis|explainer|photos?|listen)\s*[:|–-]\s*)+",
    re.I | re.U,
)


def load_source(country: dict, feed: dict, now: datetime) -> tuple[dict, list[Article]]:
    name = feed["name"]
    status = {"country": country["code"], "name": name, "url": feed["url"], "ok": False, "items": 0, "error": ""}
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
        title, summary, match_text, breadth = it["title"], it["summary"], "", 1
        if is_google:
            # "Headline - Outlet", and the description is a list of related headlines with their
            # outlets: use those for grouping and as a measure of how widely it's covered.
            title = GOOGLE_SUFFIX_RE.sub("", title)
            related = [(clean_text(t), clean_text(s)) for t, s in GOOGLE_RELATED_RE.findall(html.unescape(it["raw"]))]
            match_text = " ".join(t for t, _ in related[1:])
            breadth = max(1, len({s for _, s in related}))
            summary = ""
        title = TITLE_PREFIX_RE.sub("", title).strip()
        if not title:
            continue
        arts.append(Article(
            source=name, country=country["code"], lang=feed.get("lang", country["lang"]),
            weight=float(feed.get("weight", 1.0)), title=title, link=it["link"],
            summary=summary[:400], published=it["date"], position=pos,
            group=feed.get("group", name), match_text=match_text, breadth=breadth,
        ))
    status["ok"] = bool(raw)
    status["items"] = len(arts)
    if not raw:
        status["error"] = "feed parsed but contained no items"
    elif not arts:
        status["error"] = f"no items newer than {MAX_AGE_HOURS}h"
    return status, arts


def load_all(config: dict) -> tuple[list[dict], list[Article]]:
    """Fetch every feed. Feeds on a host we call many times (Google News) run in sequence on one
    worker so they don't tie up the pool while they wait their turn."""
    now = datetime.now(timezone.utc)
    by_host: dict[str, list] = defaultdict(list)
    for c in config["countries"]:
        for f in c["feeds"]:
            by_host[_host(f["url"])].append((c, f))
    tasks = []
    for jobs in by_host.values():
        if len(jobs) > 3:
            tasks.append(jobs)
        else:
            tasks.extend([j] for j in jobs)

    def run(task):
        return [load_source(c, f, now) for c, f in task]

    statuses, articles = [], []
    with cf.ThreadPoolExecutor(max_workers=32) as pool:
        for results in pool.map(run, tasks):
            for status, arts in results:
                statuses.append(status)
                articles.extend(arts)
    return statuses, articles


# --------------------------------------------------------------------------- text similarity

STOPWORDS = {
    "en": """a about above after again against all also am an and any are as at be because been before
        being below between both but by can could did do does doing down during each few for from further
        had has have having he her here hers him his how i if in into is it its itself just me more most my
        no nor not now of off on once only or other our out over own same she should so some such than that
        the their them then there these they this those through to too under until up very was we were what
        when where which while who whom why will with would you your amid among says said say new news live
        latest update updates watch video videos photos photo report reports breaking first last year years
        day days week weeks one two three us via get gets got make makes made back may might must per still
        yet like according told tells today yesterday tomorrow s t""",
    "de": """der die das den dem des ein eine einen einem einer eines und oder aber in im ins an am auf aus
        bei mit nach von vom zu zum zur für über unter vor hinter neben zwischen durch gegen ohne um ist sind
        war waren wird werden wurde wurden hat haben hatte nicht kein keine auch noch nur schon so wie als wenn
        dass ob er sie es wir ihr ich du sich sein seine ihre was wer wo neue neuer neues mehr jetzt live
        ticker news""",
    "fr": """le la les l un une des du de d et ou mais en au aux dans sur sous par pour avec sans chez entre
        vers est sont été être a ont avait il elle ils elles on nous vous je ce cette ces qui que qu ne pas
        plus se sa son ses leur leurs y après avant direct""",
    "es": """el la los las lo un una unos unas y o pero en al del de por para con sin sobre entre hacia
        desde es son fue ser ha han había se su sus que qué quien no más como ya le les este esta estos
        estas tras ante""",
    "pt": """o a os as um uma uns umas e ou mas em no na nos nas ao aos do da dos das de por para com sem
        sobre entre é são foi ser tem têm se seu sua seus suas que não mais como já ele ela eles elas""",
    "it": """il lo la i gli le un uno una e o ma in nel nella nei negli nelle al allo alla ai agli alle del
        dello della dei degli delle di da dal dalla per con su sul sulla tra fra è sono era essere ha hanno
        si suo sua suoi che non più come anche ecco""",
    "nl": """de het een en of maar in op aan bij met van voor naar om uit over door tegen is zijn was waren
        wordt worden werd heeft hebben had niet geen ook nog al dat die dit deze er hij zij ze we wij ik je
        zich als wat wie""",
    "sv": "och i på av för med till som är var har det den de en ett att om inte men från efter vid nu",
    "no": "og i på av for med til som er var har det den de en et å om ikke men fra etter ved nå",
    "da": "og i på af for med til som er var har det den de en et at om ikke men fra efter ved nu",
    "pl": "i w na z do o że się nie jest są to od po za dla przez jak ale czy już oraz przy",
    "ro": "și în la cu de din pe pentru că este sunt a fost un o al ale nu mai se care",
    "tr": "ve ile bir bu da de için olarak olan gibi daha çok en ne mi ama veya",
    "id": "dan di ke dari yang untuk dengan pada ini itu adalah akan tidak dalam oleh juga",
    "ru": "и в во не на с со по к о об от до за из у же что это как а но или для при его ее их",
}
STOPWORDS = {lang: set(words.split()) for lang, words in STOPWORDS.items()}

# Scripts written without spaces between words: index them as overlapping character pairs.
NOSPACE_RE = re.compile(r"[぀-ヿ㐀-䶿一-鿿豈-﫿가-힯฀-๿]+")
TOKEN_RE = re.compile(r"[^\W_]+(?:['’][^\W_]+)?", re.U)


def stem(tok: str, lang: str) -> str:
    if lang == "en":
        tok = tok.replace("’", "'")
        if tok.endswith("'s"):
            tok = tok[:-2]
        if len(tok) > 4 and tok.endswith("ies"):
            return tok[:-3] + "y"
        if len(tok) > 3 and tok.endswith("s") and not tok.endswith(("ss", "us", "is")):
            return tok[:-1]
        return tok
    if lang == "ar" and tok.startswith("ال") and len(tok) > 4:
        tok = tok[2:]
    # Crude but effective for inflected languages: compare word beginnings.
    return tok[:6]


def tokens(text: str, lang: str) -> list[str]:
    text = text.lower()
    out = []
    for run in NOSPACE_RE.findall(text):
        out.extend(run[i:i + 2] for i in range(len(run) - 1)) if len(run) > 1 else out.append(run)
    stop = STOPWORDS.get(lang, set()) | STOPWORDS["en"]
    for t in TOKEN_RE.findall(NOSPACE_RE.sub(" ", text)):
        if t in stop or len(t) < 2 or (t.isdigit() and len(t) < 3):
            continue
        out.append(stem(t, lang))
    return out


def tfidf(docs: list[Counter]) -> list[dict[str, float]]:
    df = Counter()
    for tf in docs:
        df.update(tf.keys())
    n = len(docs) or 1
    vecs = []
    for tf in docs:
        vec = {t: (1 + math.log(c)) * math.log(n / df[t]) for t, c in tf.items() if df[t] >= 2}
        norm = math.sqrt(sum(v * v for v in vec.values())) or 1.0
        vecs.append({t: v / norm for t, v in vec.items()})
    return vecs


def vectorize(articles: list[Article]) -> None:
    """TF-IDF vectors; headline words count double, only the first ~40 summary words are used."""
    docs = []
    for a in articles:
        tf = Counter()
        for t in tokens(a.title, a.lang):
            tf[t] += 2.0
        for t in tokens(a.summary or a.match_text, a.lang)[:40]:
            tf[t] += 1.0
        docs.append(tf)
    for a, vec in zip(articles, tfidf(docs)):
        a.vector = vec


def cosine(a: dict[str, float], b: dict[str, float]) -> float:
    if len(a) > len(b):
        a, b = b, a
    dot = sum(v * b.get(t, 0.0) for t, v in a.items())
    nb = math.sqrt(sum(v * v for v in b.values())) or 1.0
    na = math.sqrt(sum(v * v for v in a.values())) or 1.0
    return dot / (na * nb)


def cluster(articles: list[Article], join_t: float, merge_t: float) -> list[Cluster]:
    """Single pass: each article joins the most similar existing story or starts a new one.

    Articles are visited most-prominent first so clusters are seeded by lead stories.
    An inverted index keeps it from comparing every pair.
    """
    clusters: list[Cluster] = []
    index: dict[str, set[int]] = defaultdict(set)
    for art in sorted(articles, key=lambda a: (a.position, -a.weight)):
        if not art.vector:
            continue
        candidates = set()
        for t in art.vector:
            candidates |= index[t]
        best, best_sim = None, join_t
        for ci in candidates:
            sim = cosine(art.vector, clusters[ci].centroid)
            if sim > best_sim:
                best, best_sim = ci, sim
        if best is None:
            clusters.append(Cluster())
            best = len(clusters) - 1
        clusters[best].add(art)
        for t in art.vector:
            index[t].add(best)
    return merge_clusters(clusters, merge_t)


def merge_clusters(clusters: list[Cluster], merge_t: float) -> list[Cluster]:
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
                if cosine(c.centroid, clusters[j].centroid) >= merge_t:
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
    spread = 1.0 + 0.1 * (min(a.breadth, 6) - 1)
    return a.weight * pos * rec * spread


def score(c: Cluster, now: datetime) -> tuple[float, list[Article]]:
    """Sum, over the distinct outlets carrying the story, of each outlet's best placement.
    Returns the score and one article per source (for display), strongest first."""
    best: dict[str, Article] = {}
    for a in c.articles:
        if a.source not in best or prominence(a, now) > prominence(best[a.source], now):
            best[a.source] = a
    arts = sorted(best.values(), key=lambda a: -prominence(a, now))
    per_group: dict[str, float] = {}
    title_owner: dict[str, str] = {}
    for a in arts:
        group = a.group
        if group != "Google News":
            # The same article syndicated to two outlets (identical headline) counts once.
            group = title_owner.setdefault(re.sub(r"\W+", "", a.title.lower()), group)
        per_group[group] = max(per_group.get(group, 0.0), prominence(a, now))
    return sum(per_group.values()), arts


def headline_for(c: Cluster, arts: list[Article]) -> Article:
    """The article closest to the story's centroid, preferring real outlets over aggregators."""
    pool = [a for a in arts if a.group != "Google News"] or arts
    return max(pool, key=lambda a: cosine(a.vector, c.centroid) + 0.05 * bool(a.summary))


def top_stories(articles: list[Article], lang: str, now: datetime) -> list[tuple[float, Cluster, list[Article]]]:
    """Cluster one country's articles and return its TOP_CANDIDATES stories."""
    vectorize(articles)
    join_t, merge_t = THRESHOLDS["nospace" if lang in NOSPACE_LANGS else "default"]
    scored = []
    for c in cluster(articles, join_t, merge_t):
        s, arts = score(c, now)
        groups = {a.group for a in arts}
        titles = {re.sub(r"\W+", "", a.title.lower()) for a in arts if a.group != "Google News"}
        distinct = min(len(groups), len(titles) + ("Google News" in groups))
        scored.append((s, c, arts, distinct))
    # A story only one outlet runs isn't "trending"; fall back to those only if a country is thin.
    multi = sorted((x for x in scored if x[3] >= 2), key=lambda x: -x[0])
    single = sorted((x for x in scored if x[3] < 2), key=lambda x: -x[0])
    return [(s, c, arts) for s, c, arts, _ in (multi + single)[:TOP_CANDIDATES]]


# --------------------------------------------------------------------------- translation

GOOGLE_LANG = {"he": "iw", "no": "no", "zh": "zh-CN"}


class Translator:
    """Translates headlines to English with Google Translate's free web endpoint, batching one
    language at a time and caching results on disk so repeat runs only translate what's new."""

    URL = "https://translate.googleapis.com/translate_a/single?client=gtx&sl={sl}&tl=en&dt=t"
    BATCH_CHARS = 1800

    def __init__(self, path: Path = TRANSLATION_CACHE):
        self.path = path
        self.today = datetime.now(timezone.utc).date().isoformat()
        try:
            self.cache: dict[str, list[str]] = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.cache = {}
        self.failures = 0

    def translate(self, wanted: dict[str, set[str]]) -> dict[str, str]:
        """wanted: {lang: {texts}} -> {text: english}. Texts that fail to translate are left out."""
        out = {}
        for lang, texts in wanted.items():
            todo = []
            for t in texts:
                hit = self.cache.get(f"{lang}\t{t}")
                if hit:
                    hit[1] = self.today
                    out[t] = hit[0]
                else:
                    todo.append(t)
            for batch in self._batches(sorted(todo)):
                for src, en in zip(batch, self._call(lang, batch)):
                    if en:
                        out[src] = en
                        self.cache[f"{lang}\t{src}"] = [en, self.today]
        return out

    def _batches(self, texts: list[str]):
        batch, size = [], 0
        for t in texts:
            if batch and size + len(t) > self.BATCH_CHARS:
                yield batch
                batch, size = [], 0
            batch.append(t)
            size += len(t) + 1
        if batch:
            yield batch

    def _call(self, lang: str, batch: list[str]) -> list[str]:
        sl = GOOGLE_LANG.get(lang, lang)
        body = urllib.parse.urlencode({"q": "\n".join(batch)}).encode()
        try:
            data = json.loads(fetch(self.URL.format(sl=sl), data=body,
                                    headers={"Content-Type": "application/x-www-form-urlencoded;charset=UTF-8"}))
            lines = "".join(seg[0] for seg in data[0] if seg and seg[0]).split("\n")
        except Exception:  # noqa: BLE001 - translation is best-effort
            self.failures += 1
            return [""] * len(batch)
        if len(lines) != len(batch):  # alignment lost; retry one at a time
            if len(batch) == 1:
                return [" ".join(lines).strip()]
            return [self._call(lang, [t])[0] for t in batch]
        return [l.strip() for l in lines]

    def save(self) -> None:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=TRANSLATION_CACHE_DAYS)).date().isoformat()
        self.cache = {k: v for k, v in self.cache.items() if v[1] >= cutoff}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self.cache, ensure_ascii=False), encoding="utf-8")


# --------------------------------------------------------------------------- assembling the panel

def story_record(s: float, c: Cluster, arts: list[Article]) -> dict:
    lead = headline_for(c, arts)
    dates = [a.published for a in c.articles if a.published]
    return {
        "rank": 0,
        "title": lead.title,
        "lang": lead.lang,
        "link": lead.link,
        "summary": lead.summary[:280],
        "score": round(s, 2),
        "outlets": len(arts),
        "first_seen": min(dates).isoformat() if dates else None,
        "sources": [{"name": a.source, "title": a.title, "lang": a.lang, "link": a.link} for a in arts],
        "also": [],
        "_cluster": c,
    }


def translate_stories(countries: list[dict], translator: Translator | None) -> dict[str, str]:
    """Translate every non-English headline, summary and source title. Returns {original: english}."""
    if translator is None:
        return {}
    wanted: dict[str, set[str]] = defaultdict(set)
    for c in countries:
        for st in c["stories"]:
            if st["lang"] != "en":
                wanted[st["lang"]].add(st["title"])
                if st["summary"]:
                    wanted[st["lang"]].add(st["summary"])
            for src in st["sources"]:
                if src["lang"] != "en":
                    wanted[src["lang"]].add(src["title"])
    return translator.translate(wanted)


def apply_translations(st: dict, done: dict[str, str]) -> None:
    if st["lang"] != "en":
        st["title_en"] = done.get(st["title"], "")
        st["summary_en"] = done.get(st["summary"], "") if st["summary"] else ""
    for src in st["sources"]:
        if src["lang"] != "en":
            src["title_en"] = done.get(src["title"], "")


# Capitalised words that name institutions, places in general or dates rather than a particular
# story, so sharing them doesn't make two stories the same.
GENERIC_NAMES = set("""
court supreme constitutional high federal national state states parliament senate congress assembly
council government ministry minister president prime chief house committee commission party police
army military navy department office agency union bank central city province region republic
north south east west middle western eastern northern southern new live update video watch breaking
exclusive mr mrs ms dr st monday tuesday wednesday thursday friday saturday sunday january february
march april may june july august september october november december today
eu european un lotto lottery draw result jackpot weather
""".split())
NAME_RE = re.compile(r"[\w'’.-]+", re.U)


def names(text: str) -> set[str]:
    """Proper-noun-ish words in English text: capitalised words not at the start of a headline
    (plus all-caps acronyms anywhere), stemmed and minus generic institution/date words."""
    out = set()
    for headline in text.split("\n"):
        words = NAME_RE.findall(headline)
        for i, w in enumerate(words):
            w = w.strip("'’.-")
            if len(w) < 2 or not w[0].isupper():
                continue
            if i == 0 and not (w.isupper() and len(w) <= 5):
                continue
            k = stem(w.lower(), "en")
            if k not in GENERIC_NAMES and k not in STOPWORDS["en"]:
                out.add(k)
    return out


def english_text(st: dict) -> str:
    parts = [st.get("title_en") or st["title"]]
    parts += [s.get("title_en") or s["title"] for s in st["sources"]]
    return "\n".join(parts)


class StoryMatcher:
    """Decides whether two stories (possibly from different languages/countries) are the same,
    using their English text: overall word similarity plus shared names."""

    def __init__(self, stories: list[tuple[str, dict]]):
        self.ids = {id(st): i for i, (_, st) in enumerate(stories)}
        texts = [english_text(st) for _, st in stories]
        self.vecs = tfidf([Counter(tokens(t, "en")) for t in texts])
        self.names = [names(t) for t in texts]
        spread: dict[str, set[str]] = defaultdict(set)
        for (code, _), ns in zip(stories, self.names):
            for n in ns:
                spread[n].add(code)
        self.spread = {n: len(cs) for n, cs in spread.items()}

    def similarity(self, a: dict, b: dict) -> float:
        return cosine(self.vecs[self.ids[id(a)]], self.vecs[self.ids[id(b)]])

    def same(self, a: dict, b: dict) -> bool:
        if self.similarity(a, b) < LINK_THRESHOLD:
            return False
        shared = self.names[self.ids[id(a)]] & self.names[self.ids[id(b)]]
        return len(shared) >= 2 or any(self.spread[n] <= LINK_RARE_COUNTRIES for n in shared)


def merge_language_splits(country: dict, now: datetime, done: dict[str, str]) -> None:
    """In multilingual countries (Belgium, Switzerland, Canada...) outlets in different languages
    form separate clusters for one story. Merge candidates that match in English, rescore, and
    keep the TOP_N."""
    stories = country["stories"]
    matcher = StoryMatcher([(country["code"], st) for st in stories])
    merged: list[dict] = []
    for st in stories:  # strongest first
        for keep in merged:
            langs_differ = {s["lang"] for s in st["sources"]} != {s["lang"] for s in keep["sources"]}
            if matcher.same(keep, st) and (langs_differ or matcher.similarity(keep, st) >= 0.5):
                keep.setdefault("_absorbed", []).append(st["_cluster"])
                break
        else:
            merged.append(st)
    final = []
    for st in merged:
        if "_absorbed" in st:
            c = Cluster()
            for cl in [st["_cluster"], *st["_absorbed"]]:
                for a in cl.articles:
                    c.add(a)
            s, arts = score(c, now)
            st = story_record(s, c, arts)
            apply_translations(st, done)
        final.append(st)
    final.sort(key=lambda st: (-(st["outlets"] >= 2), -st["score"]))
    country["stories"] = final[:TOP_N]
    for i, st in enumerate(country["stories"]):
        st["rank"] = i + 1


def link_across_countries(countries: list[dict]) -> None:
    """Mark stories that are in several countries' top lists."""
    stories = [(c["code"], st) for c in countries for st in c["stories"]]
    matcher = StoryMatcher(stories)
    for i, (ci, si) in enumerate(stories):
        for cj, sj in stories[i + 1:]:
            if ci != cj and matcher.same(si, sj):
                si["also"].append({"country": cj, "rank": sj["rank"]})
                sj["also"].append({"country": ci, "rank": si["rank"]})
    order = {c["code"]: c["gdp_rank"] for c in countries}
    for _, st in stories:
        seen, also = set(), []
        for a in sorted(st["also"], key=lambda a: (order[a["country"]], a["rank"])):
            if a["country"] not in seen:  # keep a country's best match only
                seen.add(a["country"])
                also.append(a)
        st["also"] = also


# --------------------------------------------------------------------------- output

def render(data: dict, path: Path) -> None:
    template = (ROOT / "template.html").read_text(encoding="utf-8")
    payload = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(template.replace("/*__DATA__*/null", payload), encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default=str(ROOT / "countries.json"))
    ap.add_argument("--out", default=str(ROOT / "site" / "index.html"))
    ap.add_argument("--open", action="store_true", help="open the panel in your browser when done")
    ap.add_argument("--check", action="store_true", help="only report which feeds work")
    ap.add_argument("--no-translate", action="store_true", help="leave headlines in their own language")
    args = ap.parse_args()

    config = json.loads(Path(args.config).read_text(encoding="utf-8"))
    t0 = time.time()
    statuses, articles = load_all(config)

    if args.check:
        order = {c["code"]: c["gdp_rank"] for c in config["countries"]}
        for s in sorted(statuses, key=lambda s: (order[s["country"]], s["name"])):
            mark = "ok  " if s["items"] else "FAIL" if not s["ok"] else "old "
            print(f"{mark} {s['country']}  {s['name']:30} {s['items']:3}  {s['error']}")
        bad = sum(1 for s in statuses if not s["items"])
        print(f"\n{len(statuses) - bad}/{len(statuses)} feeds OK, {len(articles)} recent articles")
        return 0

    now = datetime.now(timezone.utc)
    by_country: dict[str, list[Article]] = defaultdict(list)
    for a in articles:
        by_country[a.country].append(a)
    countries = []
    for c in config["countries"]:
        top = top_stories(by_country.get(c["code"], []), c["lang"], now)
        countries.append({
            "code": c["code"], "name": c["name"], "gdp_rank": c["gdp_rank"], "lang": c["lang"],
            "stories": [story_record(s, cl, arts) for s, cl, arts in top],
        })
    t_rank = time.time()

    translator = None if args.no_translate else Translator()
    done = translate_stories(countries, translator)
    for c in countries:
        for st in c["stories"]:
            apply_translations(st, done)
        merge_language_splits(c, now, done)
    if translator:
        translator.save()
        if translator.failures:
            print(f"warning: {translator.failures} translation request(s) failed; those headlines stay untranslated")
    translated = sum(1 for c in countries for st in c["stories"] if st.get("title_en"))
    link_across_countries(countries)
    for c in countries:
        for st in c["stories"]:
            st.pop("_cluster", None)
            st.pop("_absorbed", None)

    data = {
        "generated": datetime.now(timezone.utc).isoformat(),
        "countries": countries,
        "feeds": statuses,
        "stats": {
            "articles": len(articles),
            "feeds_ok": sum(1 for s in statuses if s["items"]),
            "feeds_total": len(statuses),
            "translated": translated,
            "seconds": round(time.time() - t0, 1),
        },
    }
    out = Path(args.out)
    render(data, out)
    (out.parent / "data.json").write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    st = data["stats"]
    print(f"{st['feeds_ok']}/{st['feeds_total']} feeds, {st['articles']} articles, {len(countries)} countries, "
          f"{translated} headlines translated, {st['seconds']}s (fetch+rank {t_rank - t0:.0f}s) -> {out}")
    if args.open:
        webbrowser.open(out.as_uri())
    return 0


if __name__ == "__main__":
    sys.exit(main())
