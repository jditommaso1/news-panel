# News Panel

A personal dashboard that ranks the top 5 trending stories in six regions:
**United States, Europe, Asia Pacific, Middle East, Africa and Latin America**.

It reads the top-stories RSS feeds of ~70 major outlets, groups articles that cover the same
story, and ranks each region's stories by how widely and how prominently that region's outlets
are running them. A story can (and often does) trend in several regions at once; the panel
shows that with "also #2 Europe"-style badges.

## Run it

Requires Python 3.10+. No third-party packages.

```powershell
python newspanel.py --open
```

This fetches every feed (about 15–30 seconds), writes `site/index.html` plus `site/data.json`,
and opens the panel in your browser. Run it again whenever you want fresh rankings.

Other options:

```powershell
python newspanel.py --check   # test every feed and list the ones that are down
```

## How "trending" is measured

There is no public, free source of article-level readership numbers across outlets, so the
panel uses editorial consensus as the proxy for interest:

1. **Fetch.** Pull each outlet's top-stories feed. Feeds are ordered by editorial priority,
   so an article's position in the feed says how prominently the outlet is playing it.
2. **Group.** Turn each headline + summary into a TF-IDF vector (headline words count
   double) and cluster articles by cosine similarity: a single pass, then a merge pass to join
   clusters that the first pass split because outlets phrased the story differently.
3. **Score per region.** For each story, add up one score per distinct outlet in that region
   that carries it. Each outlet's score is its best placement (higher in the feed = more),
   decayed by age and multiplied by the feed's `weight`. A story needs at least two outlets in a
   region to count as trending there.
4. **Show the top 5.** The headline shown is the article most representative of the cluster;
   "Coverage" lists every outlet's version with links.

Google News regional editions are included with a higher weight because their top stories
already reflect interest across many outlets. All Google News editions in a region share the
`group` "Google News", so together they count as one outlet.

Tuning knobs live at the top of `newspanel.py`: `SIMILARITY_THRESHOLD`, `MERGE_THRESHOLD`,
`MAX_AGE_HOURS`, `MAX_ITEMS_PER_FEED`, `TOP_N`.

## Sources

Edit `feeds.json` to add, remove or reweight outlets. Each feed is
`{"name": ..., "url": ..., "weight": 1.0, "group": ...}`; only `name` and `url` are required.

Regions mix local outlets with international outlets' regional desks (e.g. BBC Africa,
Guardian Americas), so a region's ranking means stories trending in *or about* that region.

## Known limitations

- **English only.** Stories are matched by shared words, which doesn't work across
  languages, so Spanish/Portuguese, Arabic, etc. outlets aren't included yet. Latin America
  coverage is the thinnest as a result.
- **Heuristic clustering.** Occasionally two related but distinct stories land in one group
  (or one story splits in two). The thresholds above trade those errors off against each other.
- Feeds move and break. Run `--check` if a region looks thin.

## Ideas

- Schedule it (Windows Task Scheduler, or a GitHub Action that publishes to GitHub Pages).
- Translate non-English headlines before clustering to add native-language outlets.
- Track rank history to show stories rising or falling.
