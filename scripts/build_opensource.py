"""Merge, score, and rank discovered GitHub issues into "Open-Source Radar".

Input:  data/_work/opensource_raw.json (from fetch_opensource.py)
Output: a digest section dict + docs/data/opensource.json (full ranked list)

Scoring (all components normalized to [0, 1]):
    score = w_relevance    * relevance
          + w_freshness     * freshness
          + w_unseen        * unseen
          + w_approachable  * approachability
          + w_repo_health   * repo_health

The query (fetch_opensource) already guarantees open / unassigned / no-linked-PR
/ recent, so this ranks what survives and demotes anything surfaced recently
(docs/data/opensource_history.json) so the feed stays fresh day to day.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone

from common import (
    DATA_DIR, WORK_DIR, ensure_dirs, load_opensource_config, load_profile,
    load_taxonomy, now_utc, read_json, write_json,
)

HISTORY_PATH = DATA_DIR / "opensource_history.json"

# Log-scale ceiling for repo stars used as a light "worth it" signal.
STAR_SCALE = 50000
DOMAIN_MATCH_CAP = 4  # matched keywords for full relevance


def _parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    for fmt in ("%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(value, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def _age_days(value: str | None) -> float | None:
    dt = _parse_dt(value)
    if dt is None:
        return None
    return max(0.0, (now_utc() - dt).total_seconds() / 86400)


def _decay(age_days: float | None, half_life: float, default: float = 0.5) -> float:
    if age_days is None:
        return default
    return round(0.5 ** (age_days / half_life), 4)


def _keyword_matches(text: str, keywords: list) -> list:
    return [kw for kw in keywords if kw.lower() in text]


def _vocab(profile: dict, taxonomy: dict) -> list:
    raw = (
        profile.get("core_skills", [])
        + profile.get("domain_keywords", [])
        + taxonomy.get("priority_keywords", [])
    )
    seen, vocab = set(), []
    for kw in raw:
        low = kw.lower()
        if low not in seen:
            seen.add(low)
            vocab.append(kw)
    return vocab


def _issue_text(issue: dict) -> str:
    return " ".join([
        issue.get("title", ""),
        issue.get("body", ""),
        issue.get("repo", ""),
        issue.get("language", ""),
        " ".join(issue.get("labels", [])),
    ]).lower()


def _unseen(issue: dict) -> float:
    """Low discussion = unseen. Assignee/linked-PR already filtered upstream."""
    comments = issue.get("comments", 0) or 0
    reactions = issue.get("reactions", 0) or 0
    return round(0.6 * (0.5 ** (comments / 2.0)) + 0.4 * (0.5 ** (reactions / 5.0)), 4)


def _approachability(issue: dict, cfg: dict) -> float:
    labels = {lbl.lower() for lbl in issue.get("labels", [])}
    friendly = {lbl.lower() for lbl in cfg.get("friendly_labels", [])}
    unfriendly = {lbl.lower() for lbl in cfg.get("unfriendly_labels", [])}
    value = 0.4
    if labels & friendly:
        value = 1.0
    if labels & unfriendly and not (labels & friendly):
        value *= 0.25
    return round(value, 4)


def _language_bonus(issue: dict, cfg: dict) -> float:
    langs = {l.lower() for l in cfg.get("languages", [])}
    return 0.1 if (issue.get("language") or "").lower() in langs else 0.0


def _why(matched: list, issue: dict) -> str:
    bits = []
    if matched:
        bits.append(f"matches your stack ({', '.join(matched[:3])})")
    age = _age_days(issue.get("created_at"))
    if age is not None:
        bits.append(f"opened {int(age)}d ago" if age >= 1 else "opened today")
    comments = issue.get("comments", 0) or 0
    bits.append("unclaimed, no comments yet" if comments == 0 else f"unclaimed, {comments} comments")
    push_age = _age_days(issue.get("repo_pushed_at"))
    if push_age is not None and push_age <= 14:
        bits.append("active repo (recently pushed)")
    friendly = {lbl.lower() for lbl in issue.get("labels", [])} & {
        "good first issue", "good-first-issue", "help wanted", "help-wanted",
    }
    sentence = "This issue " + "; ".join(bits) + "."
    if friendly:
        sentence += " Flagged as contribution-friendly."
    return sentence


def score_issues(raw: list, cfg: dict, profile: dict, taxonomy: dict) -> list:
    weights = cfg["weights"]
    fresh_hl = cfg.get("freshness_half_life_days", 14)
    repo_hl = cfg.get("repo_active_half_life_days", 30)
    max_age = cfg.get("max_age_days", 45)
    max_comments = cfg.get("max_comments")
    threshold = cfg.get("personal_match_threshold", 0.3)
    vocab = _vocab(profile, taxonomy)

    # Dedupe by url (an issue can appear in both curated + domain passes).
    by_url: dict[str, dict] = {}
    for issue in raw:
        url = issue.get("url")
        if not url:
            continue
        existing = by_url.get(url)
        if existing is None:
            by_url[url] = issue
        elif existing.get("found_via") != issue.get("found_via"):
            existing["found_via"] = "curated+domain"

    scored = []
    for issue in by_url.values():
        # Defensive re-check of the hard filters (query should already enforce).
        if issue.get("assignees", 0):
            continue
        if max_comments is not None and (issue.get("comments", 0) or 0) > max_comments:
            continue
        created_age = _age_days(issue.get("created_at"))
        updated_age = _age_days(issue.get("updated_at"))
        ages = [a for a in (created_age, updated_age) if a is not None]
        if ages and min(ages) > max_age:
            continue

        text = _issue_text(issue)
        matched = _keyword_matches(text, vocab)
        relevance = min(1.0, len({m.lower() for m in matched}) / DOMAIN_MATCH_CAP)

        # A domain-wide hit must actually touch your stack - otherwise a fresh,
        # unclaimed issue in an unrelated repo coasts in on freshness alone.
        # Curated repos are hand-picked, so they're kept even at zero keyword match.
        if "curated" not in (issue.get("found_via") or "") and not matched:
            continue

        freshness = _decay(created_age, fresh_hl)
        unseen = _unseen(issue)
        approachable = _approachability(issue, cfg)
        repo_health = _decay(_age_days(issue.get("repo_pushed_at")), repo_hl)

        score = (
            weights["relevance"] * relevance
            + weights["freshness"] * freshness
            + weights["unseen"] * unseen
            + weights["approachable"] * approachable
            + weights["repo_health"] * repo_health
        )
        score = min(1.0, score + _language_bonus(issue, cfg))

        issue.update({
            "relevance": round(relevance, 4),
            "freshness": freshness,
            "unseen": unseen,
            "approachable": approachable,
            "repo_health": repo_health,
            "score": round(score, 4),
            "matched": sorted(set(matched), key=lambda m: text.find(m.lower())),
            "personal_match": relevance >= threshold,
            "why_it_matters": _why(matched, issue),
        })
        scored.append(issue)

    scored.sort(key=lambda it: it["score"], reverse=True)
    return scored


# --------------------------------------------------------------------------- #
# Rotation / anti-repetition (same mechanism as People Radar)
# --------------------------------------------------------------------------- #
def _today() -> str:
    return now_utc().strftime("%Y-%m-%d")


def _days_between(earlier: str, later: str) -> int | None:
    try:
        a = datetime.strptime(earlier, "%Y-%m-%d")
        b = datetime.strptime(later, "%Y-%m-%d")
        return max(0, (b - a).days)
    except ValueError:
        return None


def _surfacing_factor(last: str | None, today: str, cooldown: float, penalty: float) -> float:
    if not last or cooldown <= 0:
        return 1.0
    days = _days_between(last, today)
    if days is None or days >= cooldown:
        return 1.0
    return round((1.0 - penalty) + penalty * (days / cooldown), 4)


def apply_surfacing_history(scored: list, cfg: dict, history: dict, today: str) -> None:
    cooldown = cfg.get("surfacing_cooldown_days", 0)
    penalty = cfg.get("surfacing_penalty", 0.0)
    for issue in scored:
        factor = _surfacing_factor(history.get(issue["url"]), today, cooldown, penalty)
        issue["adjusted_score"] = round(issue["score"] * factor, 4)


def update_surfacing_history(history: dict, chosen: list, cfg: dict, today: str) -> dict:
    keep_days = cfg.get("surfacing_history_keep_days", 30)
    for issue in chosen:
        history[issue["url"]] = today
    pruned = {}
    for url, date in history.items():
        days = _days_between(date, today)
        if days is None or days <= keep_days:
            pruned[url] = date
    return pruned


def select(scored: list, cfg: dict) -> list:
    limit = cfg["limits"]["open_source"]
    min_score = cfg.get("min_score", 0.0)
    eligible = [it for it in scored if it["score"] >= min_score]
    eligible.sort(key=lambda it: it.get("adjusted_score", it["score"]), reverse=True)
    return eligible[:limit]


def _contribute_links(issue: dict) -> list:
    repo_url = issue.get("repo_url") or ""
    links = [{"label": "View issue", "url": issue["url"]}]
    if repo_url:
        links.append({"label": "Repo", "url": repo_url})
        links.append({"label": "Fork & start a PR", "url": f"{repo_url}/fork"})
    return links


def _public_issue(issue: dict) -> dict:
    labels = issue.get("labels", [])
    tags = sorted(set(labels + [issue.get("found_via", "")] + (
        [issue["language"]] if issue.get("language") else []
    )))
    if issue.get("personal_match"):
        tags.append("for_you")
    summary = ", ".join(labels[:6]) if labels else (issue.get("language") or "GitHub issue")
    return {
        "id": "issue_" + re.sub(r"[^a-z0-9]+", "_", issue["url"].lower())[-40:],
        "category": "open_source",
        "title": issue["title"] or issue["url"],
        "url": issue["url"],
        "repo": issue.get("repo", ""),
        "repo_url": issue.get("repo_url", ""),
        "language": issue.get("language", ""),
        "stars": issue.get("stars", 0),
        "comments": issue.get("comments", 0),
        "labels": labels,
        "summary": summary,
        "why_it_matters": issue["why_it_matters"],
        "score": issue["score"],
        "personal_match": issue.get("personal_match", False),
        "tags": tags,
        "image_url": None,
        "links": _contribute_links(issue),
        "found_via": issue.get("found_via", ""),
    }


def build_section(raw: list, cfg: dict, profile: dict, taxonomy: dict) -> tuple[dict, list]:
    scored = score_issues(raw, cfg, profile, taxonomy)

    today = _today()
    history = read_json(HISTORY_PATH, default={}) or {}
    apply_surfacing_history(scored, cfg, history, today)

    chosen = select(scored, cfg)

    history = update_surfacing_history(history, chosen, cfg, today)
    write_json(HISTORY_PATH, history)

    section = {"id": "open_source", "name": "Open-Source Radar", "items": [_public_issue(it) for it in chosen]}
    return section, [_public_issue(it) for it in scored]


def write_opensource_json(full_list: list) -> None:
    write_json(DATA_DIR / "opensource.json", {
        "generated_at": now_utc().strftime("%Y-%m-%dT%H:%M:%SZ"),
        "issues": full_list,
    })


def main() -> None:
    ensure_dirs()
    raw = read_json(WORK_DIR / "opensource_raw.json", default=[])
    cfg = load_opensource_config()
    profile = load_profile()
    taxonomy = load_taxonomy()
    section, full_list = build_section(raw, cfg, profile, taxonomy)
    write_json(WORK_DIR / "opensource_section.json", section)
    write_opensource_json(full_list)
    print(f"Open-Source Radar: {len(section['items'])} issues surfaced from {len(raw)} raw records")


if __name__ == "__main__":
    main()
