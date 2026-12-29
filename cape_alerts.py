"""Minecraft cape alerts for Discord.

Checks a few websites for new official Minecraft capes and posts them to a
Discord channel through a webhook. It runs once and stops, so a schedule
(GitHub Actions) has to start it. It only uses Python's standard library.

Settings (environment variables):
  DISCORD_WEBHOOK   required, the webhook link for your channel. Keep it secret.
  DISCORD_ROLE_ID   optional, a role to ping with each alert.
  TEST_CAPE         optional, for example "snow golem". Posts that cape as a
                    test alert and changes nothing else.
"""

import datetime as dt
import gzip
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

STATE_FILE = Path("seen.json")

CATALOG_URL = "https://mcprofiles.me/api/capes/explore"
CATALOG_PAGE = "https://mcprofiles.me/capes/official/"
WIKI_URL = "https://minecraft.wiki/w/Cape"
NEWS_PAGE = "https://www.minecraft.net/en-us/articles"
NEWS_SITEMAP = "https://www.minecraft.net/en-us/sitemap.xml"
NEWS_ARTICLE = "https://www.minecraft.net/en-us/article/"

CAPE_WORDS_NEEDED = 3      # an article must say "cape" this often to count
MAX_ARTICLES_PER_RUN = 15  # the rest wait for the next run
MAX_ARTICLE_AGE_DAYS = 14  # ignore old articles that reappear
MAX_SINGLE_ALERTS = 8      # more new capes than this become one summary
FAILS_BEFORE_WARNING = 24  # about two days of checks every two hours
HEARTBEAT_DAYS = 30        # touch the saved file so GitHub keeps the schedule on

GREEN, GOLD, GREY = 0x55A630, 0xF2B632, 0x8A8F98


# ---------- small helpers ----------

def log(message):
    print(message, flush=True)


def fetch(url):
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    about = f" (+https://github.com/{repo})" if repo else ""
    request = urllib.request.Request(url, headers={
        "User-Agent": f"CapeAlerts/1.0{about}",
        "Accept": "*/*",
        "Accept-Language": "en",
        "Accept-Encoding": "gzip",
    })
    with urllib.request.urlopen(request, timeout=40) as response:
        body = response.read()
        if response.headers.get("Content-Encoding") == "gzip":
            body = gzip.decompress(body)
    return body.decode("utf-8", "replace")


def cape_key(name):
    """'Snow Golem Cape' and 'Snow Golem' both become 'snowgolem'."""
    name = re.sub(r"\bcape\b", "", name.lower())
    return re.sub(r"[^a-z0-9]", "", name)


def with_cape(name):
    return name if "cape" in name.lower() else f"{name} Cape"


def plain_text(fragment):
    fragment = re.sub(r"(?is)<(script|style|noscript)\b.*?</\1>", " ", fragment)
    fragment = re.sub(r"(?s)<[^>]+>", " ", fragment)
    return re.sub(r"\s+", " ", html.unescape(fragment)).strip()


def meta_tag(page, wanted):
    for tag in re.findall(r"(?is)<meta\b[^>]*>", page):
        found = {k.lower(): v for k, _, v in
                 re.findall(r"""([\w:-]+)\s*=\s*(["'])(.*?)\2""", tag, re.S)}
        if wanted in (found.get("name"), found.get("property")):
            return html.unescape(found.get("content", "")).strip()
    return ""


# ---------- where cape names come from ----------

def capes_from_catalog():
    """MCProfiles' documented public list of official capes."""
    found = {}
    for cape in json.loads(fetch(CATALOG_URL))["knownCapes"]:
        name = with_cape(cape["displayName"])
        found[cape_key(name)] = {
            "name": name,
            "link": CATALOG_PAGE + cape["slug"],
            "about": cape.get("description") or "",
            "image": cape.get("textureUrl") or "",
            "source": "MCProfiles",
        }
    return found


def capes_from_wiki():
    """The wiki's release table, plus its list of announced capes."""
    page = fetch(WIKI_URL)
    found = {}
    for section in ("Announced_capes", "Cape_release_history"):
        start = re.search(rf"""<[^>]*\bid=["']{section}["']""", page)
        if not start:
            continue
        rest = page[start.end():]
        # Skip this section's own heading, then stop at the next one.
        rest = re.split(r"(?i)</h[2-4]>", rest, maxsplit=1)[-1]
        rest = re.split(r"(?i)<h[2-4]\b", rest, maxsplit=1)[0]
        links = re.findall(
            r"""(?is)<a\b[^>]*\bhref=["'](/w/[^"'#?]+)[^>]*>(.*?)</a>""", rest)
        for href, label in links:
            name = plain_text(label)
            if not re.search(r"(?i)\bcape$", name) or ":" in href:
                continue
            found.setdefault(cape_key(name), {
                "name": name[:80],
                "link": "https://minecraft.wiki" + href,
                "about": "",
                "image": "",
                "source": "Minecraft Wiki",
            })
    return found


