import fnmatch
import json
import os
import random
import re
import sys
import uuid

import requests
from slack import auth_test, get_profile, post_message, update_message

# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def parse_pickaroo_comment(body: str) -> dict:
    """Extract message_ts and previously_picked from a pickaroo PR comment body.

    message_ts format: "TS in CHANNEL; TS in CHANNEL; ..."
    Returns message_ts as a dict of {channel_id: timestamp}.
    """
    result = {}
    ts_line = re.search(r"message_ts: (.+)", body)
    if ts_line:
        message_ts = {}
        for ts, channel in re.findall(
            r"(\d+\.\d+) in ([a-zA-Z0-9]+);?", ts_line.group(1)
        ):
            message_ts[channel] = ts
        if message_ts:
            result["message_ts"] = message_ts
    pp_match = re.search(r"previously_picked: (.+)", body)
    if pp_match:
        result["previously_picked"] = pp_match.group(1).rstrip()
    return result


def deduplicate_reviewers(previously_picked: str, new_reviewers: str) -> list[str]:
    """Merge two space-delimited reviewer strings, deduplicate, preserve insertion order."""
    combined = f"{previously_picked} {new_reviewers}".split()
    return list(dict.fromkeys(item for item in combined if item))


def build_comment_body(message_ts: dict, previously_picked: str) -> str:
    """Format the PR comment body with pickaroo metadata.

    message_ts is a dict of {channel_id: timestamp}.
    """
    ts_entries = "; ".join(f"{ts} in {ch}" for ch, ts in message_ts.items())
    return (
        "Pickaroo selected and notified reviewers for this PR! 🦘\n\n"
        f"message_ts: {ts_entries}\n"
        f"previously_picked: {previously_picked}"
    )


def build_main_message(
    pr_url: str,
    pr_type: str,
    repo_name: str,
    pr_number: str,
    author_mention: str,
    pr_title: str,
    all_reviewer_mentions: str,
    pr_size: str = "",
) -> str:
    """Build the main Slack message string.

    pr_size, when present, follows the bolded title in italics: **title** _(+12, -3)_
    """
    message = (
        f"[ <{pr_url}|PR {pr_type}> ] {repo_name} - #{pr_number} by {author_mention}:"
        r"\n"
        f"**{pr_title.strip()}**"
    )
    if pr_size:
        message += f" _{pr_size}_"
    if all_reviewer_mentions:
        message += r"\n" + f"Reviewers: {all_reviewer_mentions}"
    return message


# Files matching these globs don't count toward PR size. Patterns without a "/"
# match the file's basename; patterns with a "/" match the path or any trailing
# portion of it starting at a directory boundary (so "dist/*" matches "web/dist/x.js").
_SIZE_IGNORE_PATTERNS = [
    # Lockfiles
    "package-lock.json",
    "npm-shrinkwrap.json",
    "yarn.lock",
    "pnpm-lock.yaml",
    "bun.lockb",
    "bun.lock",
    "poetry.lock",
    "uv.lock",
    "Pipfile.lock",
    "Cargo.lock",
    "Gemfile.lock",
    "composer.lock",
    "go.sum",
    "flake.lock",
    # Build artifacts / minified / snapshots
    "*.min.js",
    "*.min.css",
    "*.map",
    "*.snap",
    "*.pb.go",
    "*_pb2.py",
    "dist/*",
    "vendor/*",
    "node_modules/*",
]

def is_ignored_for_size(path: str) -> bool:
    """Return True if a changed file should not count toward PR size."""
    basename = path.rsplit("/", 1)[-1]
    parts = path.split("/")
    suffixes = ["/".join(parts[i:]) for i in range(len(parts))]
    for pattern in _SIZE_IGNORE_PATTERNS:
        if "/" in pattern:
            if any(fnmatch.fnmatchcase(s, pattern) for s in suffixes):
                return True
        elif fnmatch.fnmatchcase(basename, pattern):
            return True
    return False


