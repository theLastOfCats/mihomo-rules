# Repository Guidelines

## Project Overview

Single-purpose data repository: generates a Mihomo (Clash Meta) domain rule-provider
covering manga/comic sites known to the Kotatsu parser tree, so those hosts can be
routed through a proxy. The only hand-written code is `generate_manga_yaml.py`;
`manga.yaml` and `manga.mrs` are generated artifacts. No `README`, tests, or build
system exist — do not invent commands for them.

## Architecture & Data Flow

```
kotatsu-parsers-redo checkout
  <source-root>/src/main/kotlin/org/koitharu/kotatsu/parsers/site/**/*.kt
        │  load_kotlin_sources() — every *.kt, sorted order
        ▼
collect_constants() — index val/var string & arrayOf/listOf/setOf constants
        │            so cross-file identifiers resolve via resolve_identifier()
        ▼
candidate extraction (regex over raw text, NOT a Kotlin parser):
  config_key_domains()          ConfigKey.Domain(...)
  named_domain_collections()    siteDomains/domains/domainArray/domainList
  named_domain_arguments()      domain = "..." named constructor argument
  template_constructor_domains() host string literal(s) right after MangaParserSource.X,
                                 (all successive literals — primary + alternate domains)
  functional_hosts()            vars named *api/cdn/image/img/static/media/asset/base*,
                                plus any http(s):// literal (incl. https://host$template)
  replaced_hosts()              new-side host of .replace(old, "host") image-URL rewrites
        ▼
normalize_host() — strip scheme/path/query/port, lowercase,
                   reject non-hosts (HOST_RE) and file-extension values
                   (www. is stripped in collect_domain_suffixes(), NOT in normalize_host())
        ▼
is_excluded() — drop GENERIC_INFRASTRUCTURE (CDNs/shared infra, e.g.
                google.com, cloudfront.net, jsdelivr.net, wordpress.com and
                subdomains) and EXPLICIT_EXCLUSIONS (kotatsu.intercept,
                sceneario.com); also drops *.intercept
        ▼
deduplicate_suffixes() — keep only shortest covering suffix
                         (zinmanga.net makes a.zinmanga.net redundant)
        ▼
write_rule_provider()       → manga.yaml  {"payload": ["+.domain", …]}, sorted
write_mrs_rule_provider()   → manga.mrs   mihomo convert-ruleset domain yaml …
```

Consumers reference `manga.yaml`/`manga.mrs` as Mihomo rule-providers; this repo
contains no Mihomo config.

## Key Directories

- `.` (root) — `generate_manga_yaml.py`, generated `manga.yaml` / `manga.mrs`, `LICENSE`.
- `.github/workflows/` — `update-manga-rules.yml`, the only CI.

## Development Commands

Regenerate both providers (needs a `kotatsu-parsers-redo` checkout and a `mihomo` binary):

```bash
uv run generate_manga_yaml.py \
    --source-root /path/to/kotatsu-parsers-redo \
    --mihomo /path/to/mihomo
# optional: --output <yaml> --mrs-output <mrs>
# defaults: manga.yaml / manga.mrs beside the script
```

- `--source-root` and `--mihomo` are required. Exit 1 (stderr) on: missing parser
  dir, missing mihomo binary, zero domains extracted, `--output` == `--mrs-output`,
  or MRS conversion failure.
- Success prints `Wrote <N> domain suffixes to <path>` per output.
- CI does exactly this weekly (`cron: "17 4 * * 1"`) plus `workflow_dispatch`,
  then auto-commits `manga.yaml manga.mrs` as `github-actions[bot]`
  (`chore: update manga Mihomo rule providers`) only if the diff is non-empty.

## Code Conventions & Common Patterns

- Python ≥3.10, typed signatures, one-line docstring per function.
- Regexes are module-level `UPPER_SNAKE` compiled constants named for what they
  match (`HOST_RE`, `CONFIG_KEY_DOMAIN_RE`, …); policy sets are `frozenset`
  (`GENERIC_INFRASTRUCTURE`, `EXPLICIT_EXCLUSIONS`), name fragments a tuple
  (`FUNCTIONAL_NAME_FRAGMENTS`).
- Immutable/deterministic pipeline: generators (`Iterator[str]`), `set`
  accumulation, sources read in sorted order, domains sorted before output.
  Keep ordering deterministic or weekly bot commits churn.
- Error handling lives in `main()`: validate inputs, print to stderr, return 1;
  `write_mrs_rule_provider` uses `subprocess.run(..., check=True)`. No
  exceptions-for-control-flow beyond `ValueError` in `parenthesized_content`.
- Extraction is regex-based and fragile: upstream parser refactors (renamed
  constants, new constructor shapes, domains moved out of `ConfigKey.Domain`)
  silently change the domain set. The weekly diff is the only regression signal.
- Exclusions are policy, not bugs: broad infra serves unrelated apps and must not
  be routed as "manga". Widen/narrow coverage only by editing
  `GENERIC_INFRASTRUCTURE` / `EXPLICIT_EXCLUSIONS` / `FUNCTIONAL_NAME_FRAGMENTS`.
- Partial-write hazard: YAML is written before MRS conversion; a failed
  `mihomo convert-ruleset` leaves `manga.yaml` new and `manga.mrs` stale.
  Verify both outputs after any run.

## Important Files

| Path | Role |
|---|---|
| `generate_manga_yaml.py` | Sole code. CLI in `parse_arguments()`, orchestration in `main()`. |
| `manga.yaml` | **Generated** — `payload:` list of `+.domain` entries. Never hand-edit. |
| `manga.mrs` | **Generated** binary MRS form (~11.6 KB). Opaque; never read/edit as text. |
| `.github/workflows/update-manga-rules.yml` | Weekly regeneration + auto-commit; actions pinned by full SHA, upstream checkout `persist-credentials: false`. |
| `LICENSE` | MIT, © 2025 Shagit Ziganshin. |

## Runtime/Tooling Preferences

- `uv` with PEP 723 inline metadata (`generate_manga_yaml.py:1-8`): shebang
  `#!/usr/bin/env -S uv run --script`, `requires-python >=3.10`, sole dependency
  `PyYAML>=6.0,<7`. No `pyproject.toml`, lockfile, or requirements file — keep it that way.
- External binary: `mihomo` (`MetaCubeX/mihomo`) for YAML→MRS conversion.
  CI uses Python 3.11 via `astral-sh/setup-uv` on `ubuntu-latest`.
- Upstream input: `Kotatsu-Redo/kotatsu-parsers-redo` sources only (no compile).

## Testing & QA

There is **no test infrastructure**: no framework, test files, fixtures, lint/typecheck
config, or CI test step — and no command for any of these exists. Do not claim or
invent a test/lint command.

De facto QA:

1. Runtime guards in `main()` (see Development Commands) — notably refusing to emit
   an empty provider.
2. The weekly CI regeneration: a non-zero exit fails the workflow; otherwise the
   bot commits only real diffs (`git diff --quiet -- manga.yaml manga.mrs`).

To verify a generator change manually: run it against a real
`kotatsu-parsers-redo` checkout, then diff `manga.yaml` — every added/removed
domain should be explainable by the extraction/filter rule you touched. Treat
unexpected churn as a bug in the heuristic, not noise.
