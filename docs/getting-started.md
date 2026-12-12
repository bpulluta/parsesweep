# Getting Started

This tutorial runs the bundled example, then builds one domain end to end: find
documents, extract fields, compile a table and check its quality. Every key used
here is described in the [Configuration Reference](config-reference.md).

## 1. Install

```bash
curl -fsSL https://pixi.sh/install.sh | bash      # pixi, if you don't have it
git clone https://github.com/bpulluta/parsesweep.git && cd parsesweep
pixi install --locked
```

## 2. Credentials

Credentials live in `.env` in the project root (or the environment), never in
YAML. Copy `.env.example`, or let `pixi run --locked psweep init` write an OpenAI or
Azure key.

```bash
# .env
# exactly one LLM provider, for extraction, review and validation:
OPENAI_API_KEY=sk-...
# ANTHROPIC_API_KEY=... | GEMINI_API_KEY=... |
# AZURE_OPENAI_API_KEY=... + AZURE_OPENAI_ENDPOINT + AZURE_OPENAI_API_VERSION |
# LLM_BASE_URL=https://proxy.example.com/v1 + LLM_API_KEY=...  (OpenAI-compatible proxy)

SERPAPI_API_KEY=your-serpapi-key       # only for web search (discovery queries)
```

Choose a model your provider account or endpoint serves. If the config does
not name one, the provider default is used; see
[Environment variables](config-reference.md#environment-variables) for overrides.
The examples do not require a maintainer's proxy or private model deployment.

## 3. Run the example

The repository includes all three input files in `config/example/`: the run
config, `schema.json` and `targets.csv`. No previous run outputs or private
datasets are needed. The target roster lists public solar-permit pages:

```{literalinclude} ../config/example/targets.csv
:language: text
:caption: config/example/targets.csv
```

The run config points to that roster and uses the adjacent schema:

```{literalinclude} ../config/example/run.yaml
:language: yaml
:caption: config/example/run.yaml
```

```bash
# Offline preflight; no credentials, downloads or model calls:
pixi run --locked psweep run --config config/example/run.yaml --validate-config
# Live run; requires credentials and may incur model charges:
pixi run --locked psweep run --config config/example/run.yaml
```

No search key is needed: discovery downloads the configured target `urls`
without web search or document review. The websites and the configured model
must be accessible to you. A site can move, block downloads or change its text;
the example is not a frozen benchmark or a promise of particular answers.
Call counts and cost vary with successful downloads, model retries,
schema-feedback generation and cached work.

When compilation succeeds, it creates `outputs/example/compiled/example.csv`
and `.xlsx`. The `example` directory and file names come from `domain: example`,
not a built-in county-specific workflow. These output files are generated
locally; they are not shipped with the repository.

The columns come from `schema.json` and the roster, with added `sources`,
`confidence` and `evidence`. Roster mode emits one row per target, using `NA`
for missing values; a row's presence does not prove its page was retrieved.
Evidence fields carry checked quotes when available, while plain fields do
not automatically gain quotes. See [Compilation](config-reference.md#compilation)
for the evidence and confidence definitions.

The rest of this tutorial builds a domain of your own from `config/TEMPLATE.yaml`.
Paths under `config/my_domain/` and `documents/my_domain/` are inputs you create,
not additional bundled data.

## 4. Discover documents

```bash
mkdir -p config/my_domain
cp config/TEMPLATE.yaml config/my_domain/run.yaml
```

Describe your targets in `config/my_domain/targets.csv` (one row each; the
columns are available to query templates) and write queries for them:

```yaml
domain: my_domain
discovery:
  targets: targets.csv
  partition_by: [state, name]
  queries:
    - '"{name}" {state} installation manual filetype:pdf'
```

If you already know each target's pages, list them in a `urls` column of
`targets.csv` instead of writing `queries`, as the example does; URLs shared by
every target go in `sources`. Neither needs a search key. Other ways to reach
data (exports, listings, code hosts, recordings) are in
[Source Patterns](sources.md).

```bash
pixi run --locked psweep discover --config config/my_domain/run.yaml --validate-config
pixi run --locked psweep discover --config config/my_domain/run.yaml -n 3
```

`--validate-config` checks the config offline (no credentials or network);
`-n 3` runs the first three targets. Inspect the result:

- `outputs/my_domain/discovered/runs/<run_id>/manifest.json` — status, errors
  and every candidate's fate
- `outputs/my_domain/discovered/curated/` — the documents later stages read

Check that the acquired documents are the ones you need before going further;
[Tuning](tuning.md) maps common problems to settings.

## 5. Write the schema

`config/my_domain/schema.json` defines what to extract. The only required
metadata is the main array:

```json
{
  "$schema": "http://json-schema.org/draft-07/schema#",
  "$metadata": {
    "extraction": {"main_data_array": "items"},
    "identity": {"deduplication": {"key_fields": ["state", "name"]}}
  },
  "type": "object",
  "properties": {
    "items": {
      "type": "array",
      "items": {
        "type": "object",
        "properties": {
          "state": {"type": "string", "description": "Two-letter state code of the target"},
          "name": {"type": "string", "description": "Target name exactly as in targets.csv"},
          "max_flow_gpm": {
            "type": ["number", "null"],
            "description": "Maximum rated flow in gallons per minute; null if not stated"
          }
        }
      }
    }
  }
}
```

Because the deduplication `key_fields` equal `partition_by`, extraction and
compilation are anchored to the target roster
([roster mode](config-reference.md#roster-anchored-extraction)). Field
descriptions are the model's instructions. `psweep init-domain-schema`
scaffolds a schema, and `psweep check-schema` reviews one; see
[Schema Authoring](schemas/index.md).

## 6. Extract and compile

```bash
pixi run --locked psweep extract --config config/my_domain/run.yaml -n 2
pixi run --locked psweep compile --config config/my_domain/run.yaml
```

Extraction writes one JSON per document to `outputs/my_domain/extracted/`;
open a couple before scaling up. Compilation writes
`outputs/my_domain/compiled/my_domain.csv` (and/or `.xlsx`). With a target
roster it emits one row per target with `sources`, `confidence` and
`evidence`.

For local documents, skip discovery and pass the folder:
`psweep extract documents/my_domain/ --config …`.

## 7. Validate

Label a few targets by hand in `config/my_domain/samples/exemplar.csv`
(headers matching the compiled columns), then:

```yaml
validation:
  references: [samples/exemplar.csv]
  min_accuracy: 0.9
```

```bash
pixi run --locked psweep validate --config config/my_domain/run.yaml
```

The console prints a leaderboard and a `Next:` line;
`outputs/my_domain/validated/` holds the per-cell results. The three-step
workflow (exemplar → model comparison → blind sample) is in
[Tuning](tuning.md#validation).

## 8. Run everything

```bash
pixi run --locked psweep run --config config/my_domain/run.yaml
```

`run` executes every configured stage in order. Re-running reuses verified
work and resumes where the last run stopped; exit code `3` means some items
are still incomplete and a re-run will retry them. See
[Runs, reuse and exit codes](config-reference.md#runs-reuse-and-exit-codes).
