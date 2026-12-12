#!/usr/bin/env python3
"""Render templates/README.md.tpl into README.md.

Only public data is ever requested: every GitHub query filters on
visibility inside the query itself (``privacy: PUBLIC`` or ``is:public``),
so a private repository's name, description or link never reaches the
renderer, whatever the token can see. Standard library only.

Usage: GITHUB_TOKEN=... python3 scripts/generate_readme.py [template] [output]
"""

import json
import os
import re
import sys
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

USER = os.environ.get("README_USER", "zifter")
META_REPO = f"{USER}/{USER}"
COUNT = 3
GRAPHQL_URL = "https://api.github.com/graphql"
NOW = datetime.now(timezone.utc)


def graphql(query, **variables):
    token = os.environ["GITHUB_TOKEN"]
    body = json.dumps({"query": query, "variables": variables}).encode()
    req = urllib.request.Request(
        GRAPHQL_URL,
        data=body,
        headers={
            "Authorization": f"bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": "profile-readme-generator",
        },
    )
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                payload = json.load(resp)
            break
        except OSError:
            if attempt == 2:
                raise
    if payload.get("errors"):
        raise RuntimeError(payload["errors"])
    return payload["data"]


def parse_time(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def humanize(t):
    """Same wording as markscribe/go-humanize, flattened to the day."""
    t = t.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    days = (NOW - t).total_seconds() / 86400
    if days <= 1:
        return "today"
    d = int(days)
    if days < 2:
        return "1 day ago"
    if days < 7:
        return f"{d} days ago"
    if days < 14:
        return "1 week ago"
    if days < 30:
        return f"{d // 7} weeks ago"
    if days < 60:
        return "1 month ago"
    if days < 360:
        return f"{d // 30} months ago"
    if days < 540:
        return "1 year ago"
    if days < 720:
        return "2 years ago"
    return f"{d // 360} years ago"


def is_public(repo):
    # Defence in depth: the queries already return public repositories only.
    return not repo.get("isPrivate", True) and repo["nameWithOwner"] != META_REPO


_CONTRIBUTED = None


def contributed_repos():
    """Public repositories the user committed to, plus their own public ones."""
    global _CONTRIBUTED
    if _CONTRIBUTED is not None:
        return _CONTRIBUTED
    repos, after = [], None
    while True:
        data = graphql(
            """query($login: String!, $after: String) {
              user(login: $login) {
                repositoriesContributedTo(
                  first: 100, after: $after, privacy: PUBLIC,
                  includeUserRepositories: true, contributionTypes: [COMMIT]
                ) {
                  pageInfo { hasNextPage endCursor }
                  nodes {
                    nameWithOwner url description isPrivate pushedAt
                    latestRelease { tagName url publishedAt }
                  }
                }
              }
            }""",
            login=USER,
            after=after,
        )
        page = data["user"]["repositoriesContributedTo"]
        repos += page["nodes"]
        if not page["pageInfo"]["hasNextPage"]:
            break
        after = page["pageInfo"]["endCursor"]
    _CONTRIBUTED = [r for r in repos if is_public(r)]
    return _CONTRIBUTED


def recent_contributions():
    repos = sorted(
        (r for r in contributed_repos() if r["pushedAt"]),
        key=lambda r: r["pushedAt"],
        reverse=True,
    )
    return [
        f"- [{r['nameWithOwner']}]({r['url']}) - {r['description'] or ''} "
        f"({humanize(parse_time(r['pushedAt']))})"
        for r in repos[:COUNT]
    ]


def recent_pull_requests():
    data = graphql(
        """query($q: String!) {
          search(query: $q, type: ISSUE, first: 10) {
            nodes {
              ... on PullRequest {
                title url createdAt
                repository { nameWithOwner url isPrivate }
              }
            }
          }
        }""",
        q=f"author:{USER} is:pr is:public -repo:{META_REPO} sort:created-desc",
    )
    prs = [p for p in data["search"]["nodes"] if p and is_public(p["repository"])]
    return [
        f"- [{p['title']}]({p['url']}) on [{p['repository']['nameWithOwner']}]"
        f"({p['repository']['url']}) ({humanize(parse_time(p['createdAt']))})"
        for p in prs[:COUNT]
    ]


def recent_releases():
    repos = [
        r for r in contributed_repos()
        if r["latestRelease"] and r["latestRelease"]["publishedAt"]
    ]
    repos.sort(key=lambda r: r["latestRelease"]["publishedAt"], reverse=True)
    return [
        f"- [{r['nameWithOwner']} {r['latestRelease']['tagName']}]"
        f"({r['latestRelease']['url']}) "
        f"({humanize(parse_time(r['latestRelease']['publishedAt']))})"
        for r in repos[:COUNT]
    ]


def sponsors():
    try:
        data = graphql(
            """query($login: String!) {
              user(login: $login) {
                sponsorshipsAsMaintainer(
                  first: 10, orderBy: {field: CREATED_AT, direction: DESC}
                ) {
                  nodes {
                    createdAt privacyLevel
                    sponsorEntity {
                      ... on User { login name url }
                      ... on Organization { login name url }
                    }
                  }
                }
              }
            }""",
            login=USER,
        )
    except (RuntimeError, OSError) as err:
        print(f"sponsors: skipped ({err})", file=sys.stderr)
        return []
    nodes = [
        n for n in data["user"]["sponsorshipsAsMaintainer"]["nodes"]
        if n["privacyLevel"] == "PUBLIC" and n["sponsorEntity"]
    ]
    return [
        f"- [{n['sponsorEntity']['name'] or n['sponsorEntity']['login']}]"
        f"({n['sponsorEntity']['url']}) ({humanize(parse_time(n['createdAt']))})"
        for n in nodes[:COUNT]
    ]


def rss(url):
    req = urllib.request.Request(url, headers={"User-Agent": "profile-readme-generator"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        root = ET.fromstring(resp.read())
    atom = "{http://www.w3.org/2005/Atom}"
    items = []
    for item in root.iter("item"):  # RSS 2.0
        items.append((
            item.findtext("title", "").strip(),
            item.findtext("link", "").strip(),
            parsedate_to_datetime(item.findtext("pubDate")),
        ))
    for entry in root.iter(f"{atom}entry"):  # Atom
        link = entry.find(f"{atom}link[@rel='alternate']")
        if link is None:
            link = entry.find(f"{atom}link")
        published = entry.findtext(f"{atom}published") or entry.findtext(f"{atom}updated")
        items.append((
            entry.findtext(f"{atom}title", "").strip(),
            link.get("href") if link is not None else "",
            parse_time(published),
        ))
    items.sort(key=lambda i: i[2], reverse=True)
    return [f"- [{t}]({u}) ({humanize(d)})" for t, u, d in items[:COUNT]]


def render(template):
    def section(match):
        name, _, arg = match.group(1).partition(" ")
        if name == "rss":
            return "\n".join(rss(arg.strip()))
        if name == "sponsors":
            lines = sponsors()
            if not lines:
                return ""
            return "\n#### ❤️ Sponsors\n\n" + "\n".join(lines) + "\n\nMany thanks everyone! 🙏\n"
        fn = {
            "recent_contributions": recent_contributions,
            "recent_pull_requests": recent_pull_requests,
            "recent_releases": recent_releases,
        }[name]
        return "\n".join(fn())

    return re.sub(r"\{\{\s*(.+?)\s*\}\}", section, template)


def main():
    template = sys.argv[1] if len(sys.argv) > 1 else "templates/README.md.tpl"
    output = sys.argv[2] if len(sys.argv) > 2 else "README.md"
    with open(template, encoding="utf-8") as f:
        text = render(f.read())
    with open(output, "w", encoding="utf-8") as f:
        f.write(text)


if __name__ == "__main__":
    main()