def summarize_pr_size(files: list[dict]) -> dict:
    """Sum additions/deletions across non-ignored files.

    Wholly deleted files (status "removed") are skipped: removing code is cheap to review.
    """
    counted = [
        f
        for f in files
        if f.get("status") != "removed"
        and not is_ignored_for_size(f["filename"])
    ]
    additions = sum(f.get("additions", 0) for f in counted)
    deletions = sum(f.get("deletions", 0) for f in counted)
    return {
        "additions": additions,
        "deletions": deletions,
    }


def build_size_line(summary: dict) -> str:
    return f"(+{summary['additions']}, -{summary['deletions']})"


_THREAD_MESSAGE_TEMPLATES = [
    "Hey {mentions}! It's Pickaroo :kangaroo: and I pick-a-you to review this pull request :pray:",
    "Hi {mentions}--you're up to bat! :baseball_batter:",
    "Tag!! {mentions} :index_pointing_at_the_viewer: you've been PICKED.",
    "Congrats {mentions}! You've been volun-told to review this PR. Off you go :nail_care:",
    "Um... hey {mentions}... could you :point_right::point_left: maybe review this? ...no rush! :see_no_evil: ...pls? :homer-disappear:",
    "The code cries out, {mentions}! A PR of unknown consequence awaits your review :performing_arts:",
    "Anotha day, anotha dolla :tonysoprano_wink: {mentions} Help me make money make cents by giving me a review!",
    "Knock-Knock {mentions}! Who's there? :door: It's Pickaroo!",
    "{mentions} :studio_microphone: Flyyyy me to the moon, let me coooode among the starrrs :musical_note: Let me know what you think of, my PRrrrr :full_moon:",
]


def build_thread_message(
    picked_reviewer_mentions: str,
    pr_author_mention: str,
    repository: str,
    run_id: str,
) -> str:
    """Build the Slack thread reply string."""
    if picked_reviewer_mentions:
        template = random.choice(_THREAD_MESSAGE_TEMPLATES)
        return template.format(mentions=picked_reviewer_mentions)
    return (
        f"Sorry {pr_author_mention}, likely due to their Slack status no potential reviewers "
        f"are available. "
        f"<https://github.com/{repository}/actions/runs/{run_id}|Check workflow run> for details. "
        f"Ask Eeny for help and/or manually assign some reviewers to the PR."
    )


# ---------------------------------------------------------------------------
# API helpers
# ---------------------------------------------------------------------------

_GH_API = "https://api.github.com"
_GH_HEADERS = {
    "Accept": "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
}


def _gh_headers(token: str) -> dict:
    return {**_GH_HEADERS, "Authorization": f"Bearer {token}"}


def _next_page(link_header: str) -> str:
    """Extract the next-page URL from a GitHub Link header, or return empty string."""
    for part in link_header.split(","):
        url, _, rel = part.strip().partition(";")
        if rel.strip() == 'rel="next"':
            return url.strip().strip("<>")
    return ""


def get_pr_comments(repo: str, pr_number: str, token: str) -> list[dict]:
    """GET /repos/{repo}/issues/{pr_number}/comments (all pages)"""
    url = f"{_GH_API}/repos/{repo}/issues/{pr_number}/comments"
    params: dict = {"per_page": 100}
    headers = _gh_headers(token)
    all_comments: list = []
    while url:
        response = requests.get(url, params=params, headers=headers)
        response.raise_for_status()
        all_comments.extend(response.json())
        url = _next_page(response.headers.get("Link", ""))
        params = {}
    return all_comments


def get_pr_files(repo: str, pr_number: str, token: str) -> list[dict]:
    """GET /repos/{repo}/pulls/{pr_number}/files (all pages; GitHub caps at 3000 files)"""
    url = f"{_GH_API}/repos/{repo}/pulls/{pr_number}/files"
    params: dict = {"per_page": 100}
    headers = _gh_headers(token)
    all_files: list = []
    while url:
        response = requests.get(url, params=params, headers=headers)
        response.raise_for_status()
        all_files.extend(response.json())
        url = _next_page(response.headers.get("Link", ""))
        params = {}
    return all_files


def post_pr_comment(repo: str, pr_number: str, token: str, body: str) -> dict:
    """POST /repos/{repo}/issues/{pr_number}/comments"""
    url = f"{_GH_API}/repos/{repo}/issues/{pr_number}/comments"
    response = requests.post(url, headers=_gh_headers(token), json={"body": body})
    response.raise_for_status()
    return response.json()