CAPE_SOURCES = {"MCProfiles": capes_from_catalog, "Minecraft Wiki": capes_from_wiki}


# ---------- Minecraft.net news ----------

def slugs_from_news_page():
    page = fetch(NEWS_PAGE)
    return {s: None for s in re.findall(r"/en-us/article/([a-z0-9-]+)", page)}


def slugs_from_sitemap():
    entries = re.findall(
        r"<loc>\s*https://www\.minecraft\.net/en-us/article/([^<\s/]+)/?\s*</loc>"
        r"(?:\s*<lastmod>\s*([^<\s]+))?", fetch(NEWS_SITEMAP))
    return {slug: changed or None for slug, changed in entries}


NEWS_SOURCES = {"Minecraft.net news": slugs_from_news_page,
                "Minecraft.net sitemap": slugs_from_sitemap}


def is_recent(changed):
    if not changed:
        return True
    try:
        day = dt.date.fromisoformat(changed[:10])
    except ValueError:
        return True
    return (dt.datetime.now(dt.timezone.utc).date() - day).days <= MAX_ARTICLE_AGE_DAYS


def cape_article(slug):
    """Return the article's details if it is really about capes, else None."""
    page = fetch(NEWS_ARTICLE + slug)
    title = meta_tag(page, "og:title")
    if not title:
        match = re.search(r"(?is)<title[^>]*>(.*?)</title>", page)
        title = plain_text(match.group(1)) if match else slug.replace("-", " ").title()
    about = meta_tag(page, "og:description") or meta_tag(page, "description")
    words = f"{title} {about} {plain_text(page)}"
    if len(re.findall(r"(?i)\bcapes?\b", words)) < CAPE_WORDS_NEEDED:
        return None
    return {"title": re.sub(r"\s*\|\s*Minecraft\s*$", "", title), "about": about,
            "link": NEWS_ARTICLE + slug}


# ---------- Discord ----------

def webhook_url():
    url = os.environ.get("DISCORD_WEBHOOK", "").strip()
    if not re.fullmatch(r"https://(?:ptb\.|canary\.)?discord(?:app)?\.com"
                        r"/api/(?:v\d+/)?webhooks/\d+/[\w-]+", url):
        sys.exit("The DISCORD_WEBHOOK secret is missing or isn't a Discord webhook link.")
    return url


def post(embed, ping=True):
    role = os.environ.get("DISCORD_ROLE_ID", "").strip()
    message = {"username": "Cape Alerts", "embeds": [embed],
               "allowed_mentions": {"parse": []}}
    if ping and role.isdigit():
        message["content"] = f"<@&{role}>"
        message["allowed_mentions"] = {"roles": [role]}
    data = json.dumps(message).encode()
    for attempt in range(4):
        request = urllib.request.Request(webhook_url(), data=data, headers={
            "Content-Type": "application/json", "User-Agent": "CapeAlerts/1.0"})
        try:
            with urllib.request.urlopen(request, timeout=30):
                time.sleep(1)
                return
        except urllib.error.HTTPError as error:
            if error.code != 429 or attempt == 3:
                raise RuntimeError(f"Discord refused the message (HTTP {error.code})") from None
            try:
                wait = float(error.headers.get("Retry-After") or 5)
            except ValueError:
                wait = 5
            time.sleep(min(wait, 60) + 0.5)


def cape_embed(cape, heading="New cape"):
    about = cape["about"]
    if cape["source"] == "MCProfiles":
        # The cape's own page has a better "how to get it" line than the list.
        try:
            about = meta_tag(fetch(cape["link"]), "description") or about
        except Exception as error:
            log(f"  no extra details for {cape['name']}: {error}")
    embed = {
        "title": f"{heading}: {cape['name']}"[:250],
        "url": cape["link"],
        "description": (about or "Open the link to see how to get it.")[:1000],
        "color": GREEN,
        "footer": {"text": f"Source: {cape['source']}. Check the end date on the page."},
    }
    if cape["image"].startswith(("https://", "http://")):
        embed["thumbnail"] = {"url": cape["image"].replace("http://", "https://", 1)}
    return embed


def article_embed(article):
    return {
        "title": f"Cape news: {article['title']}"[:250],
        "url": article["link"],
        "description": (article["about"] or "A new Minecraft.net post mentions capes.")[:1000],
        "color": GOLD,
        "footer": {"text": "Source: Minecraft.net"},
    }


