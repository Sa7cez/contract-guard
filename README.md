# Contract Guard

Contract Guard is a deterministic, local validator for structured model output. It checks offline JSON/JSONL samples against a declarative JSON contract and can run as a composite GitHub Action. It is MIT-licensed, uses Python 3 standard-library modules only, and makes zero model, API, or network calls.

## Quickstart

```sh
cd packages/contract-guard
python3 scripts/contract_guard.py \
  --contract-file examples/passing-contract.json \
  --responses-file examples/passing-responses.jsonl \
  --report-json /tmp/contract-guard-report.json \
  --report-markdown /tmp/contract-guard-report.md
```

The passing fixture demonstrates opt-in extraction of a JSON value from a Markdown fence. The broken fixture demonstrates invalid JSON and a refusal phrase:

```sh
python3 scripts/contract_guard.py \
  --contract-file examples/regression-contract.json \
  --responses-file examples/regression-responses.jsonl \
  --report-json /tmp/contract-guard-broken.json \
  --report-markdown /tmp/contract-guard-broken.md \
  --fail-on-regression false
```

The command writes a JSON report and Markdown table. A failing run exits non-zero when `--fail-on-regression` is true; `BUDGET_EXCEEDED` always exits non-zero.

## Contract rules

Rules can live at the top level or under `rules`. The compact form supports:

| Rule | Example |
| --- | --- |
| JSON parsing | `"allow_markdown_fence": true` |
| Required paths | `"required_keys": ["title", "items"]` |
| Primitive/array/object types | `"types": {"items[*].id": "integer"}` |
| Enum values | `"enums": {"status": ["ready", "needs_review"]}` |
| Bounds | `"bounds": {"title": {"min": 3, "max": 80}}` |
| Refusal/error text | `"forbidden_substrings": ["I can't", "internal error"]` |

Paths use dotted object names and `[*]` array wildcards. JSON Pointer paths beginning with `/` are also accepted. A JSON-Schema-like `schema` object with `type`, `required`, `properties`, `items`, `enum`, `minimum`, `maximum`, `minLength`, `maxLength`, `minItems`, and `maxItems` can be used for nested checks.

### Cost and budget checks

Optional receipt-compatible cost data can be placed under `cost`:

```json
{
  "cost": {
    "max_cost_usd": "0.20",
    "items": [
      {
        "input_tokens": 1000000,
        "output_tokens": 200000,
        "input_rate_micro_per_1m": 100000,
        "output_rate_micro_per_1m": 500000
      }
    ]
  }
}
```

Alternatively, each JSONL record may have an `output` plus `usage` (one item or an `items` list). Rates may be integer micro-USD per one million tokens, or decimal USD-per-one-million-token fields such as `input_rate_usd_per_1m`. Cost is calculated with integer micro-USD and the Agent Run Receipt rule: `round_half_up(tokens * rate_micro / 1,000,000)`. `--max-cost-usd` overrides the contract budget without using binary floating-point arithmetic.

## GitHub Action

```yaml
jobs:
  contract:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - id: guard
        uses: kasumi-lab/contract-guard@v1
        with:
          contract-file: packages/contract-guard/examples/passing-contract.json
          responses-file: packages/contract-guard/examples/passing-responses.jsonl
          fail-on-regression: 'true'
          max-cost-usd: '0.50'
```

Inputs are local file paths. Outputs are `passed`, `failed`, `score`, and `verdict` (`PASS`, `REGRESSION`, or `BUDGET_EXCEEDED`). The action writes its JSON report, Markdown report, and GitHub Step Summary; the summary links to [Agent Run Receipt](https://receipt.kasumi-lab.duckdns.org) and [MergeProof](https://mergeproof.kasumi-lab.duckdns.org).

## Privacy and free-first guarantee

- All input files are read locally and analyzed in memory.
- The validator does not import or install third-party packages.
- It does not send samples, contracts, usage records, or credentials anywhere.
- It does not call a model, a remote endpoint, or a GitHub API.
- Reports contain rule outcomes and cost totals, not raw output samples.

## Development

```sh
/home/office/projects/idea/services/kasumi-lab/.venv/bin/pytest -q packages/contract-guard/tests
```

See [LICENSE](LICENSE) for the MIT terms.
