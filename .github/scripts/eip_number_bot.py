#!/usr/bin/env python3
"""GitHub Actions bot for Automated EIP/ERC/RIP Number Allocation (#430)."""

from __future__ import annotations

import base64
import json
import os
import random
import re
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

API_BASE = "https://api.github.com"
REQUIRED_FRONTMATTER = ("eip", "title", "description", "author", "type", "status", "created")
REQUIRED_SECTIONS = ("Abstract", "Motivation", "Specification", "Rationale", "Security Considerations", "Copyright")
PLACEHOLDER_RE = re.compile(r"\b(TODO|TBD|WIP|placeholder)\b", re.IGNORECASE)
MIN_SPEC_WORDS = 35
COOLDOWN_DAYS = int(os.environ.get("COOLDOWN_DAYS", "7"))
DAILY_CAP = int(os.environ.get("DAILY_CAP", "10"))


def gh_request(method: str, path: str, token: str, payload: dict[str, Any] | None = None) -> tuple[int, Any]:
    url = path if path.startswith("http") else f"{API_BASE}{path}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("X-GitHub-Api-Version", "2022-11-28")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = resp.read().decode("utf-8")
            return resp.status, (json.loads(body) if body else {})
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        return exc.code, (json.loads(body) if body.startswith("{") else {"message": body})


def post_comment(repo: str, pr_number: int, token: str, body: str) -> None:
    gh_request("POST", f"/repos/{repo}/issues/{pr_number}/comments", token, {"body": body})


def parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    m = re.match(r"^---\s*\n(.*?)\n---\s*\n(.*)$", text, re.DOTALL)
    if not m:
        return {}, text
    meta: dict[str, str] = {}
    for line in m.group(1).splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            meta[k.strip().lower()] = v.strip()
    return meta, m.group(2)


def extract_section(body: str, heading: str) -> str:
    m = re.search(rf"^##\s+{re.escape(heading)}\s*\n(.*?)(?=^##\s+|\Z)", body, re.MULTILINE | re.DOTALL)
    return m.group(1).strip() if m else ""


def validate_proposal(text: str) -> tuple[bool, list[str]]:
    meta, body = parse_frontmatter(text)
    errors: list[str] = []
    for field in REQUIRED_FRONTMATTER:
        if not meta.get(field):
            errors.append(f"Missing frontmatter field: `{field}`")
    for section in REQUIRED_SECTIONS:
        if not re.search(rf"^##\s+{re.escape(section)}\b", body, re.MULTILINE):
            errors.append(f"Missing required section: `## {section}`")
    spec = extract_section(body, "Specification")
    words = re.findall(r"\b\w+\b", spec)
    if len(words) < MIN_SPEC_WORDS:
        errors.append(f"`## Specification` too short ({len(words)} words; minimum {MIN_SPEC_WORDS})")
    if len(words) < 150 and PLACEHOLDER_RE.search(spec):
        errors.append("`## Specification` contains placeholder text (`TODO`/`TBD`/`WIP`)")
    return len(errors) == 0, errors


def get_file_from_repo(repo: str, path: str, ref: str, token: str) -> tuple[str, str]:
    status, data = gh_request("GET", f"/repos/{repo}/contents/{path}?ref={ref}", token)
    if status != 200:
        raise RuntimeError(f"Failed to read {path}@{ref}: {status} {data}")
    content = base64.b64decode(data["content"]).decode("utf-8")
    return content, data["sha"]


