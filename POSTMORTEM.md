# Postmortem: Pitwall

December 2026. I audited every public claim this project made, then fixed the code or removed the claim.

## Summary

Pitwall was published in July 2026 with claims about its data, its safety and its accuracy that were not true. The main ones:

- The data had 68 races, not 70. Three were stored twice and both missing ones were British Grands Prix.
- It never refused a question, although the README said it did and the landing page said "Zero hallucinations".
- The published eval scores cannot be reproduced. The judge model in the committed script had been shut down ten months earlier.
- The "live example" on the landing page showed pit stops that did not happen.

The most useful finding: the first pipeline was right. It was lost in a merge, and its replacement brought in the errors. No test or row count noticed.

## Claims vs reality

| Before | Found | Now |
|---|---|---|
| 70 races | 68. British GP missing for 2024 and 2025 | 70, checked against the official schedule |
| 85,930 chunks (stats strip), 84,174 (hero) | 85,930 rows, of which 3,689 were duplicates | 84,170, no duplicates |
| Idempotent ingestion | True on 23 July, lost by 25 July. No DELETE in the code | One transaction per race, and a unique index in the database |
| 6-node agent | 5 nodes | 6 nodes, including `refuse` |
| Refuses when context is thin | No refusal route, and a check that almost never failed | Three ways to refuse, all tested |
| Zero hallucinations | Unsupported answers were only labelled | Claim removed. Unsupported answers are blocked, but the checker is an LLM and can be wrong |
| Faithfulness 0.741 → 0.815, relevancy 0.880 → 0.907, precision 0.731 → 0.812 | Not reproducible, and not a fair comparison | Removed. New eval in progress |
| 30-question eval | 31 entries, one repeated. 9 of the 26 answerable questions had unusable answers | 40 questions, answers read from the database |
| RAGAS | Never imported. A custom Gemini prompt | Called an LLM judge |
| Groq | OpenRouter | OpenRouter |
| 400 MB → 66 MB of RAM | Never measured | 502 MB → 206 MB, measured |
| "Live example" on the landing page | Wrong pit stops, invented timing and reasoning | A real answer, shortened |
| sentence-transformers, LangChain as tech used | Not used | Removed |

## Findings and fixes

### Data

**The wrong races were loaded.** Ingestion used typed names. FastF1 3.8.3 does not reject a name it does not know, it picks the closest one:

| Typed name | Loaded | Effect |
|---|---|---|
| 2023 "Emilia Romagna" (cancelled that year) | Belgian GP | Stored twice |
| 2024 "Great Britain" | Austrian GP | Stored twice, British GP missing |
| 2025 "Great Britain" | Austrian GP | Stored twice, British GP missing |

FastF1 logged this only as a warning. Races now come from the official schedule by round number, and the loaded race must match the one requested.

**Some chunk text was false.** A faithfulness check cannot catch this, because the false text is its evidence. Counts include the duplicated races:

| Problem | Rows before | Now |
|---|---|---|
| Drivers who did not finish described as "finished in P…" | 178 | 0 |
| Pit-stop counts that disagreed between chunk types | 71 | 0 |
| Lap times cut off, such as "01" for 1:32.000 | 70 | 0 |
| "None laps old" in the text | 469 | 0 |

Tire pace was the last lap minus the first, which are often the slow laps out of and into the pits. It is now a trend over clean green-flag laps.

### Agent

- **Unknown race names matched everything.** "Azerbaijan" and "Silverstone" were not recognised, so the search became `'%%'` and returned any race that season. This is the same loose name matching as in ingestion.
- **Ordinary words became drivers.** "Had" was read as Hadjar and "per" as Pérez.
- **The sufficiency check almost never failed.** Most question types passed if any chunk came back, and vector search nearly always returns something.
- **The retry repeated the same search** for every question type except comparisons.

Names now match exactly, the second attempt is a different kind of search, and there is a real refusal route.

### Evaluation