def patch_pr_comment(repo: str, comment_id: str, token: str, body: str) -> dict:
    """PATCH /repos/{repo}/issues/comments/{comment_id}"""
    url = f"{_GH_API}/repos/{repo}/issues/comments/{comment_id}"
    response = requests.patch(url, headers=_gh_headers(token), json={"body": body})
    response.raise_for_status()
    return response.json()


# ---------------------------------------------------------------------------
# GitHub API helpers — reviewer selection
# ---------------------------------------------------------------------------


def get_team_members(org: str, team: str, token: str) -> list[str]:
    """GET /orgs/{org}/teams/{team}/members — returns list of login strings."""
    url = f"{_GH_API}/orgs/{org}/teams/{team}/members"
    headers = _gh_headers(token)
    all_members = []
    params = {"per_page": 100}
    while url:
        response = requests.get(url, params=params, headers=headers)
        response.raise_for_status()
        all_members.extend(m["login"] for m in response.json())
        url = _next_page(response.headers.get("Link", ""))
        params = {}
    return all_members


def get_collaborators(repo: str, token: str) -> list[str]:
    """GET /repos/{repo}/collaborators — returns list of login strings.

    Uses the default affiliation=all, which includes outside collaborators.
    """
    url = f"{_GH_API}/repos/{repo}/collaborators"
    headers = _gh_headers(token)
    all_collaborators = []
    params = {"per_page": 100}
    while url:
        response = requests.get(url, params=params, headers=headers)
        response.raise_for_status()
        all_collaborators.extend(c["login"] for c in response.json())
        url = _next_page(response.headers.get("Link", ""))
        params = {}
    return all_collaborators


def get_requested_reviewers(repo: str, pr_number: str, token: str) -> list[str]:
    """GET /repos/{repo}/pulls/{pr_number}/requested_reviewers — returns list of user login strings."""
    url = f"{_GH_API}/repos/{repo}/pulls/{pr_number}/requested_reviewers"
    response = requests.get(url, headers=_gh_headers(token))
    response.raise_for_status()
    return [u["login"] for u in response.json().get("users", [])]


def get_pr_reviews(repo: str, pr_number: str, token: str) -> list[str]:
    """GET /repos/{repo}/pulls/{pr_number}/reviews — returns reviewer login strings."""
    url = f"{_GH_API}/repos/{repo}/pulls/{pr_number}/reviews"
    headers = _gh_headers(token)
    all_reviews = []
    params = {"per_page": 100}
    while url:
        response = requests.get(url, params=params, headers=headers)
        response.raise_for_status()
        all_reviews.extend(r["user"]["login"] for r in response.json())
        url = _next_page(response.headers.get("Link", ""))
        params = {}
    return all_reviews


def request_reviewers(repo: str, pr_number: str, token: str, reviewers: list) -> dict:
    """POST /repos/{repo}/pulls/{pr_number}/requested_reviewers"""
    url = f"{_GH_API}/repos/{repo}/pulls/{pr_number}/requested_reviewers"
    response = requests.post(
        url, headers=_gh_headers(token), json={"reviewers": reviewers}
    )
    response.raise_for_status()
    return response.json()


# ---------------------------------------------------------------------------
# Slack helpers
# ---------------------------------------------------------------------------

_OOO_PATTERNS = re.compile(
    r"(out of office|ooo|vacation|holiday|sabbatical|bereavement"
    r"|\bsick\b|\bill\b|\bleave\b|\baway\b|\btravel"
    r"|:face_with_thermometer:|:face_vomiting:|:sneezing_face:|:nauseated_face:"
    r"|:thermometer:|:mask:|:face_with_medical_mask:|:hospital:"
    r"|:palm_tree:|:beach_with_umbrella:|:airplane:)",
    re.IGNORECASE,
)
_FUTURE_OOO_PATTERNS = re.compile(
    r"(\bupcoming\b|\bfuture\b|\bplanned\b|:crystal_ball:)",
    re.IGNORECASE,
)