def render_markdown(records: list[dict[str, Any]]) -> str:
    lines = [
        "# EIP / ERC / RIP Number Allocations",
        "",
        "| Number | PR URL | Type | Author | Assigned by | Status | Assigned at | Notes |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for r in sorted(records, key=lambda x: x["number"], reverse=True):
        lines.append(
            f"| {r['number']} | {r['pr_url']} | {r['proposal_type']} | @{r['author']} | "
            f"{r['assigned_by']} | {r['status']} | {r['assigned_at']} | {r.get('notes') or '-'} |"
        )
    return "\n".join(lines) + "\n"


def update_registry_with_retry(repo: str, token: str, mutator) -> Any:
    for attempt in range(5):
        raw_json, json_sha = get_file_from_repo(repo, "allocations.json", "master", token)
        records = json.loads(raw_json)
        result, changed = mutator(records)
        if not changed:
            return result

        encoded_json = base64.b64encode((json.dumps(records, indent=2) + "\n").encode("utf-8")).decode("ascii")
        st, resp = gh_request(
            "PUT",
            f"/repos/{repo}/contents/allocations.json",
            token,
            {
                "message": "chore(registry): update EIP/ERC allocations",
                "content": encoded_json,
                "sha": json_sha,
                "branch": "master",
            },
        )
        if st in (200, 201):
            _, md_sha = get_file_from_repo(repo, "ALLOCATIONS.md", "master", token)
            encoded_md = base64.b64encode(render_markdown(records).encode("utf-8")).decode("ascii")
            gh_request(
                "PUT",
                f"/repos/{repo}/contents/ALLOCATIONS.md",
                token,
                {
                    "message": "chore(registry): render ALLOCATIONS.md",
                    "content": encoded_md,
                    "sha": md_sha,
                    "branch": "master",
                },
            )
            return result
        if st == 409 and attempt < 4:
            continue
        raise RuntimeError(f"Failed updating allocations.json: {st} {resp}")
    raise RuntimeError("Exceeded registry retry limit")


def highest_number_in_repo(records: list[dict[str, Any]]) -> int:
    nums = [int(r["number"]) for r in records]
    for folder, prefix in (("EIPS", "eip"), ("ERCS", "erc")):
        p = Path(folder)
        if not p.exists():
            continue
        for f in p.glob(f"{prefix}-*.md"):
            m = re.search(rf"{prefix}-(\d+)\.md$", f.name)
            if m:
                nums.append(int(m.group(1)))
    return max(nums) if nums else 0


def check_rate_limits(records: list[dict[str, Any]], author: str, now: datetime) -> str | None:
    active = [r for r in records if r["status"] != "Overridden"]
    for r in reversed(active):
        if r["author"] == author:
            issued = datetime.fromisoformat(r["assigned_at"])
            if now - issued < timedelta(days=COOLDOWN_DAYS):
                rem_sec = (issued + timedelta(days=COOLDOWN_DAYS) - now).total_seconds()
                rem_days = max(1, int((rem_sec + 86399) // 86400))
                return f"Author `@{author}` is in cooldown ({rem_days}d remaining; limit 1 per {COOLDOWN_DAYS}d)."
    day_count = sum(1 for r in active if now - datetime.fromisoformat(r["assigned_at"]) < timedelta(days=1))
    if day_count >= DAILY_CAP:
        return f"Global daily allocation cap reached ({DAILY_CAP}/day)."
    return None


def rename_pr_proposal_file(
    repo: str, head_repo: str, head_branch: str, old_path: str, new_number: int, token: str
) -> bool:
    prefix = "erc" if old_path.startswith("ERCS/") else "eip"
    new_path = f"{old_path.rsplit('/', 1)[0]}/{prefix}-{new_number}.md"
    content, old_sha = get_file_from_repo(head_repo, old_path, head_branch, token)
    updated = re.sub(r"^(eip:\s*).*$", rf"\g<1>{new_number}", content, count=1, flags=re.MULTILINE)
    encoded = base64.b64encode(updated.encode("utf-8")).decode("ascii")

    st1, _ = gh_request(
        "PUT",
        f"/repos/{head_repo}/contents/{new_path}",
        token,
        {
            "message": f"chore: assign {prefix.upper()}-{new_number}",
            "content": encoded,
            "branch": head_branch,
        },
    )
    if st1 not in (200, 201):
        return False

    if new_path != old_path:
        gh_request(
            "DELETE",
            f"/repos/{head_repo}/contents/{old_path}",
            token,
            {
                "message": f"chore: remove placeholder {old_path}",
                "sha": old_sha,
                "branch": head_branch,
            },
        )
    return True


def find_placeholder_file(repo: str, pr_number: int, token: str) -> str | None:
    st, files = gh_request("GET", f"/repos/{repo}/pulls/{pr_number}/files", token)
    if st != 200 or not isinstance(files, list):
        return None
    for f in files:
        name = f.get("filename", "")
        if re.match(r"^(EIPS/eip|ERCS/erc)-XXXX\.md$", name) and f.get("status") != "removed":
            return name
    return None


def find_numbered_file(repo: str, pr_number: int, token: str) -> str | None:
    st, files = gh_request("GET", f"/repos/{repo}/pulls/{pr_number}/files", token)
    if st != 200 or not isinstance(files, list):
        return None
    for f in files:
        name = f.get("filename", "")
        if re.match(r"^(EIPS/eip|ERCS/erc)-\d+\.md$", name) and f.get("status") != "removed":
            return name
    return None


def handle_pull_request(repo: str, event: dict[str, Any], token: str) -> None:
    action = event.get("action")
    pr = event["pull_request"]
    pr_number = pr["number"]
    pr_url = pr["html_url"]

    if action == "closed":
        new_status = "Merged" if pr.get("merged") else "Closed"

        def sync_mutator(records: list[dict[str, Any]]):
            changed = False
            for r in records:
                if r["pr_url"] == pr_url and r["status"] == "Allocated":
                    r["status"] = new_status
                    changed = True
            return None, changed

        update_registry_with_retry(repo, token, sync_mutator)
        return

    placeholder = find_placeholder_file(repo, pr_number, token)
    if not placeholder:
        print("No placeholder eip-XXXX.md / erc-XXXX.md found; skipping.")
        return

    head_repo = pr["head"]["repo"]["full_name"]
    head_branch = pr["head"]["ref"]
    author = pr["user"]["login"]
    proposal_type = "ERC" if placeholder.startswith("ERCS/") else "EIP"
    text, _ = get_file_from_repo(head_repo, placeholder, head_branch, token)

    valid, errors = validate_proposal(text)
    if not valid:
        bullets = "\n".join(f"- {e}" for e in errors)
        post_comment(
            repo,
            pr_number,
            token,
            f"### EIP Number Allocation: Action Required\n\n"
            f"Could not assign a number yet because the proposal failed template/spec checks:\n{bullets}",
        )
        return

    now = datetime.now(timezone.utc)

    def allocate_mutator(records: list[dict[str, Any]]):
        existing = next((r for r in records if r["pr_url"] == pr_url and r["status"] == "Allocated"), None)
        if existing:
            return {"already": existing["number"]}, False

        limit_err = check_rate_limits(records, author, now)
        if limit_err:
            return {"rate_limit": limit_err}, False

        base_max = highest_number_in_repo(records)
        offset = random.randint(1, 5)
        assigned = base_max + offset
        rec = {
            "number": assigned,
            "pr_url": pr_url,
            "proposal_type": proposal_type,
            "author": author,
            "assigned_by": "eth-bot",
            "assigned_at": now.isoformat(timespec="seconds"),
            "status": "Allocated",
            "notes": f"anti-sniping offset +{offset} over {base_max}",
        }
        records.append(rec)
        return {"assigned": assigned, "offset": offset}, True

    res = update_registry_with_retry(repo, token, allocate_mutator)
    if "already" in res:
        print(f"PR already has allocation #{res['already']}")
        return
    if "rate_limit" in res:
        post_comment(
            repo,
            pr_number,
            token,
            f"### EIP Number Allocation: Rate Limited\n\n{res['rate_limit']}",
        )
        return

    assigned = res["assigned"]
    renamed = False
    if pr.get("maintainer_can_modify", True) or head_repo == repo:
        renamed = rename_pr_proposal_file(repo, head_repo, head_branch, placeholder, assigned, token)

    if renamed:
        new_title = re.sub(r"XXXX", str(assigned), pr["title"])
        if str(assigned) not in new_title:
            new_title = f"Add {proposal_type}-{assigned}: {pr['title']}"
        gh_request("PATCH", f"/repos/{repo}/pulls/{pr_number}", token, {"title": new_title})

    reg_link = f"https://github.com/{repo}/blob/master/ALLOCATIONS.md"
    new_rel_path = f"{placeholder.rsplit('/', 1)[0]}/{proposal_type.lower()}-{assigned}.md"
    if renamed:
        msg = (
            f"### Assigned `{proposal_type}-{assigned}`\n\n"
            f"- **Number:** `{assigned}` (recorded in [`ALLOCATIONS.md`]({reg_link}))\n"
            f"- **Updated:** Renamed `{placeholder}` → `{new_rel_path}` and updated frontmatter.\n"
            f"- **Editor override:** Comment `@eth-bot reassign <reason>` if a new number is needed."
        )
    else:
        prefix = proposal_type.lower()
        msg = (
            f"### Assigned `{proposal_type}-{assigned}`\n\n"
            f"- **Number:** `{assigned}` (recorded in [`ALLOCATIONS.md`]({reg_link}))\n"
            f"- **Next step:** Maintainer edits are disabled on this fork, so please rename `{placeholder}` to `{prefix}-{assigned}.md` and set `eip: {assigned}`."
        )
    post_comment(repo, pr_number, token, msg)


def handle_issue_comment(repo: str, event: dict[str, Any], token: str) -> None:
    issue = event.get("issue", {})
    if "pull_request" not in issue:
        return
    body = event.get("comment", {}).get("body", "").strip()
    if re.match(r"^@eth-bot\s+check\b", body, re.IGNORECASE):
        _, pr = gh_request("GET", f"/repos/{repo}/pulls/{issue['number']}", token)
        handle_pull_request(repo, {"action": "opened", "pull_request": pr}, token)
        return
    m = re.match(r"^@eth-bot\s+reassign(?:\s+(.*))?$", body, re.IGNORECASE)
    if not m:
        return

    reason = (m.group(1) or "Editor override").strip()
    editor = event["comment"]["user"]["login"]
    pr_number = issue["number"]
    _, pr = gh_request("GET", f"/repos/{repo}/pulls/{pr_number}", token)
    pr_url = pr["html_url"]
    now = datetime.now(timezone.utc)

    def override_mutator(records: list[dict[str, Any]]):
        old_rec = next((r for r in reversed(records) if r["pr_url"] == pr_url and r["status"] == "Allocated"), None)
        if not old_rec:
            return {"error": "No active allocation found for this PR."}, False

        old_rec["status"] = "Overridden"
        old_rec["notes"] = f"Overridden by @{editor}: {reason}"

        base_max = highest_number_in_repo(records)
        new_num = base_max + random.randint(1, 3)
        records.append(
            {
                "number": new_num,
                "pr_url": pr_url,
                "proposal_type": old_rec["proposal_type"],
                "author": old_rec["author"],
                "assigned_by": f"@{editor} (via eth-bot)",
                "assigned_at": now.isoformat(timespec="seconds"),
                "status": "Allocated",
                "notes": f"Replaces retired #{old_rec['number']}: {reason}",
            }
        )
        return {"old": old_rec["number"], "new": new_num, "type": old_rec["proposal_type"]}, True

    res = update_registry_with_retry(repo, token, override_mutator)
    if "error" in res:
        post_comment(repo, pr_number, token, f"⚠️ {res['error']}")
        return

    numbered_file = find_numbered_file(repo, pr_number, token)
    if numbered_file:
        rename_pr_proposal_file(repo, pr["head"]["repo"]["full_name"], pr["head"]["ref"], numbered_file, res["new"], token)

    reg_link = f"https://github.com/{repo}/blob/master/ALLOCATIONS.md"
    post_comment(
        repo,
        pr_number,
        token,
        f"### Editor Override Applied\n\n"
        f"- Retired `{res['type']}-{res['old']}` (marked `Overridden` in [`ALLOCATIONS.md`]({reg_link}))\n"
        f"- Assigned new number: **`{res['type']}-{res['new']}`**\n"
        f"- **Reason:** {reason} (by `@{editor}`)",
    )


def main() -> int:
    token = os.environ["GITHUB_TOKEN"]
    repo = os.environ["GITHUB_REPOSITORY"]
    event_name = os.environ["GITHUB_EVENT_NAME"]
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))

    if event_name == "pull_request":
        handle_pull_request(repo, event, token)
    elif event_name == "issue_comment":
        handle_issue_comment(repo, event, token)
    elif event_name == "workflow_dispatch":
        pr_num = (event.get("inputs") or {}).get("pr_number")
        if pr_num:
            _, pr = gh_request("GET", f"/repos/{repo}/pulls/{int(pr_num)}", token)
            handle_pull_request(repo, {"action": "opened", "pull_request": pr}, token)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
