import argparse
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from string import Template
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo


ID = re.compile(r"[0-9]{1,19}")
HANDLE = re.compile(r"[A-Za-z0-9_]{1,50}")
JAPAN = ZoneInfo("Asia/Tokyo")
TEMPLATE = Path(__file__).with_name("following.html")
FEED_DIR = "following"
ARCHIVE_LINK = '<a class="following-link" href="./following/">最新のフォロー中</a>'


def timestamp(value):
    if not isinstance(value, str):
        raise ValueError("Timestamp missing from timeline data.")
    try:
        date = datetime.fromisoformat(value)
    except ValueError as error:
        raise ValueError("Invalid timestamp in timeline data.") from error
    if date.tzinfo is None:
        raise ValueError("Timeline timestamps must include a timezone.")
    return date.astimezone(timezone.utc).isoformat(timespec="seconds")


def public_posts(payload):
    if not isinstance(payload, dict):
        raise ValueError("Unexpected X timeline response.")
    posts = payload.get("data")
    if posts is None and payload.get("meta", {}).get("result_count") == 0 and not payload.get("errors"):
        return []
    if not isinstance(posts, list) or (not posts and payload.get("errors")):
        raise ValueError("X did not return a timeline.")

    includes = payload.get("includes", {})
    authors = {
        user["id"]: user["username"]
        for user in includes.get("users", [])
        if user.get("protected") is False
        and not user.get("org_only")
        and not user.get("withheld")
        and ID.fullmatch(user.get("id") or "")
        and HANDLE.fullmatch(user.get("username") or "")
    }
    originals = {post["id"]: post for post in includes.get("posts", includes.get("tweets", []))}
    originals.update((post["id"], post) for post in posts)
    seen = set()
    result = []

    def can_display(post):
        scopes = post.get("scopes") or {}
        return (
            post.get("author_id") in authors
            and not post.get("withheld")
            and isinstance(scopes, dict)
            and not any(scopes.values())
        )

    for post in posts:
        if not can_display(post):
            continue
        references = post.get("referenced_posts", post.get("referenced_tweets", []))
        original = next((ref["id"] for ref in references if ref["type"] == "retweeted"), None)
        if original is not None:
            post = originals.get(original, {})
            if not can_display(post):
                continue
        post_id = post.get("id", "")
        if not ID.fullmatch(post_id) or post_id in seen:
            continue
        result.append({
            "id": post_id,
            "handle": authors[post["author_id"]],
            "created_at": timestamp(post.get("created_at")),
        })
        seen.add(post_id)
    return result


def fetch_timeline():
    secret_names = ("X_API_KEY", "X_API_KEY_SECRET", "X_ACCESS_TOKEN", "X_ACCESS_TOKEN_SECRET")
    credentials = [os.environ.get(name, "").strip() for name in secret_names]
    missing = [name for name, value in zip(secret_names, credentials) if not value]
    if missing:
        raise ValueError("Missing GitHub Actions secrets: " + ", ".join(missing))
    count = int(os.environ.get("X_TIMELINE_MAX_POSTS") or "20")
    if not 10 <= count <= 100:
        raise ValueError("X_TIMELINE_MAX_POSTS must be between 10 and 100.")

    from requests_oauthlib import OAuth1Session

    key, key_secret, token, token_secret = credentials
    with OAuth1Session(
        key, client_secret=key_secret, resource_owner_key=token,
        resource_owner_secret=token_secret,
    ) as session:
        def get(path, params=None):
            response = session.get(
                "https://api.x.com/2/" + path, params=params,
                timeout=(10, 25), allow_redirects=False,
            )
            if response.status_code != 200:
                raise ValueError(f"X API returned HTTP {response.status_code} for {path.rsplit('/', 1)[-1]}.")
            try:
                return response.json()
            except ValueError as error:
                raise ValueError("X API returned invalid JSON.") from error

        user_id = os.environ.get("X_USER_ID", "").strip()
        if not user_id:
            user_id = get("users/me").get("data", {}).get("id", "")
        if not ID.fullmatch(user_id):
            raise ValueError("Could not determine the authenticated X user ID.")
        payload = get(f"users/{user_id}/timelines/reverse_chronological", {
            "max_results": count,
            "expansions": "author_id,referenced_posts",
            "post.fields": "author_id,created_at,referenced_posts,scopes,withheld",
            "user.fields": "protected,org_only,username,withheld",
        })
    return {
        "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "posts": public_posts(payload),
    }


