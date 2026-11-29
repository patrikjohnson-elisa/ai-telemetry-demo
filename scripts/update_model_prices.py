#!/usr/bin/env python3
"""Build the model price table, upload it to OpenObserve, and check it against reported credits.

GitHub Copilot prices come from the git history of GitHub's published price
table, so they are dated. The other pricing routes use today's prices from
models.dev, valid for all time. See docs/model-prices.md.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
import time
import tomllib
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests
import yaml


REPO_ROOT = Path(__file__).resolve().parent.parent
PRICES_CSV = REPO_ROOT / "data/model_prices.csv"
OVERRIDES = REPO_ROOT / "data/model_price_overrides.toml"
DEFAULT_URL = os.environ.get("OPENOBSERVE_URL", "http://localhost:5080")
DEFAULT_USER = os.environ.get("OPENOBSERVE_USER", "root@example.com")
DEFAULT_ORG = "default"
TABLE_NAME = "model_prices"

GITHUB_REPO = "github/docs"
GITHUB_PRICES_PATH = "data/tables/copilot/models-and-pricing.yml"
MODELS_DEV_URL = "https://models.dev/api.json"

COPILOT = "github-copilot"
# models.dev provider -> model ID prefixes to keep (None keeps all)
COMPARISON_ROUTES: dict[str, tuple[str, ...] | None] = {
    "anthropic": None,
    "openai": None,
    "google": None,
    "openrouter": ("anthropic/", "openai/", "google/"),
}

# Copilot billed premium requests until usage-based billing started.
BILLING_START = int(datetime(2026, 6, 1, tzinfo=timezone.utc).timestamp() * 1_000_000)
OPEN = 2**63 - 1
PRICE_FIELDS = ("input", "cache_read", "cache_write", "output")
COLUMNS = (
    "pricing", "model", "valid_from", "valid_to", "min_input_tokens", "max_input_tokens",
    *PRICE_FIELDS, "estimate", "source",
)


@dataclass(frozen=True)
class Price:
    pricing: str
    model: str
    valid_from: int
    valid_to: int
    min_input_tokens: int
    max_input_tokens: int
    input: float
    cache_read: float
    cache_write: float
    output: float
    estimate: bool
    source: str


# Model keys

def model_key(model_id: str) -> str:
    """The github-copilot form of a model ID or display name, e.g. claude-opus-5.5."""
    key = re.sub(r"\[\^[^\]]*\]", "", model_id)
    key = key.replace("(fast mode)", "fast").replace("(preview)", "")
    key = "-".join(key.lower().split())
    key = key.rsplit("/", 1)[-1]
    key = re.sub(r"-(\d{8}|\d{4}-\d{2}-\d{2})$", "", key)
    key = re.sub(r"-preview$", "", key)
    return re.sub(r"(?<=-\d)-(?=\d(?:-|$))", ".", key)


# GitHub Copilot price history

def parse_price(value: Any) -> float | None:
    if value is None or value == "Not applicable":
        return None
    match = re.fullmatch(r"\$(\d+(?:\.\d+)?)", str(value).strip())
    if not match:
        raise ValueError(f"Unexpected price {value!r}")
    return float(match.group(1))


def parse_threshold(value: Any) -> tuple[int, int]:
    """Input token band [min, max) for a threshold such as '≤ 272K' or '> 272K'."""
    if value is None or value == "Not applicable":
        return 0, OPEN
    match = re.fullmatch(r"([≤>])\s*(\d+)K", str(value).strip())
    if not match:
        raise ValueError(f"Unexpected threshold {value!r}")
    limit = int(match.group(2)) * 1000 + 1
    return (0, limit) if match.group(1) == "≤" else (limit, OPEN)


def copilot_snapshot(entries: list[dict[str, Any]]) -> dict[str, dict[tuple[int, int], tuple]]:
    """Prices per model key and input token band in one version of GitHub's table."""
    snapshot: dict[str, dict[tuple[int, int], tuple]] = {}
    for entry in entries:
        key = model_key(entry["model"])
        band = parse_threshold(entry.get("threshold"))
        prices = (
            parse_price(entry.get("input")), parse_price(entry.get("cached_input")),
            parse_price(entry.get("cache_write")), parse_price(entry.get("output")),
        )
        bands = snapshot.setdefault(key, {})
        if bands.get(band, prices) != prices:
            raise ValueError(f"Conflicting prices for {key} {band}")
        bands[band] = prices
    return snapshot


def timestamp_us(iso: str) -> int:
    return int(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp() * 1_000_000)


