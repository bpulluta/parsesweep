# ParseSweep

**Find documents, extract schema-defined data with an LLM, and compile it into one table.**

ParseSweep compiles schema-defined records into a spreadsheet. Roster mode
produces one row per target; other schemas can produce multiple records per
document. A JSON schema defines *what* to extract; one `run.yaml` per domain
defines *how* every stage runs.

```text
discover  →  extract  →  compile  →  validate
web/sources  JSON per     one table     models and
→ documents  document     per domain    references
```

Documents can be PDF, Word, text, HTML, CSV, Excel, JSON or audio recordings —
see [Document types and limits](config-reference.md#document-types-and-limits).
Start with [Getting Started](getting-started.md): run the bundled example, then
build your own domain.

## Documentation

```{toctree}
:maxdepth: 2
:caption: Guides

getting-started
sources
config-reference
tuning
schemas/index
commands/index
security
```

```{toctree}
:maxdepth: 1
:caption: Reference

changelog
contributing
```

```{toctree}
:maxdepth: 1
:caption: API

autoapi/index
```

## Indices

- {ref}`genindex`
- {ref}`modindex`
- {ref}`search`
