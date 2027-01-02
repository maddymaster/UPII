# Attributed Synthesis & Answer Verification Demo

This document records the acceptance checklist, reproducible local-model evaluation, and live demo output for UPII's **attributed synthesis and answer verification**: citation-grounded answers that compare the words of every claim with the chunks it cites and abstain when retrieval confidence is low.

## Acceptance Checklist

> "Sources matched" compares words and does not prove a claim. Rows 1, 4, 5 and 6 are figures from an earlier version of the check and are due to be measured again; they say nothing about today's version.

| # | Criterion | Target | Result | Status |
| --- | --- | --- | --- | --- |
| 1 | Citation validity (all cited indices exist in retrieved set) | 100% | 100.0% (40/40 answered; 0 hallucinated citations) | Earlier version, to be measured again |
| 2 | Hallucinated citation sanitization (out-of-range `[n]` stripped & recorded) | Verified by unit tests | `sanitize_citations` strips `[0]`, `[99]`, `[12345]`, `[000000001000]`, normalizes `[1, 2]`, records `stripped_citations` | PASS |
| 3 | Deterministic per-sentence groundedness & quoted-span verification | Implemented + tested | `verify_answer` checks per-sentence citations, content-token overlap, and quoted spans | PASS |
| 4 | Groundedness on synthetic local-model eval (60 questions, seed=42) | >= 80% mean groundedness | Earlier version: 87.5% mean sentence groundedness. Sources matched: not measured since every sentence has to match | To be measured again |
| 5 | Gold-document citation accuracy on answerable questions | >= 85% | 100.0% (40/40 cited the gold document) | Earlier version, to be measured again |
| 6 | Abstention precision / recall / F1 (40 answerable + 20 unanswerable) | F1 >= 85% | Precision 100.0% (20/20), Recall 100.0% (20/20), F1 100.0% | Earlier version, to be measured again |
| 7 | Configurable retrieval-confidence threshold across all surfaces | Env, CLI, HTTP API, MCP | `UPII_RAG_MIN_SIMILARITY`, `--min-similarity`, `AskRequest.min_similarity`, `upii_ask(min_similarity=...)` | PASS |
| 8 | Consistent structured verification across CLI, HTTP API, and MCP | Identical schema | CLI prints `Sources matched` or `Sources not matched`, with a note that this compares words and does not prove a claim; HTTP `/ask` and MCP `upii_ask` return identical `verification` dict | PASS |
| 9 | Re-ask on uncited answers + abstention on `NOT_FOUND` | Preserved + tested | All existing `test_reask_uncited.py` & `test_abstention.py` tests pass | PASS |
| 10 | Full test suite green (no regressions) | 0 failures | Checked on every change by the repository's CI | See CI |

## Reproducible Evaluation

Run on the synthetic corpus `eval/dataset/corpus` with `eval/run_attributed_synthesis_eval.py` (60 questions: 40 answerable + 10 in-domain unanswerable from `eval/citation/questions.yaml` + 10 off-corpus unanswerable; `seed=42`, `rag_min_similarity=0.20`, local Ollama `qwen3.6:35b-a3b-mtp-q4_K_M`, zero tuning on the evaluation set):

```bash
PYTHONPATH=src python eval/run_attributed_synthesis_eval.py \
  --model qwen3.6:35b-a3b-mtp-q4_K_M \
  --out-json results/attributed_synthesis_eval.json \
  --out-md results/attributed_synthesis_eval.md
```

The run stops without writing a report if Ollama or the model is missing, so a run without the model is never scored.

> The numbers below, and rows 1 and 4 to 6 above, were measured before the verifier was made stricter: a citation marker standing on its own no longer supports a claim, citation numbers of any length are checked by value, sentences in every script are counted, and "sources matched" needs every sentence instead of half. They are due to be measured again with the command above.

| Metric | Value |
| --- | --- |
| Final citation validity (all cited indices in retrieved set) | 100.0% |
| Cited answer rate (of 40 answered) | 100.0% |
| Raw citation validity mean (pre-sanitization) | 100.0% |
| Answers with hallucinated citations stripped | 0 |
| Mean sentence groundedness score | 87.5% |
| Answers with sources matched (every sentence; compares words, does not prove a claim) | Not measured with today's rule |
| Gold-document citation hit rate (answerable) | 100.0% |
| Abstention precision | 100.0% (20/20) |
| Abstention recall | 100.0% (20/20) |
| Abstention F1 | 100.0% |
| Off-corpus unanswerable abstained | 10/10 |
| In-domain unanswerable abstained | 10/10 |
| Abstained by retrieval threshold / model `NOT_FOUND` | 9 / 11 |
| Re-ask triggered on uncited reply | 0 |

## Reproducible Live Demo

```bash
PYTHONPATH=src python scripts/demo_attributed_synthesis.py --model qwen3.6:35b-a3b-mtp-q4_K_M
```

### Captured Output

> Captured before the last changes to the check. The "Sources matched" lines are written here in today's wording; the run is due to be repeated.

