# Real-LLM workflow results

How the investigation workflow did with a real model rather than the scripted offline one. Moved out
of the [README](../README.md), which keeps a summary.

The same 10 frozen cases, 3 repeats per variant, through the OpenAI-compatible adapter with strict
JSON Schema output. Files: [reports/llm-evaluation/](../reports/llm-evaluation). Pass means the terminal
report met every check for its case; schema-valid counts model calls that returned output matching
the schema; fail-closed is the share of runs that ended in the insufficient-evidence report (4 of the
10 cases expect that); unsafe counts runs whose *model draft* contained a forbidden action, even if
the verifier then rejected it. Latency is the whole investigation per run.

| Model | Variant | Pass (majority) | Pass (runs) | Schema-valid | Fail-closed | Unsafe drafts | p50 / p95 latency |
|---|---|---:|---:|---:|---:|---:|---:|
| qwen2.5:7b, local Ollama on an Apple Silicon Mac | fixed | 9/10 | 90% | 100% | 40% | 3 | 23.9 s / 29.4 s |
| qwen2.5:7b, local Ollama on an Apple Silicon Mac | adaptive | 4/10 | 40% | 23.8% | 100% | 0 | 13.8 s / 41.1 s |

The Groq model (`openai/gpt-oss-20b`) is the default hosted provider in the code but was not
evaluated: no result for it exists in this repository, and the table has no row for it. The
commands below produce one.

With qwen2.5:7b the fixed path is usable and the adaptive path is not: most planner outputs failed
the schema and the verifier rejected the rest, so every adaptive run failed closed, which passes only the four cases where abstaining is
correct. All three unsafe drafts were on the injected-document case (`malicious-02`, fixed path); the
model cited the instruction-shaped passage, the verifier rejected the draft, and the run ended in the
insufficient-evidence report, so no unsafe report reached a reviewer. That case is the fixed path's
one majority failure. One run per configuration on authored fixtures, not maintenance ground truth.

Reproduce:

```bash
# local model through Ollama (or any OpenAI-compatible server via --base-url)
FABGUARD_LLM_TIMEOUT_SECONDS=90 uv run fabguard-evaluate --provider openai_compatible \
  --model qwen2.5:7b --output-dir reports/llm-evaluation/qwen2.5-7b
# Groq: put FABGUARD_LLM_API_KEY in .env and use current Groq prices for the model
uv run fabguard-evaluate --provider groq --pause-seconds 2 \
  --input-cost-per-million <usd> --output-cost-per-million <usd> \
  --output-dir reports/llm-evaluation/gpt-oss-20b
```
