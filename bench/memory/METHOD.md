# Memory benchmark method (draft)

Status: draft. Scores are not published in this repository.

## What is measured

Long-conversation memory: given a long chat history, can a system answer questions about it?
The pinned harness ingests each conversation into a memory backend, searches it for every question,
has an **answerer** model answer from what the search returned, and has a **judge** model mark each
answer CORRECT or WRONG against the gold answer. The score is the share marked CORRECT.

- **LoCoMo** (main benchmark): 10 conversations, 1,540 questions in categories 1–4 (single-hop,
  multi-hop, temporal, open-domain). Category 5 (adversarial, 446 questions) is excluded, as in the
  harness and the Mem0 paper.
- **LongMemEval-S**: wired up and smoke-tested only; no runs yet.

## Pinned inputs (`HARNESS.lock`)

| Input | Pin |
|---|---|
| Harness | [mem0ai/memory-benchmarks](https://github.com/mem0ai/memory-benchmarks) `4b61c5d31b9c668a12b4f5e78064248a02c82d2b` (2026-05-13), Apache-2.0 |
| LoCoMo | `snap-research/locomo` commit `cbfbc1dba6bc53d00625212a0f22d55ffee7c1fc`, `locomo10.json`, sha256 `79fa87e9…a698ff4` |
| LongMemEval-S | `xiaowu0162/longmemeval-cleaned` revision `98d7416c24c778c2fee6e6f3006e7a073259d48f`, sha256 `d6f21ea9…c3a442` |
| Python packages | `requirements.txt` (separate venv; nothing here is an upii dependency) |
| Models | recorded per run in `REPORT.md` with their Ollama build digests |

`fetch.py` clones the harness at that commit and downloads each dataset from its commit-pinned URL.
It refuses a checksum mismatch, and `run.py` refuses to start on unverified inputs. The harness itself
downloads LoCoMo from the moving `main` branch; we never use that path.

## Licences

LoCoMo is licensed for non-commercial use only (CC BY-NC 4.0). Check each dataset's licence before
reusing its data or results.

| Dataset | Licence | Source and citation |
|---|---|---|
| LoCoMo (`locomo10.json`) | CC BY-NC 4.0 (non-commercial) | [snap-research/locomo](https://github.com/snap-research/locomo); Maharana, Lee, Tulyakov, Bansal, Barbieri, Fang, "Evaluating Very Long-Term Conversational Memory of LLM Agents", [arXiv:2402.17753](https://arxiv.org/abs/2402.17753) (2024) |
| LongMemEval-S (cleaned) | MIT (dataset card and repository) | [xiaowu0162/LongMemEval](https://github.com/xiaowu0162/LongMemEval); [dataset](https://huggingface.co/datasets/xiaowu0162/longmemeval-cleaned) |
| BEAM (not used yet) | CC BY-SA 4.0 | [Mohammadta/BEAM](https://huggingface.co/datasets/Mohammadta/BEAM); Tavakoli et al., "Beyond a Million Tokens: Benchmarking and Enhancing Long-Term Memory in LLMs", [arXiv:2510.27246](https://arxiv.org/abs/2510.27246) (2025) |

Every run report repeats the LoCoMo restriction in its header.

## How the harness is used

`run.py` imports the harness's LoCoMo and LongMemEval modules and calls their own ingest,
question, prompt, judge and metric functions. Only the memory client is ours (`backends/`):

| Backend | What it is |
|---|---|
| `full_history` | Every turn, in conversation order; no retrieval. The baseline. |
| `vector` | Cosine search over raw turns with upii's embedder (all-MiniLM-L6-v2); nothing else. |
| `mem0_oss` | The `mem0ai` open-source library in process: fact extraction with local Ollama (default) or OpenAI `gpt-4o-mini` (`--mem0-llm-url openai`), MiniLM embeddings, on-disk Qdrant. Not Mem0's hosted platform. |
| `upii` | One temporary upii store per conversation; each session becomes one document through upii's production ingest path; upii's `SearchEngine.search`. Three rows: "no threshold" (no similarity threshold), "shipped (0.20)" (upii's default threshold, at the headline budget only) and "tuned" (a threshold chosen on the development conversations). |
| `no_context` | Stores nothing and returns no memories; the answer prompt shows "(No relevant memories found)". Shows what the answering model gets right without any retrieved context. |

Where we depart from the harness, and why:

1. **Context budgets, not item cutoffs.** Backends return different kinds of items (raw turns, extracted facts, chunks), so a cutoff of N items gives them very different amounts of context. Every backend except `full_history` is therefore answered at budgets of 1,000, 2,000, 4,000 and 8,000 tokens of the memory block, counted with one tokenizer (`o200k_base`) for every backend; 4,000 is the headline budget. Results are taken in rank order until the first one that does not fit; the harness then sorts them by date, as it always does. The memory block is measured on the prompt the harness renders. The harness's 200-memory prompt cap is lifted so a budget can be filled. `full_history` stays the one unbudgeted reference row: it sees every turn.

   1a. **One Mem0 cell at the harness's original cutoff.** `mem0_oss` is also answered at the harness's original item cutoff (`--mem0-original-cutoff`, recorded in the run summary and fixed in the pre-registration before any scored run), so one Mem0 row is the closest like-for-like with the paper's setting. The cutoff is 30, from the paper's released evaluation code (github.com/mem0ai/mem0, `evaluation/`, tag `v0.1.100`, `--top_k` default 30; see the top_k row in departure 5). A second cell at 200, the pinned harness's default, is run only if the spend cap allows.
2. **Failed model calls stop the run.** The harness scores an empty answer or a missing judge verdict
   as WRONG, so a dropped connection silently lowers the score. The runner raises instead; saved
   questions are kept and `--resume` continues. If a model server cannot be reached at all, the run
   exits at the start with a one-line error and a non-zero code.
3. **Context guard.** Ollama does not reject a prompt longer than the context it serves: it truncates
   or stalls. Before each
   answer call the runner estimates the prompt (a conservative 3.0 characters per token) and
   refuses if it would not fit with 4,096 tokens left for the answer.
4. **Thinking off.** Both local models are reasoning models. Thinking is turned off per request
   (`reasoning_effort: none`), as for a non-reasoning model like gpt-4o-mini; `--thinking` turns it on.
5. **mem0 OSS details.** Its SDK rejects the `timestamp` argument, so the session date is put in front of
   each message and in metadata. Its PostHog telemetry is switched off (`MEM0_TELEMETRY=False`) before
   mem0 is imported, and the embedder loads the cached model offline. With `--mem0-llm-url openai`,
   extraction uses `gpt-4o-mini`, the model the Mem0 paper used for all its language model
   operations (section 2.1).

   **Library version.** Mem0 runs here on mem0ai 2.2.1, the current open-source library
   (pinned in `requirements.txt`). That is not the version behind the paper: the evaluation code
   Mem0 released with the paper is mem0 v0.1.100 (`evaluation/` at tag `v0.1.100` of
   mem0ai/mem0). The library changed between the two, so results here are for mem0ai 2.2.1 and
   are not a re-run of the paper's system.

   Settings and their sources. "Checked" means the value was compared with the paper or with its
   released evaluation code; "library default" means neither gives a value, so mem0ai 2.2.1's own
   default is used.

   | Setting | Value | Checked or library default | Source |
   |---|---|---|---|
   | model | `gpt-4o-mini` | Checked | Mem0 paper, section 2.1 (set explicitly: mem0ai 2.2.1 would default to `gpt-5-mini`) |
   | recent messages m | 10 | Checked | Mem0 paper, section 2.1; fixed inside mem0ai 2.2.1 |
   | similar memories s | 10 | Checked | Mem0 paper, section 2.1; fixed inside mem0ai 2.2.1 |
   | temperature | 0 | Checked | Mem0 paper, section 3.3: "Where applicable, unless otherwise specified, we set the temperature to 0" (a general statement, not one about extraction alone) |
   | top_k (memories retrieved per question) | 30 | Checked | The paper does not state how many memories were retrieved per question. Its released evaluation code (mem0 v0.1.100, evaluation/run_experiments.py:33) searches with top_k = 30, so one Mem0 cell uses 30. Mem0 itself is run on mem0ai 2.2.1, the current library, not on that version. This harness retrieves `--top-k` memories (default 200) and scores token budgets; the cell closest to the paper's setting is `--mem0-original-cutoff 30`. |
   | top_p | 0.1 | Library default | Not in the paper or the evaluation code: mem0ai 2.2.1 default |
   | max_tokens | 2000 | Library default | Not in the paper or the evaluation code: mem0ai 2.2.1 default |
   | endpoint | `https://api.openai.com/v1` | Not a paper setting | Set explicitly, so `OPENAI_BASE_URL` cannot send calls elsewhere |

   The full Mem0 configuration, these sources and the mem0ai version are recorded in every run's
   summary (`mem0_config`). No API key is written there. The run refuses to start if
   `OPENROUTER_API_KEY` is set, because mem0's OpenAI client would then send extraction to
   OpenRouter.
6. Harness ingest checkpoints go to a throwaway folder: backends live in memory, so every run ingests.
7. **Spend guard for paid APIs.** Every call to a paid endpoint is counted from the response's
   `usage` and priced from `PRICES_PER_M` (OpenAI list prices; an unlisted paid model is refused).
   This includes Mem0's extraction calls, which the mem0 library makes through its own client: the
   runner wraps that client, so they are counted and capped like the answerer's and the judge's
   calls, and are also shown on their own under `extraction` in `spend.json`.
   `--untracked-spend-usd` is not needed for them; it remains only for resuming an older run.
   The running estimate is printed after every question and kept in `spend.json` across `--resume`.
   A run started with `--resume` is marked `"resumed": true` in `summary.json` and says so in
   `REPORT.md`. Every cap the run was started with is kept in order in `cap_history` (in
   `spend.json` and the summary's `spend`) and listed in `REPORT.md`; `cap_usd` is the cap in force.
   The run stops when the estimate reaches `--max-spend-usd`. The default cap is US$24 for
   `mem0_oss` and US$15 for every other backend. The stop cannot be swallowed by the harness's
   retry loop or by mem0, and it stops the whole run, including a stop during Mem0's ingest. It can
   overshoot by at most one call per call in flight. Only public benchmark text is sent.
8. **Latency.** The upii store is built before timing starts, not inside the first timed search. Retrieval is timed per question and each answer call is timed on its own; the load average is recorded at the start and end of each run. Reports give retrieval p50 and p95. Latency measured on a shared or busy machine is reported as such. Answer-call times from hosted runs are recorded but not reported as latency. End-to-end latency is reported only from the local idle-machine run.
9. **Result tables.** `tables.py` writes the result tables from finished runs: every configuration and cell including the no-context row, every scored category, both judges for LoCoMo, tokens per answer, retrieval time, bootstrap 95% intervals over questions and a link to each run's report. It refuses to write a table with any missing cell, so no configuration or category can be left out of what is reported.
10. **Pre-flight slice.** Before a scored run, `run.py --slice` runs one conversation for every configuration under one spend cap and prints the spend per configuration.

## Pre-registered split and tuning

Fixed before any scored run, so that nothing reported was chosen by looking at the reported
results.

- **Split by conversation.** Dev = LoCoMo conversations 0, 1 and 2; test = conversations 3 to 9.
  A run covers one side, never both: `run.py` runs the test conversations by default, takes
  `--conversations 0,1,2` for a dev run, and refuses a list that mixes the two. Every summary,
  report and table states its side. Reported results are test results; dev results are labelled
  dev ("development set, not a test result").
- **upii rows.** "no threshold", "shipped (0.20)" and "tuned". The shipped (0.20) row runs at the
  headline budget (4,000) only, and so does the pre-flight slice. The tuned row runs on the test
  conversations only, and `tables.py` refuses it in a dev table.
- **Tuning uses retrieval only, on dev only.** `tune.py` sets the tuned threshold without any
  answerer or judge call, so it costs nothing and sees no score. It ingests the dev conversations
  with the harness's own ingest code, searches every question in categories 1–4 once per
  candidate threshold (no threshold, 0.10, 0.15, 0.20, 0.25, 0.30, 0.35, 0.40), and takes results
  for each token budget with the same budget rule and memory block as `run.py`. It refuses the
  test conversations.
- **Selection metric: evidence-hit rate.** A question is a hit at a budget only when every one of
  its evidence turns (LoCoMo's `evidence` ids) appears in full in the memory block that fits the
  budget; the rate where at least one evidence turn appears is reported beside it, with the memory
  tokens used. A threshold only removes results, so it can never raise the hit rate; the rule is
  therefore: at the headline budget, choose the highest candidate whose dev evidence-hit rate is at
  most 1 percentage point below "no threshold", and break ties by fewer mean memory tokens. If every
  candidate costs more than a point, the tuned threshold is "no threshold".
- **Tuning log.** `tune.py` writes `tuning_log.json` and `TUNING.md`: the candidates, the selection
  metric and rule, every candidate's result at every budget, the questions left out (no evidence,
  or an evidence id that is not a turn) and the chosen value, with the upii and harness commits.
- **Pinned code.** `run.py` and `tune.py` refuse to start when `src/` or `bench/memory/` has
  uncommitted or untracked changes, so the commit in each summary is the code that ran. The
  pre-registration record (the split, the budgets and headline budget, the Mem0 cutoff, the upii
  rows and labels, the run plan, the upii commit and the `HARNESS.lock` checksums) and the tuning
  log are committed before the first scored run.

## Self-judging and contamination

- **Self-judging.** In the hosted runs `gpt-4o-mini` is both the answerer and the judge, so the
  judge grades answers written by its own model. That may favour those answers; the size of the
  effect is not measured here. Two checks are reported beside the harness judge: the re-grade with
  the paper's judge prompt (`regrade.py`) and agreement with human labels on a blind sample of
  answers mixed across configurations.
  The earlier hand-check used an unstratified random sample from one full-history run, labelled by
  one reviewer blind to judge verdicts; it assesses agreement with that reviewer, not inter-reviewer
  agreement or comparative performance across configurations.
- **Contamination.** LoCoMo has been public since 2024 and may be in the training data of the
  answering models, so a model may answer some questions without the memories it is given. The
  no-context row measures what the answering model gets right with no retrieved context; every
  other row should be read against it.

## Models

**Local (default, no cost, nothing leaves the machine):** the answerer and the judge are served by
local OpenAI-compatible servers (Ollama in the default setup). The defaults in `run.py` are
`qwen3.6:35b-a3b-mtp-q4_K_M` for the answerer and `qwen3.8:27b` for the judge. The answerer needs a
long served context: full-history prompts are long (a LoCoMo conversation has 369–689 turns), and the
context guard refuses a prompt that does not fit. The judge's prompts are short. Use different models
for the answerer and the judge so neither grades itself. Temperature 0. Point the runner at the
answerer with `--answerer-url` or the `UPII_BENCH_ANSWERER_URL` environment variable (default
`http://127.0.0.1:11545/v1`), and at the judge with `--judge-url`.

**OpenAI (paid):** `gpt-4o-mini` as answerer and judge via `--answerer-url openai --judge-url openai`,
and for Mem0's extraction via `--mem0-llm-url openai`, with `OPENAI_API_KEY`. This sends the public
benchmark text, never your own data, to OpenAI and costs money; the spend guard above caps it.
Only LoCoMo text goes to OpenAI: the runner refuses any OpenAI endpoint with `--benchmark
longmemeval`, which stays on local models. OpenAI is never the default; each paid endpoint is named
on the command line. OpenAI shuts `gpt-4o-mini` down on 14 January 2027, so runs that use it must
finish before then.

## Comparing with published results

Limits to state next to any comparison with figures published elsewhere:

- The Mem0 paper ([arXiv 2504.19413](https://arxiv.org/abs/2504.19413)) does not name the answering
  model for its full-context run or its judge model.
- The pinned harness's judge prompt is newer and more lenient than the paper's (Appendix A): partial
  credit if one listed item matches, dates within 14 days, durations within 50%. Numbers from this
  harness are therefore comparable to other numbers from this harness, not directly to the paper.
- The paper excludes the adversarial category; its Table 2 caption says "entire" dataset. The runner
  scores categories 1–4.
- A single run here versus the mean of 10 runs in the paper.
- `regrade.py` re-grades a run's saved answers with the Mem0 paper's original judge prompt
  (`prompts/mem0_paper_judge.txt`, copied byte for byte from mem0ai/mem0 at `393a4fd5`, the code
  released with the paper; sha256-pinned), so both gradings can be compared without re-answering.
  Only the question, gold answer and saved answer go to the judge. `--estimate` prints the cost
  without calling anything; `--sample N --seed S` writes a fixed random sample of gradings as CSV
  for hand-checking.
- Accuracy alone can leave little room to tell backends apart. Every result should report tokens per
  answer (context sent to the answerer) beside accuracy. The runner records the prompt tokens of every
  answer call as the answering model reports them (`answer_tokens.json`) and gives the mean, p50 and
  p95 in `REPORT.md`.

## Known limitations

- Judge leniency, above. A local judge may be more or less lenient than gpt-4o-mini; this is not
  measured here.
- LLM judges can be wrong. Hand-check a sample of judgements (`regrade.py --sample`).
- The context guard is an estimate; with another tokenizer, re-check the characters-per-token ratio.
- `mem0_oss` with a large local extraction model is very slow, so a full LoCoMo run is not practical
  this way. Its tests use a fake memory or a fake OpenAI response; no test makes a paid call.
- Independent audits of LoCoMo judging have been reported; they are not verified here.
- The evidence-hit rate matches text, not ids: an evidence turn whose words also occur in another
  turn can count as found, and a turn cut in two by a chunk boundary counts as missing. It is used
  only to choose the threshold on dev, never as a reported result.

## Rerun

```
python3.12 -m venv bench/memory/.venv
bench/memory/.venv/bin/pip install -e . -r bench/memory/requirements.txt
bench/memory/.venv/bin/python bench/memory/fetch.py
export UPII_BENCH_ANSWERER_URL=http://127.0.0.1:11434/v1   # your local OpenAI-compatible server
bench/memory/.venv/bin/python bench/memory/tune.py --name tune-dev   # retrieval only, dev conversations
bench/memory/.venv/bin/python bench/memory/run.py --benchmark locomo --backend vector --name locomo-vector-local
bench/memory/.venv/bin/python bench/memory/tables.py --benchmark locomo --out bench/memory/results/tables-locomo.md --from bench/memory/results/<folder>
bench/memory/.venv/bin/python -m pytest bench/memory/tests -q   # offline tests
```

Each run writes `bench/memory/results/<name>/REPORT.md` and `summary.json`, with the models, build
digests, served contexts, pins, upii commit and package versions. Run output is not committed
(`bench/memory/results/` is git-ignored).