def restore_snapshot(base_url):
    if not base_url.startswith("https://"):
        raise ValueError("GitHub Pages did not return an HTTPS URL.")
    url = f"{base_url.rstrip('/')}/{FEED_DIR}/timeline.json"
    request = Request(url, headers={"Accept": "application/json", "Cache-Control": "no-cache"})
    try:
        with urlopen(request, timeout=20) as response:
            data = response.read(131073)
    except HTTPError as error:
        if error.code == 404:
            return None
        raise
    if len(data) > 131072:
        raise ValueError("Previously published timeline data is too large.")

    snapshot = json.loads(data)
    posts = []
    for post in snapshot["posts"]:
        if not ID.fullmatch(post["id"]) or not HANDLE.fullmatch(post["handle"]):
            raise ValueError("Previously published timeline data is invalid.")
        posts.append({"id": post["id"], "handle": post["handle"], "created_at": timestamp(post["created_at"])})
    return {"updated_at": timestamp(snapshot["updated_at"]), "posts": posts}


def build_page(site, snapshot):
    updated = datetime.fromisoformat(snapshot["updated_at"]).astimezone(JAPAN)
    posts = []
    for post in snapshot["posts"]:
        post_id = post["id"]
        handle = post["handle"]
        date = datetime.fromisoformat(post["created_at"]).astimezone(JAPAN)
        posts.append(f"""<li class="post">
  <div class="post-heading">
    <span class="handle">@{handle}</span>
    <time datetime="{date.isoformat()}">{date:%m/%d %H:%M}</time>
    <a href="https://x.com/{handle}/status/{post_id}" target="_blank" rel="noopener noreferrer">Xで開く</a>
  </div>
  <details data-post-id="{post_id}">
    <summary>本文・画像を表示</summary>
    <div class="embed" aria-live="polite"></div>
    <noscript><p class="message">本文と画像は「Xで開く」から読めます。</p></noscript>
  </details>
</li>""")

    if posts:
        body = '<ol class="posts">\n' + "\n".join(posts) + "\n</ol>"
    else:
        body = '<p class="message empty">今回の取得範囲に表示できる公開ポストがありません。</p>'
    output = site / FEED_DIR
    output.mkdir(exist_ok=True)
    page = Template(TEMPLATE.read_text(encoding="utf-8")).substitute(
        updated_iso=updated.isoformat(), updated_label=f"{updated:%Y/%m/%d %H:%M}",
        count=len(posts), body=body,
    )
    (output / "index.html").write_text(page, encoding="utf-8")
    (output / "timeline.json").write_text(json.dumps(snapshot) + "\n", encoding="utf-8")

    dashboard = site / "index.html"
    html = dashboard.read_text(encoding="utf-8")
    if ARCHIVE_LINK not in html:
        if "</header>" not in html:
            raise ValueError("Archive index has no header to link the timeline from.")
        html = html.replace("</header>", ARCHIVE_LINK + "\n</header>", 1)
        style = "<style>.following-link{color:#8ecdf9;font-size:1rem;margin-left:1rem}</style>"
        dashboard.write_text(html.replace("</head>", style + "\n</head>", 1), encoding="utf-8")
    print(f"Prepared {len(posts)} public posts for GitHub Pages.")


def main():
    parser = argparse.ArgumentParser(description="Build the public following page for GitHub Pages.")
    parser.add_argument("mode", choices=("refresh", "restore"))
    parser.add_argument("--site", type=Path, default=Path.cwd())
    args = parser.parse_args()
    try:
        if args.mode == "refresh":
            snapshot = fetch_timeline()
        else:
            snapshot = restore_snapshot(os.environ.get("PAGES_BASE_URL", ""))
        if snapshot is None:
            print("No previously published following page. Publishing the existing archive.")
        else:
            build_page(args.site, snapshot)
    except (ValueError, KeyError, OSError, TypeError) as error:
        if isinstance(error, HTTPError):
            reason = f"previous Pages snapshot returned HTTP {error.code}"
        elif isinstance(error, URLError):
            reason = "previous Pages snapshot could not be reached"
        elif isinstance(error, OSError):
            reason = "network or file operation failed"
        else:
            reason = str(error)
        print("Timeline build failed: " + reason, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
