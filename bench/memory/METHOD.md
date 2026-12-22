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
| `upii` | One temporary upii store per conversation; each session becomes one document through upii's production ingest path; upii's `SearchEngine.search`. No similarity threshold by default (`--upii-min-similarity` to apply one). |

Where we depart from the harness, and why:

1. **Full history sees everything.** The harness's answer prompt keeps the top 200 memories. A
   LoCoMo conversation has 369–689 turns, so for `full_history` the runner lifts that limit and uses
   one unlimited cutoff. The other backends use the harness's cutoffs (10, 20, 50, 200).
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

## Rerun

```
python3.12 -m venv bench/memory/.venv
bench/memory/.venv/bin/pip install -e . -r bench/memory/requirements.txt
bench/memory/.venv/bin/python bench/memory/fetch.py
export UPII_BENCH_ANSWERER_URL=http://127.0.0.1:11434/v1   # your local OpenAI-compatible server
bench/memory/.venv/bin/python bench/memory/run.py --benchmark locomo --backend full_history --name locomo-full-local
bench/memory/.venv/bin/python -m pytest bench/memory/tests -q   # offline tests
```

Each run writes `bench/memory/results/<name>/REPORT.md` and `summary.json`, with the models, build
digests, served contexts, pins, upii commit and package versions. Run output is not committed
(`bench/memory/results/` is git-ignored).