def copilot_history(commits: list[dict[str, Any]], backdates: list[dict[str, Any]]) -> list[Price]:
    """Dated rows from every version of GitHub's table, given oldest first as {sha, date, entries}.

    A version applies from its commit time. VS Code's reported credits switch
    to new prices after the commit, not at the start of the day.
    """
    versions: dict[str, list[list]] = {}
    for commit in commits:
        start = timestamp_us(commit["date"])
        for key, bands in copilot_snapshot(commit["entries"]).items():
            history = versions.setdefault(key, [])
            if history and history[-1][2] == bands:
                continue
            if history and history[-1][0] >= start:
                history.pop()
            history.append([start, commit["sha"], bands])

    for rule in backdates:
        field = PRICE_FIELDS.index(rule["field"])
        for key in rule["models"]:
            history = versions[key]
            fixed = next(bands for start, sha, bands in history if sha.startswith(rule["commit"]))
            for version in history:
                if version[1].startswith(rule["commit"]):
                    break
                version[2] = {
                    band: tuple(fixed[band][field] if i == field and value is None else value for i, value in enumerate(prices))
                    if band in fixed else prices
                    for band, prices in version[2].items()
                }

    rows = []
    for key, history in versions.items():
        for i, (start, sha, bands) in enumerate(history):
            valid_from = 0 if i == 0 else start
            valid_to = history[i + 1][0] if i + 1 < len(history) else OPEN
            for (low, high), prices in bands.items():
                row = Price(
                    COPILOT, key, valid_from, valid_to, low, high,
                    *(value or 0.0 for value in prices),
                    estimate=False, source=f"github/docs@{sha[:9]}",
                )
                rows.extend(split_at_billing_start(row))
    return rows


def split_at_billing_start(row: Price) -> list[Price]:
    if row.valid_to <= BILLING_START:
        return [replace(row, estimate=True)]
    if row.valid_from >= BILLING_START:
        return [row]
    return [replace(row, valid_to=BILLING_START, estimate=True), replace(row, valid_from=BILLING_START)]


def fetch_github_history(session: requests.Session) -> list[dict[str, Any]]:
    url = f"https://api.github.com/repos/{GITHUB_REPO}/commits"
    params: dict[str, Any] | None = {"path": GITHUB_PRICES_PATH, "per_page": 100}
    listed = []
    while url:
        response = session.get(url, params=params, timeout=60)
        response.raise_for_status()
        listed.extend(response.json())
        url, params = response.links.get("next", {}).get("url"), None

    commits = []
    for item in sorted(listed, key=lambda item: item["commit"]["committer"]["date"]):
        raw = f"https://raw.githubusercontent.com/{GITHUB_REPO}/{item['sha']}/{GITHUB_PRICES_PATH}"
        response = session.get(raw, timeout=60)
        response.raise_for_status()
        commits.append({
            "sha": item["sha"],
            "date": item["commit"]["committer"]["date"],
            "entries": yaml.safe_load(response.text),
        })
    return commits


# Other routes at today's prices

def tier_rows(pricing: str, key: str, cost: dict[str, Any], source: str) -> list[Price]:
    base = tuple(float(cost.get(field) or 0.0) for field in PRICE_FIELDS)
    tiers = sorted(cost.get("tiers") or [], key=lambda tier: tier["tier"]["size"])
    limits = [0, *(tier["tier"]["size"] + 1 for tier in tiers), OPEN]
    prices = [base, *(
        tuple(float(tier[field]) if tier.get(field) is not None else base[i] for i, field in enumerate(PRICE_FIELDS))
        for tier in tiers
    )]
    return [
        Price(pricing, key, 0, OPEN, limits[i], limits[i + 1], *prices[i], estimate=False, source=source)
        for i in range(len(prices))
    ]


def models_dev_rows(api: dict[str, Any]) -> tuple[list[Price], list[str]]:
    """Rows for the comparison routes, and warnings about prices the table can't represent."""
    rows, warnings = [], []
    for pricing, prefixes in COMPARISON_ROUTES.items():
        chosen: dict[str, tuple[str, dict[str, Any]]] = {}
        for model_id, model in sorted(api[pricing]["models"].items(), key=lambda item: (len(item[0]), item[0])):
            cost = model.get("cost") or {}
            if cost.get("input") is None or ":" in model_id or (prefixes and not model_id.startswith(prefixes)):
                continue
            key = model_key(model_id)
            if key in chosen:
                if comparable(chosen[key][1]) != comparable(cost):
                    warnings.append(f"{pricing}: {model_id} and {chosen[key][0]} differ, kept {chosen[key][0]}")
                continue
            chosen[key] = (model_id, cost)
            if cost.get("reasoning") is not None and cost["reasoning"] != cost.get("output"):
                warnings.append(f"{pricing}: {model_id} prices reasoning at {cost['reasoning']}, output at {cost.get('output')}")
        for key, (model_id, cost) in chosen.items():
            rows.extend(tier_rows(pricing, key, cost, f"models.dev {pricing}/{model_id}"))
    return rows, warnings


