# Model prices

`data/model_prices.csv` holds per-token prices for each model on each pricing
route. Dashboards join it as the OpenObserve enrichment table
`model_prices`, and scripts can read the CSV directly.

The main use is putting tokens in perspective, not exact billing:

- `github-copilot` prices actual usage. Its prices are dated, because Copilot
  rates change (e.g. the GPT-5.6 Sol promotion in August 2026).
- `anthropic`, `openai`, `google`, and `openrouter` are for comparisons, such
  as what similar work would cost on another route. They use today's prices
  for all time.

```bash
uv run scripts/update_model_prices.py build                    # rewrite the CSV
uv run --env-file .env scripts/update_model_prices.py upload   # replace the enrichment table
uv run --env-file .env scripts/update_model_prices.py check    # compare with VS Code's credits
```

`build` lists the price file's commits with one GitHub API call. Set
`GITHUB_TOKEN` (e.g. `GITHUB_TOKEN=$(gh auth token)`) if it hits the rate
limit for anonymous requests.

Upload the table before deploying dashboards that use it. Otherwise their
panels fail with "stream not found".

<br>

## Columns

| Column | Meaning |
|---|---|
| `pricing` | Pricing route: `github-copilot`, `anthropic`, `openai`, `google`, `openrouter` |
| `model` | Model key, see below |
| `valid_from`, `valid_to` | Validity as epoch microseconds, `valid_from ≤ t < valid_to` |
| `min_input_tokens`, `max_input_tokens` | Input token band, `min ≤ input < max` |
| `input`, `cache_read`, `cache_write`, `output` | USD per million tokens |
| `estimate` | `true` where the route didn't bill per token, see below |
| `source` | Where the row came from |

`9223372036854775807` (the largest BIGINT) means "open" in the range columns.
Rows of one model never overlap, so a join matches at most one row per call.

OpenObserve returns all enrichment table columns as strings, so cast them:

```sql
LEFT JOIN enrich.model_prices p
  ON p.pricing = 'github-copilot' AND a.ai_model = p.model
 AND a._timestamp >= CAST(p.valid_from AS BIGINT) AND a._timestamp < CAST(p.valid_to AS BIGINT)
 AND input_tokens >= CAST(p.min_input_tokens AS BIGINT) AND input_tokens < CAST(p.max_input_tokens AS BIGINT)
```

`input_tokens` here is all input, including cache reads and writes.
`count(p.model)` next to `count(*)` shows calls without a price.

<br>

## Token types

- `input` is uncached input only. Cache reads and cache writes have their own
  prices.
- There is no reasoning price. Reasoning is billed as output, so price
  output plus reasoning tokens at `output`, as each source counts them (see
  "Comparable token counts" in [dashboards.md](dashboards.md)). `build` warns
  if a comparison route prices reasoning differently from output.
- Long-context tiers are separate bands. When the input is over the
  threshold, the whole request, all token types, is priced at the tier's
  rates, and the threshold counts all input including cache. Anthropic,
  OpenAI, Google, and OpenRouter document it like this. GitHub doesn't say,
  so for `github-copilot` it is unverified: no VS Code call has crossed a
  threshold yet.

<br>

## Model keys

Every route uses the `github-copilot` form of the model ID, e.g.
`claude-opus-5.5`:

1. Remove footnote markers (`GPT-5.6 Sol[^promo]`), and `(preview)`. Turn
   `(fast mode)` into `fast`.
2. Lowercase, and join words with dashes: `Claude Opus 5.5` becomes
   `claude-opus-5.5`.
3. Remove a vendor prefix (`anthropic/claude-opus-5.5`), a date suffix
   (`-20251001`, `-2024-07-18`), and `-preview`.
4. Turn dashes between single-digit version numbers into dots:
   `claude-opus-5-5` becomes `claude-opus-5.5`.

If two IDs on a route give the same key, the shortest ID wins, and `build`
warns if their prices differ.

The tools sometimes report other IDs, e.g. VS Code reports
`claude-haiku-4-5-20251001`. Dashboards join on the reported ID, so such
IDs are listed as aliases in the override file and get a copy of their key's
rows.

<br>

## Sources

### github-copilot

GitHub publishes Copilot's prices in
[Models and pricing](https://docs.github.com/en/copilot/reference/copilot-billing/models-and-pricing),
generated from `data/tables/copilot/models-and-pricing.yml` in
[github/docs](https://github.com/github/docs). `build` reads every version of
that file from the git history. Each version applies from its commit time:
VS Code's reported credits switch to new prices after the commit, even when
the commit title names an earlier day. A model's first price also applies
before it was published, and a model removed from the file keeps its last
price.

Copilot billed premium requests, not tokens, until 2026-06-01. Rows before
then use the first published token prices anyway and have `estimate = true`.
Show these costs as estimates.

### Other routes

Today's prices from [models.dev](https://models.dev/api.json), valid for all
time. OpenRouter is limited to Anthropic, OpenAI, and Google models. Models
that disappear from models.dev need their last known price in the override
file.

### Overrides

`data/model_price_overrides.toml`:

- `aliases`: reported model IDs that differ from the key
- `backdate`: a price GitHub added later as a documentation fix, applied to
  earlier versions where it was missing
- `prices`: rows that replace a model's prices for all time, e.g. models that
  are free in Copilot (next edit suggestions, `gpt-4o-mini`)

<br>

## Checking against reported credits

VS Code reports the GitHub AI credits each call consumed
(`copilot_chat_copilot_usage_nano_aiu`, one credit is $0.01). `check` prices
VS Code calls since 2026-06-01 with the uploaded table, and lists per day and
model how many calls match exactly.

VS Code reports no cache writes for OpenAI models, but GitHub charges them.
The `writes` column counts calls that match once a whole number of the
uncached input tokens is priced as cache writes. Token-based costs for these
models are therefore too low; see "Known gaps".

Rows marked `<-` have calls that match neither way. In November 2026 these
were:

- 25 GPT-5.6 Sol calls on 2026-08-31 and 09-01 without a context size, which
  fit no price. Probably bad credit values.
- One Claude Sonnet 5 call on 2026-09-07.

<br>

## Known gaps

- OpenAI cache writes are missing from VS Code's token counts, so pricing
  them from tokens is low by roughly the difference between the cache write
  and input price.
- GitHub's long-context rule is unverified, see "Token types".
- Comparison routes ignore price history.