# ---------- memory between runs ----------

def load_state():
    state = {"capes": [], "articles": [], "ready": [], "fails": {}, "heartbeat": ""}
    if STATE_FILE.exists():
        state.update(json.loads(STATE_FILE.read_text("utf-8")))
    return state


def save_state(state):
    state["capes"] = sorted(set(state["capes"]))
    state["articles"] = sorted(set(state["articles"]))
    temporary = STATE_FILE.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, indent=1) + "\n", "utf-8")
    temporary.replace(STATE_FILE)


# ---------- the check itself ----------

def read_sources(sources, state):
    """Read each site. One broken site never stops the others."""
    results = {}
    for name, reader in sources.items():
        try:
            found = reader()
            if not found:
                raise ValueError("the page had nothing on it that I recognise")
            results[name] = found
            state["fails"].pop(name, None)
            log(f"{name}: read {len(found)} entries")
        except Exception as error:
            state["fails"][name] = state["fails"].get(name, 0) + 1
            log(f"{name}: FAILED ({error})")
    return results


def check_capes(state):
    results = read_sources(CAPE_SOURCES, state)
    new = {}
    # Learn every newly added site first, so its old capes aren't announced.
    for name, found in results.items():
        if name not in state["ready"]:
            state["capes"] += list(found)
            state["ready"].append(name)
    for found in results.values():
        for key, cape in found.items():
            if key not in state["capes"]:
                new.setdefault(key, cape)

    if len(new) > MAX_SINGLE_ALERTS:
        names = "\n".join(f"• [{c['name']}]({c['link']})" for c in new.values())
        post({"title": f"{len(new)} capes were just added", "color": GREEN,
              "description": names[:3900]})
        state["capes"] += list(new)
        save_state(state)
    else:
        for key, cape in new.items():
            log(f"New cape: {cape['name']}")
            post(cape_embed(cape))
            state["capes"].append(key)
            save_state(state)  # saved straight away, so it is never posted twice
    return bool(results)


def check_news(state):
    results = read_sources(NEWS_SOURCES, state)
    for name, found in results.items():
        if name not in state["ready"]:
            state["articles"] += list(found)
            state["ready"].append(name)
    known, waiting = set(state["articles"]), []
    for found in results.values():
        for slug, changed in found.items():
            if slug in known:
                continue
            known.add(slug)
            if is_recent(changed):
                waiting.append(slug)
            else:
                state["articles"].append(slug)

    for slug in waiting[:MAX_ARTICLES_PER_RUN]:
        try:
            article = cape_article(slug)
        except urllib.error.HTTPError as error:
            if error.code in (404, 410):
                state["articles"].append(slug)
            continue
        except Exception as error:
            log(f"  couldn't open {slug}, will try again next time: {error}")
            continue
        if article:
            log(f"Cape news: {article['title']}")
            post(article_embed(article))
        state["articles"].append(slug)
        save_state(state)
    return bool(results)


def warn_about_broken_sites(state):
    for name, count in state["fails"].items():
        if count == FAILS_BEFORE_WARNING:
            post({"title": f"I can't read {name} at the moment", "color": GREY,
                  "description": "It has failed for about two days, so its layout may have "
                                 "changed. The other sites are still being checked."}, ping=False)


def send_test(wanted):
    capes = capes_from_catalog()
    cape = capes.get(cape_key(wanted))
    if not cape:
        sys.exit(f"No cape called '{wanted}' on MCProfiles. Try 'snow golem'.")
    post(cape_embed(cape, "Test alert"), ping=False)
    log("Test alert sent.")


def main():
    webhook_url()  # stop early with a clear message if the secret is wrong
    wanted = os.environ.get("TEST_CAPE", "").strip()
    if wanted:
        return send_test(wanted)

    state = load_state()
    first_run = not state["ready"]
    try:
        any_site = [check_capes(state), check_news(state)]
        warn_about_broken_sites(state)
        if first_run and state["ready"]:
            post({"title": "Cape alerts are on", "color": GREEN,
                  "description": f"I know about {len(set(state['capes']))} cape names already, "
                                 "so I'll only post when something new turns up.\n\n"
                                 f"Watching: {', '.join(state['ready'])}"}, ping=False)
        today = dt.datetime.now(dt.timezone.utc).date()
        last = state["heartbeat"]
        if not last or (today - dt.date.fromisoformat(last)).days >= HEARTBEAT_DAYS:
            state["heartbeat"] = today.isoformat()
    finally:
        save_state(state)
    if not any(any_site):
        sys.exit("None of the sites could be read this time.")
    log("Done.")


if __name__ == "__main__":
    main()
