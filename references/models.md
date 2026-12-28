# Model choice

The allow-list lives in `scripts/vlib/config.py`. Each model has exactly one endpoint tag, and every
request sets `provider.only` to that tag with `allow_fallbacks: false`, so a call either reaches the
pin or fails.

`models` prints each pin, whether it is listed in OpenRouter's endpoint catalog, that endpoint's
`health` flag (`0` is normal; nonzero is a provider-side status and usually means slow or failing
calls), live per-million-token prices, and image input support. `models --refresh` skips the
six-hour cache, and `models --json` also reports `structured_outputs`.

## Pins and prices

Captured on 2026-12-23 from `models --refresh`. Prices are the pinned endpoint's rate per million
tokens, in and out; `usage.cost` in the ledger stays the billed authority.

| model | pin | $/Mtok (in / out) | role |
| --- | --- | --- | --- |
| `openai/gpt-6.1-terra` | `openai/flex` | 0.50 / 2.50 | default for `look` and general checks: fast UI, screenshot, document, and coordinate reading |
| `meta/muse-ember-1.1` | `google-vertex/global` | 0.07 / 0.35 | ultra-cheap bulk passes, image triage, and figure checks; high throughput on Vertex |
| `google/gemini-4-hydrogen` | `google-ai-studio/flex` | 0.75 / 3.75 | fast Gemini 4 reading of charts, tables, and structured scenes |
| `google/gemini-helium` | `google-ai-studio/flex` | 0.75 / 3.75 | mid-tier Gemini on flex at the same price as Hydrogen |
| `google/gemini-4-neon` | `google-ai-studio/flex` | 1.50 / 7.50 | stronger Gemini 4 reader for dense layouts and subtle visual details |
| `google/gemini-4-carbon` | `google-ai-studio/flex` | 2.00 / 10.00 | high-capability Gemini 4 on flex for hard scenes, geometry, and comparisons |
| `google/gemini-4-argon` | `google-vertex/global` | 4.00 / 20.00 | top Gemini 4 reader; OpenRouter lists no flex endpoint for Argon, so pinned to Vertex global |
| `openai/gpt-6.2-sol` | `amazon-bedrock/global` | 2.00 / 10.00 | recent OpenAI mid-tier reader on Bedrock; use `--json` rather than `--schema` on this pin |
| `openai/gpt-6.3-astra` | `amazon-bedrock/global` | 8.00 / 40.00 | flagship OpenAI reader on Bedrock for hard reasoning, tie-breaks, and cross-family checks |

Every pin above answered the synthetic probe card on 2026-12-23 with `number_read=yes` and
`finish_reason=stop` ($0.0165 total across all 9 models).

### Choosing among tiers

- **Default daily driver:** `openai/gpt-6.1-terra` on `openai/flex` handles UI screenshots, charts,
  documents, and coordinates at about $0.0002 to $0.001 per low-effort call.
- **Bulk and triage:** `meta/muse-ember-1.1` on `google-vertex/global` costs roughly one-seventh as
  much as Terra per token and is fast on Vertex (about $0.0001 on the probe card), making it the
  first pick for large batch sweeps, frame triage, and cheap layout checks.
- **Gemini 4 flex ladder:** `google/gemini-4-hydrogen`, `google/gemini-helium`,
  `google/gemini-4-neon`, and `google/gemini-4-carbon` all run on `google-ai-studio/flex` at roughly
  half of standard rates. Step up from Hydrogen/Helium to Neon or Carbon when scenes are crowded or
  geometry matters.
- **Flagship and cross-family verification:** `google/gemini-4-argon` (`google-vertex/global`) and
  `openai/gpt-6.3-astra` (`amazon-bedrock/global`) are standard-tier endpoints without flex latency
  spikes. Pair one Gemini 4 model with one OpenAI model (`gpt-6.1-terra`, `gpt-6.2-sol`, or
  `gpt-6.3-astra`) in `panel` when you want two independent model families.

### Flex and endpoint caveats

- Flex latency varies widely: a flex call can finish in 1 to 4 s or queue for over a minute. Raise
  `--timeout` before calling a slow response a failure.
- `openai/gpt-6.2-sol` on `amazon-bedrock/global` advertises `structured_outputs: false` and does
  not accept `response_format` JSON schemas. Use `--json` (prompt-enforced JSON extraction) instead
  of `--schema` on that pin. All other 8 pins advertise `structured_outputs: true`.
- An unpinned request can silently route to a pricier endpoint; pinning keeps billing predictable.

## Provider behavior

- A pin that no longer exists returns HTTP 404 naming the providers still serving the model. That is
  the intended loud failure; run `models --refresh` and update `scripts/vlib/config.py` instead of
  widening the pin at call time.
- Account data policy can reject an endpoint that the catalog still advertises. Only a paid call
  reveals that, so run `probe` after changing account settings.
- A tag without a region segment matches that provider's regional siblings
  (`amazon-bedrock` covers `amazon-bedrock/us-east-1`, for instance). Use the region form
  (`amazon-bedrock/global`, `google-vertex/global`) to narrow it.
- Effort `none` is rejected by most pinned endpoints; `low` is the practical floor.

## Dated localization and script observations

Recorded in 2026-12 during multi-document coordinate localization and blind verification checks
(printed forms, tables, dense scans, and historical cursive):

- **`openai/gpt-6.1-terra`** (`openai/flex`): fast, low-cost everyday default for UI screenshots,
  printed documents, and tighter single-entry crops. Struggles on degraded cursive or historical
  script, where it can report false clipping or garbled characters.
- **`google/gemini-4-carbon`** (`google-ai-studio/flex`): stronger on wide multi-column tables,
  multi-field forms, and difficult handwriting at `--effort low`. Treat its readings as evidence
  rather than proof; independent runs on the same difficult word can return different spellings.
- **`meta/muse-ember-1.1`** (`google-vertex/global`): best value for bulk triage, frame sweeps, and
  simple layout checks, but prone to `finish_reason=length` truncation on dense coordinate JSON when
  given tight token caps and to coordinate drift on tall scans.
- **`openai/gpt-6.2-sol`** (`amazon-bedrock/global`): same listed per-token price as Carbon, but
  higher billed token usage in the observed seven-document pass, without more reliable wide-layout
  coverage.
- **Cross-family overlap is triage, not proof.** In that check, two models agreeing closely on a
  box still clipped at least one edge on a majority of the hard scans; verify high-stakes boxes
  blind rather than trusting overlap alone.

## Claims to distrust

These failure modes hold across vision model families, so treat them as limits of the task rather
than of a single model:

- **Compass headings.** Vision models routinely guess wildly wrong headings from outdoor photos.
  Supply sun position or a known bearing instead.
- **Light direction.** Models often reverse shadow direction in prose while pixels show the
  opposite. Measure shadow centroids or brightness gradients in Python instead.
- **Self-reported confidence.** Percentages a model assigns to its own answer are not calibrated.
- **Inventory length.** A longer object list can still omit the single feature a decision depends
  on. Ask directly for the feature you intend to check.
