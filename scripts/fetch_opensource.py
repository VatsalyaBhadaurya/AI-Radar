"""Discover fresh, unclaimed GitHub issues you can contribute to.

Uses the GitHub GraphQL `search(type: ISSUE)` endpoint: one request returns the
issue plus its repo (stars, pushedAt, language), labels, comment/reaction counts
and assignee count - everything the scorer needs, far cheaper on rate limits
than REST per-item lookups. GraphQL requires authentication, so this needs a
GITHUB_TOKEN / GH_TOKEN; without one it warns and returns nothing (the pipeline
degrades gracefully, like every other source).

The query itself enforces the "latest + unseen + unsolved" guarantees:
  is:issue is:open archived:false no:assignee -linked:pr created:>=<window>
and a comment ceiling. Output: raw issue records -> data/_work/opensource_raw.json
"""
from __future__ import annotations

import os
import sys
import time
from datetime import timedelta

import requests

from common import WORK_DIR, ensure_dirs, load_opensource_config, now_utc, write_json

REQUEST_TIMEOUT = 25
USER_AGENT = "ai-engineering-radar/1.0 (+https://github.com/)"
GRAPHQL_API = "https://api.github.com/graphql"

GITHUB_TOKEN = (os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or "").strip()

# One GraphQL query returns everything we score on, in a single round-trip.
_ISSUE_QUERY = """
query($q: String!, $first: Int!) {
  search(query: $q, type: ISSUE, first: $first) {
    nodes {
      ... on Issue {
        title
        bodyText
        url
        number
        createdAt
        updatedAt
        comments { totalCount }
        reactions { totalCount }
        labels(first: 12) { nodes { name } }
        assignees { totalCount }
        repository {
          nameWithOwner
          url
          stargazerCount
          pushedAt
          isArchived
          primaryLanguage { name }
        }
      }
    }
  }
}
"""


def _headers() -> dict:
    return {
        "User-Agent": USER_AGENT,
        "Authorization": f"Bearer {GITHUB_TOKEN}",
        "Accept": "application/json",
    }


def _run_search(query_str: str, first: int) -> list[dict]:
    """Execute one GraphQL issue search; return issue nodes (never raises)."""
    try:
        resp = requests.post(
            GRAPHQL_API,
            json={"query": _ISSUE_QUERY, "variables": {"q": query_str, "first": first}},
            headers=_headers(),
            timeout=REQUEST_TIMEOUT,
        )
        resp.raise_for_status()
        payload = resp.json()
    except Exception as exc:  # noqa: BLE001 - keep pipeline alive on any failure
        print(f"  [warn] open-source search failed ({query_str!r}): {exc}", file=sys.stderr)
        return []
    if payload.get("errors"):
        print(f"  [warn] open-source search GraphQL errors ({query_str!r}): "
              f"{payload['errors'][:1]}", file=sys.stderr)
        return []
    nodes = (((payload.get("data") or {}).get("search") or {}).get("nodes")) or []
    return [n for n in nodes if n]  # GraphQL yields {} for non-Issue results


def _base_qualifiers(cfg: dict) -> str:
    since = (now_utc() - timedelta(days=cfg.get("max_age_days", 45))).strftime("%Y-%m-%d")
    parts = ["is:issue", "is:open", "archived:false", f"created:>={since}"]
    if cfg.get("require_unassigned", True):
        parts.append("no:assignee")
    if cfg.get("exclude_linked_pr", True):
        parts.append("-linked:pr")
    max_comments = cfg.get("max_comments")
    if max_comments is not None:
        parts.append(f"comments:<={max_comments}")
    return " ".join(parts)


def _to_record(node: dict, found_via: str) -> dict | None:
    repo = node.get("repository") or {}
    if repo.get("isArchived"):
        return None
    url = node.get("url")
    if not url:
        return None
    labels = [lbl["name"] for lbl in ((node.get("labels") or {}).get("nodes") or []) if lbl.get("name")]
    lang = (repo.get("primaryLanguage") or {}).get("name") or ""
    return {
        "id": url,
        "title": (node.get("title") or "").strip(),
        # Truncated plain-text body: gives relevance real signal for domain-wide
        # hits (where the match is in the body, not the title).
        "body": (node.get("bodyText") or "").strip()[:600],
        "url": url,
        "number": node.get("number"),
        "repo": repo.get("nameWithOwner") or "",
        "repo_url": repo.get("url") or "",
        "stars": repo.get("stargazerCount", 0) or 0,
        "language": lang,
        "created_at": node.get("createdAt"),
        "updated_at": node.get("updatedAt"),
        "repo_pushed_at": repo.get("pushedAt"),
        "comments": (node.get("comments") or {}).get("totalCount", 0) or 0,
        "reactions": (node.get("reactions") or {}).get("totalCount", 0) or 0,
        "assignees": (node.get("assignees") or {}).get("totalCount", 0) or 0,
        "labels": labels,
        "found_via": found_via,
    }


def fetch_curated(cfg: dict, base: str) -> list[dict]:
    src = cfg.get("curated", {})
    if not src.get("enabled", True):
        return []
    repos = cfg.get("curated_repos", [])[: src.get("max_repos", 12)]
    per_repo = src.get("per_repo", 8)
    out: list[dict] = []
    for repo in repos:
        query = f"repo:{repo} {base} sort:created-desc"
        for node in _run_search(query, per_repo):
            rec = _to_record(node, "curated")
            if rec:
                out.append(rec)
        time.sleep(0.7)
    return out


def fetch_domain(cfg: dict, base: str) -> list[dict]:
    src = cfg.get("domain", {})
    if not src.get("enabled", True):
        return []
    terms = cfg.get("search_terms", [])[: src.get("max_queries", 6)]
    per_query = src.get("per_query", 12)
    out: list[dict] = []
    for term in terms:
        query = f"{term} {base} sort:created-desc"
        for node in _run_search(query, per_query):
            rec = _to_record(node, "domain")
            if rec:
                out.append(rec)
        time.sleep(0.7)
    return out


def fetch_all(cfg: dict) -> list[dict]:
    if not GITHUB_TOKEN:
        print("  [warn] no GITHUB_TOKEN/GH_TOKEN set - the GitHub GraphQL API "
              "requires auth, so Open-Source Radar is skipped this run.", file=sys.stderr)
        return []
    base = _base_qualifiers(cfg)
    issues: list[dict] = []
    print("  searching curated repos ...")
    issues.extend(fetch_curated(cfg, base))
    print(f"    -> {len(issues)} issues")
    before = len(issues)
    print("  searching domain-wide ...")
    issues.extend(fetch_domain(cfg, base))
    print(f"    -> {len(issues) - before} issues")
    return issues


def main() -> None:
    ensure_dirs()
    cfg = load_opensource_config()
    issues = fetch_all(cfg)
    write_json(WORK_DIR / "opensource_raw.json", issues)
    print(f"Wrote {len(issues)} raw open-source issue records")


if __name__ == "__main__":
    main()
