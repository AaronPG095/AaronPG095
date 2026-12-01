#!/usr/bin/env python3
"""Refresh combined profile statistics and curated public activity links."""

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
from time import sleep, time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from github_metrics import OWNER, STATS_PATH, metrics_from_data, stats_svg
ROOT = Path(__file__).resolve().parents[1]
README = ROOT / "README.md"
START = "<!-- profile-activity:start -->"
END = "<!-- profile-activity:end -->"
FEATURED = {
    "AaronPG095/AI-Dev-Workflow",
    "AaronPG095/Context-Gatekeeper-MCP",
    "AaronPG095/Durable-Workflow-Engine",
    "AaronPG095/FluentTimer",
    "AaronPG095/Local-LLM-Router-Proxy",
    "AaronPG095/TokenHUD",
    "AaronPG095/kollektiv-spinnen-website",
    "AaronPG095/mcp-audit",
    "AaronPG095/my-minimalist-portfolio",
}
RELEASE_PROJECTS = FEATURED | {"AaronPG095/FluentOverlay-Releases"}
MAX_PAGES = 20
PAGE_SIZE = 100
RECENT_DAYS = 180
MAX_RECENT_PRS = 3


def api_json(path, params=None, token=None):
    if not path.startswith("/") or "://" in path:
        raise ValueError("GitHub API path must be relative")
    query = urlencode(params or {})
    url = "https://api.github.com" + path + ("?" + query if query else "")
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "AaronPG095-public-profile",
    }
    token = token or os.getenv("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = Request(url, headers=headers)
    for attempt in range(3):
        try:
            with urlopen(request, timeout=25) as response:
                return json.load(response)
        except HTTPError as error:
            if attempt == 2 or error.code not in (403, 429):
                raise
            if error.headers.get("Retry-After"):
                sleep(int(error.headers["Retry-After"]))
            elif error.headers.get("X-RateLimit-Remaining") == "0":
                sleep(max(1, int(error.headers["X-RateLimit-Reset"]) - time() + 1))
            elif error.code in (403, 429):
                sleep(15 * (attempt + 1))
            else:
                raise
        except URLError as error:
            if attempt == 2 or not isinstance(error.reason, (ConnectionResetError, TimeoutError)):
                raise
            sleep(1)


def pages(path, params=None, token=None):
    for page in range(1, MAX_PAGES + 1):
        data = api_json(path, {**(params or {}), "per_page": PAGE_SIZE, "page": page}, token=token)
        if not isinstance(data, list):
            raise ValueError(f"Expected a list from GitHub API: {path}")
        yield from data
        if len(data) < PAGE_SIZE:
            return
    raise RuntimeError(f"Unexpectedly large paginated response: {path}")


def public_owned_repositories():
    result = []
    for repo in pages(f"/users/{OWNER}/repos", {"type": "owner", "sort": "full_name"}):
        name = repo.get("full_name", "")
        if (
            repo.get("private") is False
            and repo.get("visibility") == "public"
            and repo.get("owner", {}).get("login", "").lower() == OWNER.lower()
            and re.fullmatch(rf"{OWNER}/[A-Za-z0-9_.-]+", name)
        ):
            result.append(name)
    if not result:
        raise ValueError("No public repositories returned; refusing to erase profile data")
    if not (RELEASE_PROJECTS & set(result)):
        raise ValueError("No featured release project is public; check profile visibility")
    return result


def timestamp(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def safe_title(value):
    title = re.sub(r"\s+", " ", value).strip()
    title = re.sub(
        r"(?i)^(?:plan\s*-\s*(?:feature|bug|fix|refactor|docs|chore)|(?:feat|fix|perf|refactor)(?:\([^)]*\))?):\s+",
        "",
        title,
    )[:95]
    title = title[:1].upper() + title[1:]
    return re.sub(r"([\\\`*_\[\](){}<>|])", r"\\\1", title)


def get_activity(repositories):
    releases = []
    authored_prs = []
    for repo in repositories:
        for release in pages(f"/repos/{repo}/releases"):
            if release.get("draft") or not release.get("published_at"):
                continue
            # A published prerelease is still a release, but not the main stable release.
            releases.append((repo, release))
        for pr in pages(f"/repos/{repo}/pulls", {"state": "all"}):
            if pr.get("user", {}).get("login", "").lower() == OWNER.lower():
                authored_prs.append((repo, pr))
    return releases, authored_prs


def search_total(kind, token=None):
    visibility = "" if token else " is:public"
    if kind == "commit":
        path = "/search/commits"
        query = f"author:{OWNER}{visibility}"
    else:
        path = "/search/issues"
        query = f"author:{OWNER} is:{kind}{visibility}"
    result = api_json(path, {
        "q": query,
        "per_page": 1,
    }, token=token)
    if result["incomplete_results"]:
        raise RuntimeError(f"Incomplete {kind} search; keeping existing dashboard")
    return result["total_count"]


def owned_private_counts(token):
    if api_json("/user", token=token)["login"].casefold() != OWNER.casefold():
        raise ValueError("The statistics token must belong to the profile owner")
    repos = releases = 0
    try:
        for repo in pages("/user/repos", {"affiliation": "owner", "visibility": "private"}, token):
            if repo["owner"]["login"].casefold() != OWNER.casefold() or not repo["private"]:
                continue
            repos += 1
            releases += sum(
                not release["draft"] and bool(release["published_at"])
                for release in pages(f"/repos/{repo['full_name']}/releases", token=token)
            )
    except Exception:
        raise RuntimeError("Unable to count private repositories or releases") from None
    return repos, releases


def graphql_json(query, variables=None, token=None):
    token = token or os.getenv("GITHUB_TOKEN")
    headers = {
        "Accept": "application/vnd.github+json",
        "Content-Type": "application/json",
        "User-Agent": "AaronPG095-public-profile",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    payload = json.dumps({"query": query, "variables": variables or {}}).encode("utf-8")
    request = Request("https://api.github.com/graphql", data=payload, headers=headers, method="POST")
    for attempt in range(3):
        try:
            with urlopen(request, timeout=25) as response:
                data = json.load(response)
            if data.get("errors"):
                raise RuntimeError(f"GraphQL error: {data['errors']}")
            return data["data"]
        except URLError as error:
            if attempt == 2 or not isinstance(error.reason, (ConnectionResetError, TimeoutError)):
                raise
            sleep(1)


def contribution_days(today, token):
    start = today - timedelta(days=364)
    query = (
        "query($login: String!, $from: DateTime!, $to: DateTime!) { "
        "user(login: $login) { "
        "contributionsCollection(from: $from, to: $to) { "
        "contributionCalendar { weeks { contributionDays { date contributionCount } } } "
        "} } }"
    )
    data = graphql_json(
        query,
        {
            "login": OWNER,
            "from": f"{start.isoformat()}T00:00:00Z",
            "to": f"{today.isoformat()}T23:59:59Z",
        },
        token=token,
    )
    counts = {start + timedelta(days=i): 0 for i in range(365)}
    weeks = data["user"]["contributionsCollection"]["contributionCalendar"]["weeks"]
    for week in weeks:
        for item in week["contributionDays"]:
            day = datetime.fromisoformat(item["date"]).date()
            if start <= day <= today:
                counts[day] = item["contributionCount"]
    return counts


def select_recent_prs(authored_prs, now):
    cutoff = now - timedelta(days=RECENT_DAYS)
    candidates = []
    for repo, pr in authored_prs:
        if repo not in FEATURED:
            continue
        if pr.get("state") != "open" and not pr.get("merged_at"):
            continue
        updated = pr.get("merged_at") or pr.get("updated_at")
        title = pr.get("title", "")
        if not updated or timestamp(updated) < cutoff:
            continue
        if re.match(r"(?i)^(sync\s+(?:token-lean\s+pack|adw|ai\s+dev\s+workflow)|chore(?:\([^)]*\))?:|docs(?:\([^)]*\))?:|plan\s*-\s*(?:process|chore|docs):)", title):
            continue
        number = pr.get("number")
        if not isinstance(number, int):
            continue
        candidates.append((timestamp(updated), repo, number, title))
    candidates.sort(reverse=True, key=lambda item: item[0])

    # Surface breadth across featured repositories before repeating one repo.
    selected = []
    seen_repos = set()
    remainder = []
    for item in candidates:
        if item[1] not in seen_repos and len(selected) < MAX_RECENT_PRS:
            selected.append(item)
            seen_repos.add(item[1])
        else:
            remainder.append(item)
    if len(selected) < MAX_RECENT_PRS:
        selected.extend(remainder[: MAX_RECENT_PRS - len(selected)])
        selected.sort(reverse=True, key=lambda item: item[0])
    return selected


def render_activity(repositories, releases, authored_prs, now=None, metrics=None, preserve_telemetry=False):
    now = now or datetime.now(timezone.utc)
    stable = [
        (repo, release) for repo, release in releases
        if repo in RELEASE_PROJECTS and not release.get("prerelease")
    ]
    stable.sort(key=lambda item: item[1]["published_at"], reverse=True)

    if metrics is not None or preserve_telemetry:
        lines = [
            "![Development telemetry: commits, pull requests, releases, streaks, and 12-month contribution chart](assets/github-stats.svg)",
        ]
    else:
        lines = [
            "| Public repositories | Published releases | Authored PRs in own public repositories |",
            "| ---: | ---: | ---: |",
            f"| **{len(repositories)}** | **{len(releases)}** | **{len(authored_prs)}** |",
        ]
    if stable:
        release_repo, release = stable[0]
        tag = release["tag_name"]
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,80}", tag):
            raise ValueError("Unexpected release tag")
        date = timestamp(release["published_at"]).strftime("%d %b %Y")
        project = release_repo.split("/", 1)[1].removesuffix("-Releases")
        lines += [
            "",
            f"**Latest stable release:** [{project} {tag}](https://github.com/{release_repo}/releases/tag/{tag}) · {date}",
        ]

    recent = select_recent_prs(authored_prs, now)
    if recent:
        lines += ["", "**Recent pull requests:**"]
        for date, repo, number, title in recent:
            project = repo.split("/", 1)[1]
            url = f"https://github.com/{repo}/pull/{number}"
            lines.append(f"- [{project}: {safe_title(title)}]({url}) · {date.strftime('%d %b %Y')}")

    if metrics is not None or preserve_telemetry:
        lines += [
            "",
            "<sub>Statistics combine public and private activity visible to the refresh account. "
            "Lifetime commit and PR totals use GitHub search; repository and release counts cover "
            "owned repositories; monthly bars, streaks, and daily averages use the contribution "
            "calendar over the last 365 UTC days.</sub>",
        ]
    else:
        lines += [
            "",
            "<sub>Counts cover public repositories owned by this account; pull requests in other owners' repositories are not included. Refreshed weekly.</sub>",
        ]
    return "\n".join(lines)


def replace_section(readme, content):
    if readme.count(START) != 1 or readme.count(END) != 1:
        raise ValueError("Expected exactly one profile activity section")
    prefix, remainder = readme.split(START, 1)
    _, suffix = remainder.split(END, 1)
    return f"{prefix}{START}\n{content}\n{END}{suffix}"


def main():
    original = README.read_text(encoding="utf-8")
    if original.count(START) != 1 or original.count(END) != 1:
        raise ValueError("Activity markers missing; leaving README untouched")

    repositories = public_owned_repositories()
    releases, prs = get_activity(repositories)
    token = os.getenv("PROFILE_TOTALS_TOKEN", "").strip()
    metrics = None
    if token:
        private_repos, private_releases = owned_private_counts(token)
        today = datetime.now(timezone.utc).date()
        daily = contribution_days(today, token)
        totals = {
            "commits": search_total("commit", token),
            "pull_requests": search_total("pr", token),
            "issues": search_total("issue", token),
        }
        metrics = metrics_from_data(
            totals, daily, len(repositories) + private_repos, len(releases) + private_releases, today
        )
        STATS_PATH.write_text(stats_svg(metrics), encoding="utf-8")

    rendered = render_activity(
        repositories,
        releases,
        prs,
        metrics=metrics,
        preserve_telemetry=STATS_PATH.exists(),
    )
    updated = replace_section(original, rendered)
    if updated != original:
        README.write_text(updated, encoding="utf-8")


if __name__ == "__main__":
    main()
