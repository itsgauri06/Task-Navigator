"""Finds and validates the official portal link ("action_url") for each roadmap step."""
import re
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse
import requests
import urllib3

urllib3.disable_warnings()
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124 Safari/537.36"}

BAD = re.compile(r"tutorial|user-?guide|manual|faq|/help|\.pdf($|\?)", re.I)
URL_RE = re.compile(r"https?://[^\s)\]>\"'<|]+")


def is_action_candidate(url, is_official):
    return bool(url) and is_official(url) and not BAD.search(url)


def collect_candidates(urls, texts, is_official, limit=40):
    """Official, non-tutorial links seen in the search results and page text."""
    found = []
    for u in list(urls) + [x for t in texts for x in URL_RE.findall(t)]:
        u = u.rstrip(".,;:!?)")
        if u not in found and is_action_candidate(u, is_official):
            found.append(u)
    return found[:limit]


def alive(url):
    try:
        r = requests.head(url, headers=HEADERS, timeout=3,
                          allow_redirects=True, verify=False)
        return r.status_code < 400 or r.status_code in (401, 403, 405, 429)
    except Exception:
        return False


def resolve_action_urls(steps, candidates, is_official):
    def root(u): return "{0.scheme}://{0.netloc}".format(urlparse(u))
    check = []
    for s in steps:
        u = s.get("action_url")

        if is_action_candidate(u, is_official) and u not in candidates:
            check += [x for x in (u, root(u)) if x not in check]
    with ThreadPoolExecutor(8) as ex:
        ok = dict(zip(check, ex.map(alive, check)))
    for s in steps:
        u, good = s.get("action_url"), None
        if is_action_candidate(u, is_official):
            if u in candidates or ok.get(u):
                good = u
            elif ok.get(root(u)):

                good = root(u)
        s["action_url"] = good
        if good:
            s["action_label"] = s.get(
                "action_label") or "Open the official portal"
        else:
            s.pop("action_label", None)
    return steps
