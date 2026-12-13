"""Resolve only approved, bounded issue references. No provider writes."""

import json
import re
from itertools import zip_longest
from urllib.parse import urlsplit

from .redaction import redact

GITHUB_GRAPHQL = "https://api.github.com/graphql"
LINEAR_GRAPHQL = "https://api.linear.app/graphql"
NATIVE = """
query($owner: String!, $repo: String!, $number: Int!) {
  repository(owner: $owner, name: $repo) {
    pullRequest(number: $number) {
      closingIssuesReferences(first: 20) {
        nodes { number repository { nameWithOwner } }
        pageInfo { hasNextPage }
      }
    }
  }
}"""
LINEAR = """
query($id: String!) {
  issue(id: $id) { identifier title description }
}"""
UNAVAILABLE = (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError)
URL = re.compile(r"https?://[^\s<>()\]]+", re.I)
ISSUE = re.compile(r"(?<![\w./#-])(?:(?P<repo>[\w.-]+/[\w.-]+))?#([1-9]\d{0,8})\b")
TICKET = re.compile(r"(?<![A-Z0-9])([A-Z][A-Z0-9]{0,15}-[1-9]\d{0,8})(?![A-Z0-9])", re.I)
HEADING = re.compile(r"(?:acceptance criteria|requirements|definition of done)(?:\s*:)?", re.I)
LIST = re.compile(r"^(?:[-*+]|\d+[.)])\s+(\[[ xX]\]\s*)?(.+)$")


def enabled(config, key):
    return str(config.get(key, "")).lower() == "true"


def references(pr, repo, teams):
    """Parse identifiers locally. Never follow a URL from PR text."""
    github, linear = {}, {}
    text = (pr.get("title") or "") + "\n" + (pr.get("body") or "")
    for match in URL.finditer(text):
        try:
            url = urlsplit(match.group().rstrip(".,;:"))
        except ValueError:
            continue
        if url.netloc.lower() == "github.com":
            issue = re.fullmatch(r"/([^/]+/[^/]+)/issues/([1-9]\d{0,8})/?", url.path)
            if issue and issue[1].lower() == repo.lower():
                github[int(issue[2])] = None
        elif url.netloc.lower() == "linear.app":
            issue = re.match(r"^/[^/]+/issue/([^/]+)(?:/|$)", url.path)
            if issue and TICKET.fullmatch(issue[1]):
                linear[issue[1].upper()] = None
    text = URL.sub(" ", text)
    for match in ISSUE.finditer(text):
        if not match["repo"] or match["repo"].lower() == repo.lower():
            github[int(match[2])] = None
    for ticket in TICKET.findall(text + "\n" + pr["head"].get("ref", "")):
        linear[ticket.upper()] = None
    return [n for n in github if n != pr["number"]], [
        key for key in linear if key.split("-")[0] in teams
    ]


def native_links(send, config, number, notes):
    repo = config["GITHUB_REPOSITORY"]
    owner, name = repo.split("/")
    response = send(
        GITHUB_GRAPHQL,
        config["GH_TOKEN"],
        {"query": NATIVE, "variables": dict(owner=owner, repo=name, number=number)},
        timeout=6,
        max_bytes=128_000,
    )
    if response.get("errors"):
        raise ValueError("link query failed")
    links = response["data"]["repository"]["pullRequest"]["closingIssuesReferences"]
    if links["pageInfo"]["hasNextPage"]:
        notes.add("GitHub link list truncated")
    return [
        node["number"]
        for node in links["nodes"]
        if node["repository"]["nameWithOwner"].lower() == repo.lower()
        and type(node["number"]) is int
        and node["number"] > 0
    ]


def fetch(get, send, config, key):
    if isinstance(key, int):
        issue = get(f"/issues/{key}")
        if "pull_request" in issue or issue["number"] != key:
            raise ValueError("not the selected issue")
        return issue["title"], issue["body"] or ""
    response = send(
        LINEAR_GRAPHQL,
        config["LINEAR_API_KEY"],
        {"query": LINEAR, "variables": {"id": key}},
        timeout=6,
        max_bytes=256_000,
    )
    if response.get("errors"):
        raise ValueError("Linear lookup failed")
    issue = response["data"]["issue"]
    if issue["identifier"].upper() != key:
        raise ValueError("unexpected team or identifier")
    return issue["title"], issue["description"] or ""