def comparable(cost: dict[str, Any]) -> tuple:
    return tuple(cost.get(field) for field in (*PRICE_FIELDS, "tiers"))


def fetch_models_dev(session: requests.Session) -> dict[str, Any]:
    response = session.get(MODELS_DEV_URL, timeout=60)
    response.raise_for_status()
    return response.json()


# Overrides and output

def apply_overrides(rows: list[Price], overrides: dict[str, Any]) -> list[Price]:
    for entry in overrides.get("prices", []):
        replaced = {(entry["pricing"], model) for model in entry["models"]}
        rows = [row for row in rows if (row.pricing, row.model) not in replaced]
        rows.extend(
            Price(
                entry["pricing"], model, 0, OPEN, 0, OPEN,
                *(float(entry[field]) for field in PRICE_FIELDS),
                estimate=False, source=f"override: {entry['note']}",
            )
            for model in entry["models"]
        )

    known = {row.model for row in rows}
    for alias, key in overrides.get("aliases", {}).items():
        if key not in known:
            raise ValueError(f"Alias {alias} points to {key}, which has no price")
        rows.extend(replace(row, model=alias) for row in rows if row.model == key)
    return sorted(rows, key=lambda row: (row.pricing, row.model, row.valid_from, row.min_input_tokens))


def check_overlaps(rows: list[Price]) -> None:
    """Fail if two rows could price the same call, which would double count it in a join."""
    groups: dict[tuple[str, str], list[Price]] = {}
    for row in rows:
        groups.setdefault((row.pricing, row.model), []).append(row)
    for (pricing, model), group in groups.items():
        for i, a in enumerate(group):
            for b in group[i + 1:]:
                if (a.valid_from < b.valid_to and b.valid_from < a.valid_to
                        and a.min_input_tokens < b.max_input_tokens and b.min_input_tokens < a.max_input_tokens):
                    raise ValueError(f"Overlapping prices for {pricing} {model}: {a} and {b}")