def is_ooo(status_text: str, status_emoji: str) -> bool:
    """Return True if the user appears to be out of office / unavailable.

    Future OOO indicators (crystal_ball, upcoming, etc.) are treated as
    currently available.
    """
    combined = f"{status_text} {status_emoji}"
    if _FUTURE_OOO_PATTERNS.search(combined):
        return False
    return bool(_OOO_PATTERNS.search(combined))


# ---------------------------------------------------------------------------
# Selection logic
# ---------------------------------------------------------------------------


def count_existing_reviewers(
    existing_set: set,
    include_set: set,
    exclude_set: set,
    collaborators_set: set,
    author: str,
) -> int:
    """Count reviewers (requested or already reviewed) valid for this include pool.

    A reviewer counts only if they are in the include set, not in the exclude
    set, are a repository collaborator, and are not the PR author. Slack OOO
    status is intentionally not checked here — existing assignments always count.
    Requested and reviewed lists are unioned so a reviewer who did both counts once.
    """

    return sum(
        1
        for r in existing_set
        if r in include_set
        and r not in exclude_set
        and r in collaborators_set
        and r != author
    )


def build_candidate_pool(
    include_set: set,
    exclude_set: set,
    collaborators_set: set,
    author: str,
    existing_set: set,
) -> list[str]:
    """Return eligible candidates for new reviewer picks.

    Excludes anyone who is currently a requested reviewer or has already
    submitted a review.
    """
    return [
        u
        for u in include_set
        if u not in exclude_set
        and u in collaborators_set
        and u != author
        and u not in existing_set
    ]


def filter_by_slack_status(
    candidates: list,
    gh_slack_mapping_str: str,
    slack_token: str,
) -> list[str]:
    """Filter candidates by Slack OOO status, returning only available users.

    Skips filtering entirely when mapping or token are absent. Validates the
    token before making per-user calls and exits with code 1 on failure.
    Users not in the mapping, or whose Slack status API call fails, are included.
    """
    if not gh_slack_mapping_str:
        return candidates

    if not slack_token or not auth_test(slack_token).get("ok"):
        print("ERROR: Slack token validation failed", file=sys.stderr)
        sys.exit(1)

    try:
        gh_slack_mapping = json.loads(gh_slack_mapping_str)
    except json.JSONDecodeError:
        print("WARNING: GH_SLACK_USER_MAP is not valid JSON — skipping Slack filtering")
        return candidates

    if not gh_slack_mapping:
        return candidates

    print("Filtering candidates by Slack status...")
    available = []
    for member in candidates:
        entry = gh_slack_mapping.get(member)
        slack_user_id = entry.get("id") if isinstance(entry, dict) else entry
        if not slack_user_id:
            available.append(member)
            continue

        try:
            profile = get_profile(slack_token, slack_user_id)
            status_text = profile.get("status_text", "")
            status_emoji = profile.get("status_emoji", "")
        except Exception as e:
            print(
                f"WARNING: Slack API call failed for {member}: {e} — including user anyway"
            )
            available.append(member)
            continue

        if not is_ooo(status_text, status_emoji):
            available.append(member)
        else:
            print(
                f"  ==> Excluding {member} due to Slack status: {status_emoji} {status_text}"
            )
    return available


# ---------------------------------------------------------------------------
# Subcommands
# ---------------------------------------------------------------------------


