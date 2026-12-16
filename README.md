# News Panel

A personal dashboard showing the **top 5 trending stories in each of the world's 40 largest
economies** (by nominal GDP, IMF 2026 estimates), from the United States down to Romania.

It reads the top-stories RSS feeds of about 230 major national outlets, in each country's own
language, plus each country's Google News edition. Articles about the same story are grouped
together, and each country's stories are ranked by how widely and how prominently its own outlets
are running them. Headlines are machine-translated into English, and a story that's in several
countries' top 5 gets "also top 5 in DE #2"-style links.

## Run it

Requires Python 3.10+. No third-party packages.

```powershell
python newspanel.py --open
```

This fetches every feed, ranks, translates and writes `site/index.html` plus `site/data.json`,
then opens the panel in your browser. A run takes 1–2 minutes (translations are cached in
`cache/`, so repeat runs are faster). Run it again whenever you want fresh rankings.

Other options:

```powershell
python newspanel.py --check          # test every feed and list the ones that are down
python newspanel.py --no-translate   # skip translation; headlines stay in their own language
```

In the panel: filter by country or headline text, jump to a country with the code bar, tick
"Show original-language headlines" to see the untranslated text, and open "Coverage" to see
every outlet's version of a story.

## Automatic daily update

A GitHub Actions workflow (`.github/workflows/update.yml`) rebuilds the panel every morning and
publishes it to GitHub Pages at <https://jditommaso1.github.io/news-panel/>. It starts at
8:45 AM Eastern so the new panel is up by about 9 AM, year-round (it switches between its EDT and
EST triggers automatically). The translation cache is kept between runs.

To refresh it right away: on GitHub, open **Actions → Update news panel → Run workflow**, or

```powershell
gh workflow run update.yml
```

GitHub pauses scheduled workflows in a repository with no activity for 60 days; re-enable it on
the Actions tab if that happens.

## How "trending" is measured

There is no public, free source of article-level readership numbers across outlets, so the
panel uses editorial consensus as the proxy for interest:

1. **Fetch.** Pull each outlet's top-stories feed. Feeds are ordered by editorial priority,
   so an article's position says how prominently the outlet is playing it. Google News items
   also list the other outlets covering the story; that count is used as a small boost.
2. **Group, per country.** Turn each headline + summary into a TF-IDF vector (headline words
   count double) and cluster by cosine similarity: a single pass, then a merge pass to join
   clusters split by different phrasing. Chinese, Japanese, Korean and Thai, which don't put
   spaces between words, are compared by overlapping character pairs with slightly stricter
   thresholds; other languages by word beginnings.
3. **Score.** Add up one score per distinct outlet carrying the story: its best placement
   (higher in the feed = more), decayed by age and scaled by the feed's `weight`. The same
   article syndicated to two outlets counts once. A story needs at least two outlets to count
   as trending unless a country has too few.
4. **Translate and merge.** The top 8 candidates per country are translated (Google Translate's
   free web endpoint). In multilingual countries (Belgium, Switzerland, Canada) the same story
   in two languages forms two clusters; candidates that match in English are merged. The top 5
   remain.
5. **Link across countries.** Two countries' stories are linked when their English text is
   similar *and* they share specific names (two names, or one rare one), so generic overlaps
   like "Supreme Court" or "budget" don't count.

Tuning knobs live at the top of `newspanel.py`: `THRESHOLDS`, `LINK_THRESHOLD`,
`LINK_RARE_COUNTRIES`, `MAX_AGE_HOURS`, `MAX_ITEMS_PER_FEED`, `TOP_N`, `TOP_CANDIDATES`.

## Sources

Edit `countries.json` to add, remove or reweight outlets. Each country has a `code`, `name`,
`gdp_rank`, main `lang` and a list of feeds:
`{"name": ..., "url": ..., "lang": ..., "weight": 1.0, "group": ...}`; only `name` and `url`
are required. Feeds sharing a `group` count as one outlet (e.g. two feeds from the same
publisher). Google News editions get weight 1.5.

## Known limitations

- **Machine translation.** Headlines are translated by an unofficial, keyless Google Translate
  endpoint. It could change or rate-limit at any time; if it fails, headlines show in their
  original language and the run prints a warning.
- **Heuristic matching.** Occasionally two related but distinct stories land in one group, one
  story splits in two, or a cross-country link is wrong or missed.
- **Coverage varies by country.** Some countries' biggest outlets have no working public feed
  (several Saudi, Bangladeshi and Turkish ones block or time out), so a few countries run on
  5 feeds while others have 10+. China's list mixes state media with Chinese-language services
  of foreign outlets (BBC, DW, NYT, RFI), and Google News has no Denmark edition.
- **GDP list.** Ranks come from the IMF 2026 column of Wikipedia's nominal-GDP list; ranks
  34–40 (Malaysia–Romania) were not double-checked against the IMF database.
- Feeds move and break. Run `--check` if a country looks thin.

## Ideas

- A "global" strip of stories trending in the most countries.
- Track rank history to show stories rising or falling.