def write_csv(rows: list[Price], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(COLUMNS)
        for row in rows:
            writer.writerow([
                row.pricing, row.model, row.valid_from, row.valid_to, row.min_input_tokens, row.max_input_tokens,
                *(f"{getattr(row, field):g}" for field in PRICE_FIELDS),
                str(row.estimate).lower(), row.source,
            ])


def build(path: Path) -> list[str]:
    session = requests.Session()
    if token := os.environ.get("GITHUB_TOKEN"):
        session.headers["Authorization"] = f"Bearer {token}"
    overrides = tomllib.loads(OVERRIDES.read_text())

    rows = copilot_history(fetch_github_history(session), overrides.get("backdate", []))
    comparison, warnings = models_dev_rows(fetch_models_dev(session))
    rows = apply_overrides(rows + comparison, overrides)
    check_overlaps(rows)

    write_csv(rows, path)
    return warnings


# OpenObserve

def upload(session: requests.Session, url: str, org: str, path: Path) -> None:
    with path.open("rb") as handle:
        response = session.post(
            f"{url.rstrip('/')}/api/{org}/enrichment_tables/{TABLE_NAME}",
            params={"append": "false"},
            files={"file": (path.name, handle, "text/csv")},
            timeout=60,
        )
    if not response.ok:
        raise RuntimeError(f"Upload failed ({response.status_code}): {response.text}")


CHECK_SQL = """
SELECT day, model, count(*) AS calls, count(priced) AS priced,
       SUM(CASE WHEN ABS(expected - nano) <= GREATEST(1e6, nano * 1e-4) THEN 1 ELSE 0 END) AS exact,
       SUM(CASE WHEN ABS(expected - nano) > GREATEST(1e6, nano * 1e-4) AND reported_writes = 0 AND write_extra > 0
                 AND ROUND((nano - expected) / write_extra) BETWEEN 0 AND uncached
                 AND ABS(nano - expected - ROUND((nano - expected) / write_extra) * write_extra) <= GREATEST(1e6, nano * 1e-4)
            THEN 1 ELSE 0 END) AS with_writes,
       SUM(nano) / 1e9 AS reported_credits, SUM(expected) / 1e9 AS table_credits
FROM (
  SELECT date_trunc('day', to_timestamp_micros(r._timestamp)) AS day, r.model, r.nano, p.model AS priced,
         r.input - r.cache_read - r.cache_write AS uncached, r.cache_write AS reported_writes,
         (CAST(p.cache_write AS DOUBLE) - CAST(p.input AS DOUBLE)) * 100000 AS write_extra,
         (  (r.input - r.cache_read - r.cache_write) * CAST(p.input AS DOUBLE)
          + r.cache_read * CAST(p.cache_read AS DOUBLE)
          + r.cache_write * CAST(p.cache_write AS DOUBLE)
          + r.output * CAST(p.output AS DOUBLE)) * 100000 AS expected
  FROM (
    SELECT _timestamp,
           COALESCE(gen_ai_response_model, gen_ai_request_model) AS model,
           CAST(copilot_chat_copilot_usage_nano_aiu AS DOUBLE) AS nano,
           COALESCE(CAST(gen_ai_usage_input_tokens AS BIGINT), 0) AS input,
           COALESCE(CAST(gen_ai_usage_cache_read_input_tokens AS BIGINT), 0) AS cache_read,
           COALESCE(CAST(gen_ai_usage_cache_creation_input_tokens AS BIGINT), 0) AS cache_write,
           COALESCE(CAST(gen_ai_usage_output_tokens AS BIGINT), 0) AS output
    FROM vscode_copilot_raw
    WHERE gen_ai_operation_name = 'chat' AND copilot_chat_copilot_usage_nano_aiu IS NOT NULL
  ) r
  LEFT JOIN enrich.model_prices p
    ON p.pricing = 'github-copilot' AND r.model = p.model
   AND r._timestamp >= CAST(p.valid_from AS BIGINT) AND r._timestamp < CAST(p.valid_to AS BIGINT)
   AND r.input >= CAST(p.min_input_tokens AS BIGINT) AND r.input < CAST(p.max_input_tokens AS BIGINT)
)
GROUP BY day, model
ORDER BY day, model
"""


def check(session: requests.Session, url: str, org: str, days: int) -> list[dict[str, Any]]:
    """Price VS Code calls with the uploaded table and compare to the credits VS Code reported."""
    now = int(time.time() * 1_000_000)
    body = {"query": {
        "sql": CHECK_SQL,
        "start_time": max(BILLING_START, now - days * 24 * 60 * 60 * 1_000_000),
        "end_time": now,
        "size": 10_000,
    }}
    response = session.post(f"{url.rstrip('/')}/api/{org}/_search?type=traces", json=body, timeout=120)
    if not response.ok:
        raise RuntimeError(f"Check failed ({response.status_code}): {response.text}")
    return response.json().get("hits", [])


def print_check(hits: list[dict[str, Any]]) -> None:
    print(f"{'day':<11} {'model':<28} {'calls':>6} {'priced':>6} {'exact':>6} {'writes':>6} {'reported':>10} {'table':>10}")
    for hit in hits:
        day = datetime.fromtimestamp(hit["day"] / 1_000_000, timezone.utc).date() if isinstance(hit["day"], int) else str(hit["day"])[:10]
        flag = "" if hit["exact"] + hit["with_writes"] == hit["calls"] else "  <-"
        print(
            f"{day!s:<11} {hit['model']:<28} {hit['calls']:>6} {hit['priced']:>6} {hit['exact']:>6} {hit['with_writes']:>6} "
            f"{hit['reported_credits']:>10.2f} {(hit['table_credits'] or 0):>10.2f}{flag}"
        )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("build", "upload", "check"))
    parser.add_argument("--csv", type=Path, default=PRICES_CSV)
    parser.add_argument("--days", type=int, default=400, help="check: how far back to compare")
    parser.add_argument("--url", default=DEFAULT_URL)
    parser.add_argument("--org", default=DEFAULT_ORG)
    parser.add_argument("--username", default=DEFAULT_USER)
    parser.add_argument("--password-env", default="OPENOBSERVE_PASSWORD")
    args = parser.parse_args()

    if args.command == "build":
        for warning in build(args.csv):
            print(f"warning: {warning}", file=sys.stderr)
        print(f"Wrote {args.csv}")
        return 0

    password = os.environ.get(args.password_env)
    if not password:
        raise SystemExit(f"Set {args.password_env} before running this command")
    session = requests.Session()
    session.auth = (args.username, password)
    if args.command == "upload":
        upload(session, args.url, args.org, args.csv)
        print(f"Uploaded {args.csv} as enrichment table {TABLE_NAME}")
    else:
        print_check(check(session, args.url, args.org, args.days))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (requests.RequestException, RuntimeError, ValueError) as error:
        print(error, file=sys.stderr)
        raise SystemExit(1)