def cmd_select_reviewers():
    """Select reviewers for a PR using smart counting.

    Reads configuration from environment variables, counts how many valid
    reviewers are already requested, and picks only as many as needed to
    reach the target number.
    """
    token = os.environ["GITHUB_TOKEN"]
    repo = os.environ["GITHUB_REPOSITORY"]
    pr_number = os.environ["GH_PR_NUMBER"]
    pr_author = os.environ.get("GH_PR_AUTHOR", "")
    include_teams = os.environ.get("INCLUDE_TEAMS", "").split()
    include_users = os.environ.get("INCLUDE_USERS", "").split()
    exclude_teams = os.environ.get("EXCLUDE_TEAMS", "").split()
    exclude_users = os.environ.get("EXCLUDE_USERS", "").split()
    previously_picked = os.environ.get("PREVIOUSLY_PICKED", "").split()
    github_output = os.environ["GITHUB_OUTPUT"]

    try:
        number_of_reviewers = int(os.environ.get("NUMBER_OF_REVIEWERS", "0"))
    except ValueError:
        number_of_reviewers = 0

    try:
        number_of_repicks = int(os.environ.get("NUMBER_OF_REPICKS", "0"))
    except ValueError:
        number_of_repicks = 0

    if number_of_reviewers > 0:
        n = number_of_reviewers
    elif number_of_repicks > 0:
        print(
            "WARNING: number_of_reviewers is not set or <= 0; falling back to number_of_repicks. "
            "This configuration is deprecated. Please set number_of_reviewers directly. "
            "See: https://newjersey.github.io/innovation-engineering/guides/github-actions/action-pickaroo/",
            file=sys.stderr,
        )
        n = number_of_repicks
    else:
        print(
            "ERROR: number_of_reviewers is required and must be a positive integer. Did you mean to configure a SHOW pr?",
            file=sys.stderr,
        )
        sys.exit(1)

    org = repo.split("/")[0]

    # Build include pool
    include_set = set()
    for team in include_teams:
        print(f"Fetching members for include team: {team}")
        include_set.update(get_team_members(org, team, token))
    include_set.update(include_users)
    print(f"Include pool: {sorted(include_set)}")

    # Build exclude set for counting existing reviewers (user/team excludes only)
    exclude_set = set()
    for team in exclude_teams:
        print(f"Fetching members for exclude team: {team}")
        exclude_set.update(get_team_members(org, team, token))
    exclude_set.update(exclude_users)
    print(f"Exclude set (user/team): {sorted(exclude_set)}")

    print("Fetching repository collaborators")
    collaborators_set = set(get_collaborators(repo, token))

    print(f"Fetching existing reviewers for PR #{pr_number}")
    existing_requested = get_requested_reviewers(repo, pr_number, token)
    print(f"Currently requested reviewers: {existing_requested}")
    existing_reviewed = get_pr_reviews(repo, pr_number, token)
    existing_reviewed = [r for r in existing_reviewed if r != pr_author]
    print(f"Already reviewed by: {existing_reviewed}")
    existing_set = set(existing_requested + existing_reviewed)

    valid_existing = count_existing_reviewers(
        existing_set,
        include_set,
        exclude_set,
        collaborators_set,
        pr_author,
    )
    print(f"Valid existing reviewers: {valid_existing} / {n} required")

    # Add previously-picked reviewers who are NO LONGER on the PR to the exclude set
    # for candidate pool building. This prevents re-picking removed reviewers while
    # still allowing current reviewers to count toward the requirement.
    previously_picked_set = set(previously_picked)
    removed_reviewers = previously_picked_set - existing_set
    exclude_with_removed = exclude_set | removed_reviewers
    if removed_reviewers:
        print(
            f"Excluding removed previously-picked reviewers: {sorted(removed_reviewers)}"
        )

    candidates = build_candidate_pool(
        include_set,
        exclude_with_removed,
        collaborators_set,
        pr_author,
        existing_set,
    )

    candidates = filter_by_slack_status(
        candidates,
        gh_slack_mapping_str=os.environ.get("GH_SLACK_USER_MAP", ""),
        slack_token=os.environ.get("SLACK_TOKEN", ""),
    )

    if not candidates:
        print("WARNING: No eligible candidates remaining after filtering")
        with open(github_output, "a") as f:
            f.write("picked_reviewers=\n")
            f.write(f"all_reviewers={' '.join(existing_set)}\n")
        return

    # Pick enough to reach n; if slots are already full and extras is enabled,
    # pick 1 additional reviewer. extras=False suppresses the extra pick.
    extras_enabled = os.environ.get("EXTRAS", "true").lower() != "false"
    extras = 1 if extras_enabled else 0
    pick_count = max(extras, n - valid_existing)
    if pick_count == 0:
        print("Reviewer slots already satisfied and extras disabled — no new picks")
        with open(github_output, "a") as f:
            f.write("picked_reviewers=\n")
            f.write(f"all_reviewers={' '.join(sorted(existing_set))}\n")
        return

    pick_count = min(pick_count, len(candidates))
    picked = sorted(random.sample(candidates, pick_count))
    print(f"Selected reviewers: {picked}")

    request_reviewers(repo, pr_number, token, picked)
    print(f"Successfully requested reviewers: {picked}")

    all_reviewers = sorted(list(existing_set) + picked)
    with open(github_output, "a") as f:
        f.write(f"picked_reviewers={' '.join(picked)}\n")
        f.write(f"all_reviewers={' '.join(all_reviewers)}\n")