def requirements(body):
    """Keep explicit Markdown criteria, never infer tasks from ordinary prose."""
    section = fenced = False
    for raw in body.splitlines():
        line = raw.strip()
        if line.startswith(("```", "~~~")):
            fenced = not fenced
            continue
        if fenced:
            continue
        label = line.strip("#* _:").strip()
        if HEADING.fullmatch(label):
            section = True
        elif line.startswith("#") or (line and not LIST.match(line) and line.endswith(":")):
            section = False
        elif item := LIST.match(line):
            if (section or item[1]) and item[2].strip():
                yield item[2].strip()


def size(value):
    return len(json.dumps(value, ensure_ascii=False))


def pack(label, title, body, budget, notes):
    """Prioritize whole criteria over prose. Charge all JSON fields to the budget."""
    if not isinstance(title, str) or not isinstance(body, str):
        raise ValueError("malformed issue")
    body = re.sub(r"!\[[^\]]*\]\([^)]*\)|<!--.*?-->", "", body, flags=re.S)
    body = URL.sub("[link]", redact(body))
    title = URL.sub("[link]", redact(title))
    if label.startswith("L"):
        title, body = (TICKET.sub("[ticket]", s) for s in (title, body))
    item = dict(id=label, title=title[:200], criteria={}, description="")
    if len(title) > 200:
        notes.add("Ticket context truncated")
    for i, criterion in enumerate(requirements(body), 1):
        cid = f"{label}.{i}"
        if i > 12 or size(item) + size(cid) + size(criterion) + 4 > budget:
            notes.add("Ticket criteria truncated")
            break
        item["criteria"][cid] = criterion
    if size(item) > budget:
        raise ValueError("ticket over budget")
    # JSON escaping can consume more than one character per input character.
    end = min(len(body), budget - size(item))
    item["description"] = body[:end]
    while size(item) > budget:
        end -= size(item) - budget
        item["description"] = body[: max(0, end)]
    if end < len(body):
        notes.add("Ticket context truncated")
    return item


def retrieve(get, send, config, pr, limit, chars, notes):
    teams = {
        key.strip().upper()
        for key in config.get("LINEAR_TEAM_KEYS", "").split(",")
        if re.fullmatch(r"[A-Za-z][A-Za-z0-9]{0,15}", key.strip())
    }
    gh, linear = references(pr, config["GITHUB_REPOSITORY"], teams)
    explicit = bool(gh)
    if enabled(config, "REVIEW_GITHUB_ISSUES_ENABLED"):
        try:
            gh.extend(native_links(send, config, pr["number"], notes))
        except UNAVAILABLE:
            notes.add("Native GitHub issue links unavailable")
        gh = list(dict.fromkeys(gh))
    else:
        gh = []
    if not enabled(config, "LINEAR_ENABLED"):
        linear = []
    elif not teams or not config.get("LINEAR_API_KEY", "").strip():
        notes.add("Linear configuration unavailable")
        linear = []
    # Split shared capacity evenly. In Quick, favor an explicit Linear reference
    # over a native-only link. Explicit GitHub references win a tie.
    lanes = (gh, linear) if not linear or explicit else (linear, gh)
    choices = [key for pair in zip_longest(*lanes) for key in pair if key is not None]
    if len(choices) > limit:
        notes.add("Ticket count limited")
    selected = choices[:limit]
    tickets = []
    serial = 0
    for key in selected:
        github = isinstance(key, int)
        try:
            title, body = fetch(get, send, config, key)
            label = f"G{key}" if github else f"L{serial + 1}"
            tickets.append(pack(label, title, body, chars // len(selected) - 2, notes))
            serial += int(not github)
        except UNAVAILABLE:
            notes.add("GitHub issue unavailable" if github else "Linear ticket unavailable")
    return tickets
