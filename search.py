"""Backup search, used when the main Tavily search finds too few official pages."""
import os
import requests


def broad_search(task, location, is_official, n=5):
    q = f"{task} {location} India official government portal site:gov.in OR site:nic.in"
    r = requests.post("https://api.tavily.com/search", json={
        "api_key": os.environ.get("TAVILY_API_KEY"), "query": q, "search_depth": "advanced",
        "max_results": 10, "include_raw_content": True}, timeout=45)
    r.raise_for_status()
    urls, pages = [], {}
    for x in r.json().get("results", []):
        u = x.get("url", "")
        if u.startswith("http") and is_official(u) and u not in urls:
            urls.append(u)
            pages[u] = x.get("raw_content") or x.get("content") or ""
    print("Fallback search found:", urls)
    return urls[:n], {u: pages[u] for u in urls[:n]}