def cmd_find_comment():
    token = os.environ["GITHUB_TOKEN"]
    repo = os.environ["GITHUB_REPOSITORY"]
    pr_number = os.environ["PR_NUMBER"]
    github_output = os.environ["GITHUB_OUTPUT"]

    comments = get_pr_comments(repo, pr_number, token)
    pickaroo_comments = [c for c in comments if "message_ts:" in c.get("body", "")]

    if not pickaroo_comments:
        print("No existing pickaroo comment found")
        return

    last = pickaroo_comments[0]
    comment_id = str(last["id"])
    parsed = parse_pickaroo_comment(last["body"])

    message_ts = parsed.get("message_ts", {})
    print(f"Found existing pickaroo comment: id={comment_id}, message_ts={message_ts}")

    with open(github_output, "a") as f:
        if message_ts:
            f.write(f"message-ts={json.dumps(message_ts)}\n")
        f.write(f"comment-id={comment_id}\n")
        if "previously_picked" in parsed:
            f.write(f"previously-picked={parsed['previously_picked']}\n")


def cmd_pr_size():
    """Compute PR size, ignoring generated files. Never fails the workflow."""
    token = os.environ["GITHUB_TOKEN"]
    repo = os.environ["GITHUB_REPOSITORY"]
    pr_number = os.environ["PR_NUMBER"]
    github_output = os.environ["GITHUB_OUTPUT"]

    try:
        files = get_pr_files(repo, pr_number, token)
    except Exception as e:
        print(f"WARNING: Could not fetch PR files for size: {e} — omitting size")
        summary_line = ""
    else:
        summary = summarize_pr_size(files)
        summary_line = build_size_line(summary)
        print(summary_line)

    with open(github_output, "a") as f:
        f.write(f"summary={summary_line}\n")


def cmd_build_messages():
    github_env = os.environ["GITHUB_ENV"]
    show = os.environ.get("SHOW", "false").lower() == "true"

    picked_reviewer_mentions = os.environ.get("PICKED_REVIEWER_MENTIONS", "")
    all_reviewer_mentions = os.environ.get("ALL_REVIEWER_MENTIONS", "")
    author_mention = os.environ.get("AUTHOR_MENTION", "")
    pr_url = os.environ["PR_URL"]
    pr_number = os.environ["PR_NUMBER"]
    pr_title = os.environ["PR_TITLE"]
    pr_size = os.environ.get("PR_SIZE", "")
    repository = os.environ["GITHUB_REPOSITORY"]
    run_id = os.environ["GITHUB_RUN_ID"]
    repo_name = repository.split("/")[1]
    pr_type = "Show" if show else "Review"

    message = os.environ.get("MESSAGE_OVERRIDE") or build_main_message(
        pr_url=pr_url,
        pr_type=pr_type,
        repo_name=repo_name,
        pr_number=pr_number,
        author_mention=author_mention,
        pr_title=pr_title,
        all_reviewer_mentions=all_reviewer_mentions,
        pr_size=pr_size,
    )

    if show or not picked_reviewer_mentions:
        thread_message = ""
    else:
        thread_message = build_thread_message(
            picked_reviewer_mentions=picked_reviewer_mentions,
            pr_author_mention=author_mention,
            repository=repository,
            run_id=run_id,
        )

    with open(github_env, "a") as f:
        if "\n" in message or "\r" in message:
            delimiter = f"ghadelimiter_{uuid.uuid4()}"
            f.write(f"MESSAGE<<{delimiter}\n{message}\n{delimiter}\n")
        else:
            f.write(f"MESSAGE={message}\n")
        f.write(f"THREAD_MESSAGE={thread_message}\n")


