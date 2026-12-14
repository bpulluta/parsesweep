# ParseSweep

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)
[![Python 3.12+](https://img.shields.io/badge/python-3.12+-blue.svg)](https://www.python.org/downloads/)
[![CI](https://github.com/bpulluta/parsesweep/actions/workflows/ci.yml/badge.svg)](https://github.com/bpulluta/parsesweep/actions/workflows/ci.yml)
[![Docs](https://github.com/bpulluta/parsesweep/actions/workflows/docs.yml/badge.svg)](https://bpulluta.github.io/parsesweep/)

**Find documents, extract schema-defined data with an LLM, and compile it into one table.**

You give ParseSweep a list of targets (counties, utilities, products, …) and a
JSON schema of the fields you want. It finds the right documents and returns
one table with source provenance. Roster outputs include confidence and
field-level evidence; quoted support comes from evidence fields in your schema.

- Re-runs reuse verified, unchanged work (`--fresh` forces work again).
- It previews paid stages and models before running, not a guaranteed bill.

## 1. Install

```bash
curl -fsSL https://pixi.sh/install.sh | bash      # pixi, if you don't have it
git clone https://github.com/bpulluta/parsesweep.git && cd parsesweep
pixi install --locked
```

Add your keys to a `.env` file (never in YAML): one LLM provider key, plus
`SERPAPI_API_KEY` only if you search the web. Copy [`.env.example`](.env.example),
or run `pixi run --locked psweep init`, which writes an OpenAI or Azure key.

## 2. Try the example

```bash
pixi run --locked psweep run --config config/example/run.yaml --validate-config
pixi run --locked psweep run --config config/example/run.yaml
```

The repository includes the example's [run config](config/example/run.yaml),
[schema](config/example/schema.json) and [target URLs](config/example/targets.csv).
It downloads public solar-permit pages and uses your configured LLM; no search
key is needed. You need access to that model and the source websites, whose
availability and contents can change.

When compilation succeeds, it creates `outputs/example/compiled/example.csv`
and `.xlsx`. These are generated outputs, not bundled sample results. The
columns come from this example's schema and target roster, plus `sources`,
`confidence` and `evidence`; they are not fixed fields required by ParseSweep.
Call counts, cost and populated answers depend on downloads, retries and reuse.

## 3. Use it on your own data

Each domain has two configuration files, with an optional target roster:

```text
config/my_domain/
├── run.yaml       # how to run it
├── schema.json    # what to extract
└── targets.csv    # optional input roster, one row per target
```

```bash
mkdir -p config/my_domain
cp config/TEMPLATE.yaml config/my_domain/run.yaml   # starter for search + review
# add schema.json and targets.csv, then check the setup (no cost):
pixi run --locked psweep run --config config/my_domain/run.yaml --validate-config
```

If you already have the URLs, start from [`config/example/`](config/example/run.yaml)
instead. Your `config/<domain>/` folders are git-ignored and stay local.

## 4. Iterate

Start small, look at the results, adjust, and widen:

```bash
pixi run --locked psweep run --config config/my_domain/run.yaml -n 3   # first 3 targets only
```

Check `outputs/my_domain/compiled/` for the table. If something is missing or
wrong, [Tuning & Iteration](docs/tuning.md#converge-a-new-domain) maps each
symptom to the setting that fixes it. When 3 targets look right, drop `-n 3`;
the full run reuses their extraction. See `outputs/my_domain/logs/` for what
happened during each command run.

## How it works

`run` goes through four stages. Each one can also be run alone
(`psweep discover`, `extract`, `compile`, `validate`).

1. **discover**: find and download the documents for each target.
2. **extract**: an LLM reads each document and fills in your schema.
3. **compile**: merge the results into one table.
4. **validate** (optional): compare against other models or hand-labelled samples.

Exit codes: 0 success, 1 failure, 2 nothing found, 3 partial (re-run to retry).

## Documentation

| Page | What it covers |
|---|---|
| [Getting Started](docs/getting-started.md) | The example, then your own domain end to end |
| [Configuration Reference](docs/config-reference.md) | Every `run.yaml` key, including [required keys, defaults and optional features](docs/config-reference.md#required-keys-defaults-and-optional-features) |
| [Tuning & Iteration](docs/tuning.md) | Symptom → setting |
| [Source Patterns](docs/sources.md) | Searches, exports, listings, code hosts, audio |
| [Schema Authoring](docs/schemas/index.md) | Writing `schema.json` |
| [Commands](docs/commands/index.md) | Every CLI option |
| [Security](docs/security.md) | Trust model and protected operation |

Published at <https://bpulluta.github.io/parsesweep/>.

## Development

```bash
pixi run --locked -e dev test          # offline test suite
pixi run --locked -e docs docs-build   # documentation (warnings are errors)
```

See [CONTRIBUTING.md](CONTRIBUTING.md). MIT License — see [LICENSE](LICENSE).
