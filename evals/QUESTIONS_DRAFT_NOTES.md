# Question set draft: working notes (delete before merge)

36 questions in `evals/questions.json`; recording plan in `evals/recording_plan.json` (63 calls).
Fixtures recorded 2026-11-21. Evidence was gathered only from the repository: fixture files, the
tools run in process over those fixtures (throwaway harness outside the repo; it serves each
fixture by URL, synthesises `/texto/bloque/X` from the `texto_full_*` files and fakes `/metadatos`
for laws that have none), `docs/api-notes.md`.

## Per category

| Category | n | Rests on |
|---|---|---|
| resolve | 5 | RD 1624/1992 id (index/block fixtures); LO 15/1999 -> LO 3/2018 (initial note + search fixture); Ley 30/1992 -> Ley 39/2015 (initial note); Ley 30/2007 repeal date (metadata); Ley 17/2017 Cataluña `DOGC-f-2017-90436` (metadata) |
| read | 6 | Ley 40/2015 art 46 bis and 48.8; LOPD art 40; RD 1624/1992 art 1 (`a1-2`, ambiguous with `a1`); Código Civil Libro II rubric and art 17 |
| history | 5 | Ley 40/2015 art 48 and 50; Código Civil art 17; LOPD art 40; RD 1624/1992 art 1 (trap) |
| amendments | 5 | `analisis_*` fixtures: Ley 11/2002, Ley 19/2003, Ley 40/2015, Constitución, Ley 14/2011 |
| citation | 5 | Ley 40/2015 art 46 bis and 48; Constitución art 170; Ley 30/1992 art 1; LOPD art 40 |
| gazette | 5 | sumarios 1978-12-29, 2020-03-14, 2020-06-10, 1960-09-01, 404 of Sunday 2026-11-15 |
| structure | 5 | Constitución index (169 articles, art 56 in Título II); Ley 40/2015 full-text fixture; Ley 39/2015 `ti` block |

Match kinds: exact 18, number 8, contains_all 7, date 3. must_quote: 8. Traps (negative or caveat
answers): 7 (RD 1624 art 1 in 2000; altered word in art 46 bis; old text of art 48 in 2022;
Constitución art 170; Ley 30/1992 art 1 in 2023; Sunday 2026-11-15; Cataluña id that is not
`BOE-A-`), plus caveats (two BOE issues on 2020-03-14, two "Artículo 1" blocks in RD 1624/1992).

## Needs live verification (not in questions.json)

1. Gazette id not in the consolidated collection: `get_law_overview("BOE-B-2020-11438")` (a
   2020-03-14 announcement) and `get_law_overview("BOE-A-2020-3640")` (a Fiscal-career order, same
   day); expect `not_found`. api-notes line 320 says only 0 to 10 % of a day's `BOE-A-` ids are
   consolidated, and no fixture shows which, so no question was written.
2. `resolve_reference` for every named law except Ley 40/2015 and LO 3/2018 (the only searches with
   fixtures). The ids in the answers are certain (metadata/blocks); that the search returns a
   single hit for "Ley 30/1992", "Ley 11/2002", "Ley 19/2003", "Ley 14/2011", "Ley 30/2007",
   "Real Decreto 1624/1992" and "Código Civil" is not shown. Calls: `resolve_reference` with each.
3. `get_law_structure` for the Constitución and Ley 39/2015 (no `/texto` fixture): confirm
   `counts.article == 169`, article 56 under "TÍTULO II", and the Ley 39/2015 `ti` heading.
4. `get_article_history(Ley 40/2015, "50")`: expect events 2016-10-02, 2021-01-01, 2022-01-01
   (the trimmed index fixture has no `a50`; the three versions are in `texto_full_ley40_2015_trimmed.xml`).
5. Ley 30/1992 overview: metadata says `fecha_derogacion` 2021-04-02, the initial note says
   effects from 2016-10-02. No question depends on which; check what `repealed_on` shows.
6. Código Civil `/metadatos` (no fixture) and whether `/texto` of the Código Civil stays under the
   client's 25 MB limit: not needed by any question (structure questions avoid it), not in the plan.

## Known weaknesses

- Ley 40/2015 carries 9 of 36 questions, the Código Civil 3, LOPD 4, RD 1624/1992 3. The
  fixtures are the only verifiable material, so the set leans on them.
- 7 questions answer "no" and 1 "sí": a model that always says "no" scores 7/8 on yes/no ones.
- Several answers are identifiers (exact match on the whole ANSWER line): a model that writes
  "BOE-A-2015-10565 (Ley 39/2015)" fails. The questions say "solo el identificador".
- Gazette questions need only one call; resolve and structure ones often need 1 or 2.
- Counts (Ley 19/2003: 3 in 2020) assume the BOE does not add late 2020 references.
- Structure answers for the Constitución come from the index, not from a tool run.
- Evidence for LOPD art 40 uses the `_DERIVED` block (cut from `/texto`); the recorder will fetch the
  real `/texto/bloque/a40`.
- The `must_quote` grader only measures verbatim quoting; the factual key is a short phrase.

## Request estimate for the recording plan

Method: ran the 63 calls through the offline harness (one shared client, as `record_calls` does),
which logs every request a tool makes; calls whose law has no fixture still show their request
pattern (metadata, analysis, initial-note block). Then corrected by hand for what a live run does
differently: 3 `get_law_structure` calls (+1 `/texto` each), `get_article_history` of art 50 (+1
block), and three `verify_citation` calls whose search is already cached by the earlier
`resolve_reference` (-3). Per tool: `resolve_reference` 1 search; `get_law_overview` 3
(`/metadatos`, `/analisis`, `bloque/no`); `read_article` or history 2 on the first call per law
(`/texto/indice`, the block) and 1 per new block; `get_amendment_history` 1 (`/analisis`, cached
after the overview); `get_law_structure` 1 (`/texto`) plus metadata if not cached;
`get_daily_summary` or `scan_gazette` 1 per distinct day; `search_legislation` 1.

Ley 40/2015 10, Ley 30/1992 6, Ley 39/2015 7, LOPD + LO 3/2018 11, RD 1624/1992 7, Código Civil 7,
Constitución 7, Ley 30/2007 4, Cataluña 5, three amendment laws 6, gazette 9: **about 79
requests** (limit 100 by default; retries count against it, so keep `--max-requests 100`).
The biggest single responses are the Código Civil index (763 KB) and the Ley 40/2015 and
Constitución `/texto`; no whole-collection request is made.