def cmd_send_messages():
    """Send Slack messages to one or more channels. Supports space-delimited channel IDs."""
    token = os.environ["TOKEN"]
    channel_ids = os.environ["CHANNEL_ID"].split()
    message = os.environ.get("MESSAGE", "")
    thread_message = os.environ.get("THREAD_MESSAGE", "")
    message_ts_raw = os.environ.get("MESSAGE_TS", "")
    username = os.environ.get("USERNAME", "")
    avatar_url = os.environ.get("AVATAR_URL", "")
    avatar_emoji = os.environ.get("AVATAR_EMOJI", "")
    thread_username = os.environ.get("THREAD_USERNAME", "")
    thread_avatar_url = os.environ.get("THREAD_AVATAR_URL", "")
    thread_avatar_emoji = os.environ.get("THREAD_AVATAR_EMOJI", "")
    github_output = os.environ["GITHUB_OUTPUT"]

    if not auth_test(token).get("ok"):
        print("ERROR: Slack token validation failed", file=sys.stderr)
        sys.exit(1)

    existing_ts = json.loads(message_ts_raw) if message_ts_raw else {}
    results = {}

    for channel in channel_ids:
        ts = existing_ts.get(channel, "")

        if ts and message:
            print(f"Updating message in {channel} (ts: {ts})")
            update_message(
                token=token,
                channel=channel,
                ts=ts,
                text=message,
                username=username,
                icon_url=avatar_url,
                icon_emoji=avatar_emoji,
            )
            results[channel] = ts
        elif message:
            print(f"Posting new message to {channel}")
            new_ts = post_message(
                token=token,
                channel=channel,
                text=message,
                username=username,
                icon_url=avatar_url,
                icon_emoji=avatar_emoji,
            )
            results[channel] = new_ts
            ts = new_ts

        if thread_message and ts:
            print(f"Sending thread reply in {channel}")
            post_message(
                token=token,
                channel=channel,
                text=thread_message,
                username=thread_username,
                icon_url=thread_avatar_url,
                icon_emoji=thread_avatar_emoji,
                thread_ts=ts,
            )

    with open(github_output, "a") as f:
        f.write(f"messages={json.dumps(results)}\n")


def cmd_post_comment():
    token = os.environ["GITHUB_TOKEN"]
    repo = os.environ["GITHUB_REPOSITORY"]
    pr_number = os.environ["PR_NUMBER"]
    reviewers = os.environ.get("PICKED_REVIEWERS", "")
    previously_picked = os.environ.get("PREVIOUSLY_PICKED", "")
    messages = os.environ.get("MESSAGES", "")
    previous_messages = os.environ.get("PREVIOUS_MESSAGES", "")
    comment_id = os.environ.get("COMMENT_ID", "")

    prev_ts = json.loads(previous_messages) if previous_messages else {}
    new_ts = json.loads(messages) if messages else {}
    merged_ts = {**prev_ts, **new_ts}

    all_picked = deduplicate_reviewers(previously_picked, reviewers)
    body = build_comment_body(merged_ts, " ".join(all_picked))

    if comment_id and comment_id != "null":
        print(f"Updating existing comment {comment_id} on PR #{pr_number}")
        patch_pr_comment(repo, comment_id, token, body)
        print("Successfully updated PR comment")
    else:
        print(f"Posting new comment to PR #{pr_number}")
        post_pr_comment(repo, pr_number, token, body)
        print("Successfully posted PR comment")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def main():
    commands = {
        "find-comment": cmd_find_comment,
        "build-messages": cmd_build_messages,
        "send-messages": cmd_send_messages,
        "post-comment": cmd_post_comment,
        "select-reviewers": cmd_select_reviewers,
        "pr-size": cmd_pr_size,
    }
    command = sys.argv[1] if len(sys.argv) > 1 else ""
    if command not in commands:
        print(
            f"Unknown command: {command!r}. Available: {', '.join(commands)}",
            file=sys.stderr,
        )
        sys.exit(1)
    commands[command]()


if __name__ == "__main__":
    main()