- **The judge had been shut down.** `evaluate.py` called `gemini-1.5-flash`, which Google [retired on 29 September 2025](https://ai.google.dev/gemini-api/docs/changelog). The committed script could not have produced the July 2026 scores.
- **The comparison was unfair.** 22 of the 31 agent results were errors and were left out, so the agent was scored on at most 9 questions and the baseline on about 30. The likely cause is OpenRouter's limit of 50 free requests a day: 31 baseline calls leave 19, which is 9 agent questions at 2 calls each.
- **Unreadable judge replies counted as 0**, and baseline errors were scored as answers.
- **Of the 26 answerable questions, 4 had wrong answers, 3 had answers that did not answer the question, and 2 were incomplete.** One said Russell finished second in a race he retired from.

The old scripts and results are in git history, up to commit `efe0e58`.

### API and frontend

- `/query` had no limits and allowed any origin. Errors returned raw exception text. `/health` always said OK.
- Opening or refreshing `/chat` returned a 404 on the live site.
- The live API was down when I audited it. All my free Render services share 750 hours a month, and they had used them up.
- The API's requirements file had 163 packages, including PyTorch, which it no longer used. It now has 61.
- The frontend had 13 known npm vulnerabilities. It now has 0.

### Where the audit was wrong

I checked each audit finding before fixing it. Two did not hold up:

- It said the British GPs were silently skipped. They were replaced by Austria, which needed a different fix.
- It said `frontend/dist` was committed. It was not.

## Root causes

1. **Working code was lost and nothing noticed.** On 23 July the pipeline used the official schedule and cleared old data. Merge commit `2949ccd` dropped the file. On 25 July it was rewritten from scratch with typed names and no DELETE. The two totals confirm it: the 82,241 distinct rows I found plus the 1,933 chunks of the two missing races equal 84,174, the first pipeline's total.
2. **Loose matching that guesses instead of failing.** It caused the wrong races in ingestion and the wrong race in answers.
3. **Failures that looked like success.** Skipped races still printed "complete", errors became answers, and unreadable scores became zeros.
4. **Claims written once and never checked again.** Several were true when written. None was tied to a script.

## What I do differently

- Every number in the docs comes from a script in the repo, with its output saved.
- Tests cover ingestion, refusals, eval scoring and the API, and a git hook runs them before every push.
- Unknown input is an error, not a guess.
- No score is saved from a run with errors or missing questions.
- Examples shown to visitors are real output.

## Known remaining debt

- **Free quota.** The LLM allows 50 free requests a day, so the demo is limited to 20 questions a day.
- **Tests do not run on GitHub yet.** The workflow is in the repo but only starts by hand. The four tests that need Postgres are skipped unless a test database is set, so the hook does not cover them.
- **Free hosting is shared.** If other projects use up the monthly hours, the live demo stops until the next month.
- **Limits are kept in memory** and reset when the server restarts.
- **The eval is small.** 40 questions give wide error ranges, and I had seen some of them while building the agent.
- **Correct answers and the agent use the same data**, so the eval cannot catch an error in FastF1's data.
- **Name matching is a fixed list.** A new driver or circuit has to be added by hand.
- **451 lap and stint chunks have no tire compound**, because the source does not record it.
- **A normal pit stop on the same lap as a red flag** is counted as a red-flag tire change.
- **A safety car already out when the race starts** may not be counted.
- **Pace trends are not corrected for fuel load.**
- **Memory was measured on Windows**, not on Render.
- **The chat page is not adapted to phones.**

## Reference numbers

| Number | Script | Saved output |
|---|---|---|
| 68 races, 85,930 rows, 3,689 duplicates, text problems | `scripts/audit_data.py --label before` | `reports/data_audit_before.json` |
| 70 races, 84,170 rows, 0 problems | `scripts/audit_data.py --label after` | `reports/data_audit_after.json` |
| 70 races loaded, 0 failed | `ingest_season.py` | `reports/ingest_check.json`, `reports/ingest_write.json` |
| 1,933 chunks in the missing races (1,090 + 843) | `ingest_season.py` | `reports/ingest_check.json` |
| 502 MB, 206 MB, 258 MB | `scripts/measure_memory.py` | `reports/memory_v1.json` |
| 40 questions and their answers | `eval/build_test_set.py` | `eval/test_set.json` |
| Eval scores | `eval/run_eval.py` | Not finished |