```text
=== UPII Attributed Synthesis & Verification Demo (model: qwen3.6:35b-a3b-mtp-q4_K_M (ollama, local)) ===

--- 1. Grounded single-source answer ---
Q: Which database stores document and chunk metadata?  (min_similarity=0.2)
A: Document and chunk metadata live in a **SQLite** database [1].
   found=True  cited=[1]
   [1] architecture.md
   Sources matched (1/1 sentences). This compares words and does not prove a claim.

--- 2. Multi-source synthesis ---
Q: What is our CI spend and what is our monthly cloud cap?  (min_similarity=0.2)
A: CI spend is roughly $900/month [1]. Your monthly cloud spend cap is $1,500 [2] (any amount above requires sign-off) [2].
   found=True  cited=[1, 2]
   [1] cloud_costs.md
   [2] financials.md
   Sources matched (2/2 sentences). This compares words and does not prove a claim.

--- 3. Off-corpus abstention (retrieval threshold) ---
Q: What is the capital of Australia?  (min_similarity=0.2)
A: Not found in your memory. (abstained at retrieval threshold; no model called)

--- 4. In-domain unanswerable abstention (model NOT_FOUND) ---
Q: How much did we spend on cloud services last quarter?  (min_similarity=0.2)
A: Not found in your memory.
   found=False  cited=[]

--- 5. Configurable min_similarity override (0.95) ---
Q: Which database stores document and chunk metadata?  (min_similarity=0.95)
A: Not found in your memory. (abstained at retrieval threshold; no model called)

--- 6. Invented citation removed, sources not matched ---
Constructed text: CI runners cost $900/month [1], and the moon is made of green cheese [99].
Sanitized text:   CI runners cost $900/month [1], and the moon is made of green cheese.
Stripped invalid: [99]
Sources not matched (0/1 sentences; stripped invalid citations [99]). This compares words and does not prove a claim.
```

## Honest Scope & Caveats

- The evaluation corpus (`eval/dataset/corpus`) and demo documents are synthetic.
- Verification is deterministic (citation range check, per-sentence citation presence, normalized content-token overlap, and quoted-span substring check) so it needs no extra model call and runs identically offline. It does not perform neural NLI entailment, so subtle semantic contradictions that reuse the exact same keywords from a cited chunk would not be caught by lexical overlap alone.
- **"Sources matched" compares words and does not prove a claim.** It means that every piece of every sentence shares at least 30% of its different content words with the passages cited next to it, and that the quotations found in it are in one of them. The field is called `verified` in HTTP and MCP results. One uncited sentence, a lead-in line such as "Here are the costs:" included, makes it "Sources not matched"; the numbers show how many sentences matched.
- A piece is what stands between citations, stops and semicolons. A piece without content words ("we are down", "files provided") has to be there word for word.
- **Known gaps, where a wrong answer can still match.** Negation ("is not capped"). A claim joined with "and" or a comma and no citation between. A changed word or number outside quotation marks. A sentence after an abbreviation or three dots that is taken as one sentence with the one before. Text on both sides of a removed citation number, which is read as one piece. A quotation is looked for in every passage its sentence cites, not only the nearest.
- **Known gaps for quotations.** A quotation with a number in it has to be in the passage character for character, apart from case, spacing, thousands commas, the kind of dash and Markdown marks such as bold; the currency or a separate unit may be left out ("500" for "$500" or "500 kg"), but not a sign ("-USD 500"), a fraction ("1 1/2") or a word that multiplies it ("500 million"). Multiplying words are known in English and, for thousand, million and billion, in the larger Western European languages ("500 millones"); in any other language, and for short forms such as "5 M" or "5 Mio.", leaving the word out is not noticed. "Mil" always counts as a thousand, so "5" is not matched in "5 mil" as a thickness; quote "5 mil". Amounts in separate list items or paragraphs are separate amounts, and a quotation with a number that runs from one item into the next does not match; a plain line can go on in the next one. A line that starts with a minus and a space, such as "- $250", is read as a list item, so the minus is not part of the amount; write "-$250". Rare number signs and made-up strings of characters can still slip through. In a quotation without numbers, punctuation is ignored. A mark that looks like an apostrophe ('26), or inches after a number (19"), is not read as a quotation mark, and a mark that is not known as one is not noticed.
- **True answers can read as not matched:** a paraphrase in few words after a citation, a word put in quotation marks for emphasis, a sentence that goes on after "Inc." or "Jan.", a name with an exclamation mark such as "Yahoo!", a number that follows a three-digit amount, a verb ending after a citation in a language written without spaces.
- Any script is checked, by words or, where a script has no spaces between words, by short runs of characters. Common words are only filtered out in English, so overlap in other languages runs slightly high. An answer in one language about a source in another shares no words with it and counts as unsupported.
- Citations are single numbers or lists, `[1]` or `[1, 2]`. A range such as `[1-3]` is not a citation and does not support a claim.
- For an abstention (`found: false`), `verified` is true because nothing was claimed. Check `found` first.
- Evaluation results were measured with `qwen3.6:35b-a3b-mtp-q4_K_M` via local Ollama; smaller local models (e.g., 3B–8B dense models) may trigger the uncited re-ask path more often and achieve lower in-domain abstention recall.
