from openai import (OpenAI, BadRequestError, NotFoundError, InternalServerError,
                    RateLimitError, APIConnectionError, APITimeoutError)
from flask import Flask, jsonify, render_template, request, session, Response, redirect, stream_with_context
from bs4 import BeautifulSoup
import requests
from urllib.parse import urlparse, urljoin
import hashlib
import time
import re
import os
import json
import traceback
from concurrent.futures import ThreadPoolExecutor
from dotenv import load_dotenv
from prompts import EXTRACT_SYS, CHAT_SYS
from links import collect_candidates, resolve_action_urls
from search import broad_search

load_dotenv()
print("Tavily API key loaded:", bool(os.environ.get("TAVILY_API_KEY")))

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "change-me")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "admin123")
MODEL = os.environ.get("LLM_MODEL", "gemini-3.8-flash")
# value comes from .env (falls back to MODEL)
CHAT_MODEL = os.environ.get("CHAT_MODEL", MODEL)
DB = "roadmaps.json"
UA = {"User-Agent": "Mozilla/5.0 (CivicTaskNavigator/1.0)"}


client = OpenAI(api_key=os.environ.get("LLM_API_KEY"),
                base_url="https://generativelanguage.googleapis.com/v1beta/openai/")

FALLBACK_MODELS = [m.strip() for m in os.environ.get(
    "LLM_FALLBACK_MODELS", "").split(",") if m.strip()]


NO_REASONING = set()


def ask_llm(system, messages, max_tokens):
    """Try MODEL first; on overload (503/429) retry, then fall back to other models."""
    models = [MODEL] + [m for m in FALLBACK_MODELS if m != MODEL]
    last = None
    for model in models:
        for attempt in range(2):
            kw = dict(model=model, max_tokens=max_tokens, temperature=0.1,
                      messages=[{"role": "system", "content": system}] + messages)
            try:
                if model in NO_REASONING:
                    r = client.chat.completions.create(**kw)
                else:
                    try:
                        r = client.chat.completions.create(
                            reasoning_effort="low", **kw)
                    except BadRequestError:      # model doesn't accept reasoning_effort
                        NO_REASONING.add(model)
                        r = client.chat.completions.create(**kw)
                if model != MODEL:
                    print("Used fallback model:", model)
                return r.choices[0].message.content or ""
            except NotFoundError as e:
                last = e
                print(f"Model {model} not found (404), skipping.")
                break
            except (InternalServerError, RateLimitError, APIConnectionError, APITimeoutError) as e:
                last = e
                print(f"{model} attempt {attempt + 1} failed: {e}")
                time.sleep(1)
    raise RuntimeError("Google's AI service is busy or the model is unavailable right now "
                       f"(last error: {last}). Please wait a minute and try again.")


def print_available_models():
    """Print the model ids your key can use, so a wrong LLM_MODEL is easy to fix."""
    try:
        ids = sorted(m.id.replace("models/", "") for m in client.models.list())
        print("Using model:", MODEL, "| chat model:", CHAT_MODEL)
        print("Models available to your key:", [
              i for i in ids if "gemini" in i])
        if not FALLBACK_MODELS:   # auto-pick text-capable Flash models as backups
            skip = ("tts", "live", "image", "embed",
                    "audio", "omni", "native", "computer")
            FALLBACK_MODELS.extend([i for i in ids if "flash" in i and i != MODEL
                                    and not any(k in i for k in skip)][:3])
        print("Fallback models:", FALLBACK_MODELS)
    except Exception as e:
        print("Could not list models:", e)


_cache = None


def load_db():
    global _cache
    if _cache is None:
        _cache = json.load(open(DB)) if os.path.exists(DB) else {}
    return _cache


def save_db(d):
    global _cache
    _cache = d
    json.dump(d, open(DB, "w"), indent=2)


def is_official(url):
    host = (urlparse(url).hostname or "").lower()
    official_domains = ("gov.in", "nic.in", "gov",
                        "gov.uk", "gc.ca", "gov.au", "mil")
    return any(host == d or host.endswith("." + d) for d in official_domains)


# live search of official sites
def search_official(task, location, n=4):
    api_key = os.environ.get("TAVILY_API_KEY")
    if not api_key:
        raise RuntimeError("TAVILY_API_KEY is missing from .env file.")

    q = f"{task} {location} official government website portal India"
    try:
        response = requests.post(
            "https://api.tavily.com/search",
            json={
                "api_key": api_key,
                "query": q,
                "topic": "general",
                "search_depth": "basic",
                "max_results": 10,
                "include_raw_content": True,
                "country": "India",
                "include_domains": ["*.gov.in", "*.nic.in"],
            },
            timeout=30,
        )
        response.raise_for_status()
        data = response.json()

        urls, pages = [], {}
        for result in data.get("results", []):
            url = result.get("url", "")
            if url.startswith("https://") and is_official(url) and url not in urls:
                urls.append(url)
                pages[url] = result.get(
                    "raw_content") or result.get("content") or ""

        print("Official URLs found:", urls)
        urls = urls[:n]
        return urls, {u: pages[u] for u in urls}

    except requests.RequestException as e:
        raise RuntimeError(f"Tavily search failed: {e}")


# fetch + clean
def fetch_text(url, limit=3500):
    try:
        r = requests.get(url, headers=UA, timeout=8)
        r.raise_for_status()

        if "html" not in r.headers.get("content-type", "").lower():
            print(f"Not an HTML page: {url}")
            return None

        s = BeautifulSoup(r.text, "html.parser")
        for t in s(["script", "style", "nav", "footer", "header", "noscript"]):
            t.decompose()

        links = [
            f"{a.get_text(strip=True)[:60]} -> {urljoin(url, a['href'])}"
            for a in s.find_all("a", href=True)
            if re.search(r"form|apply|register|fee|download|pdf|portal",
                         a.get_text() + a["href"], re.I)
        ][:15]

        text = re.sub(r"\s+", " ", s.get_text(" ", strip=True))[:limit]
        if not text:
            print(f"No text extracted from: {url}")
            return None
        return text + "\nUSEFUL LINKS: " + " | ".join(links)

    except requests.RequestException as e:
        print(f"Failed to fetch {url}: {e}")
        return None


# roadmap
def build_roadmap(task, location):
    urls, pages = search_official(task, location)
    if len(urls) < 2:
        try:
            u2, p2 = broad_search(task, location, is_official)
            for u in u2:
                if u not in urls:
                    urls.append(u)
                    pages[u] = p2[u]
        except Exception as e:
            print("Fallback search failed:", e)

    def get_doc(u):
        text = re.sub(r"\s+", " ", pages.get(u) or "").strip()[:2500]
        if len(text) < 500:
            text = fetch_text(u, limit=2500) or text
        return u, text

    # fetching
    with ThreadPoolExecutor(5) as ex:
        docs = {u: t for u, t in ex.map(get_doc, urls) if t}

    print("Pages used for the roadmap:", list(docs))
    if not docs:
        raise RuntimeError(
            "No official government pages could be fetched for this task/location.")

    candidates = collect_candidates(urls, docs.values(), is_official)
    ctx = "\n\n".join(f"URL: {u}\n{t}" for u, t in docs.items())
    prompt = (f"Task: {task}\nLocation: {location}\n\nCANDIDATE LINKS:\n" + "\n".join(candidates)
              + f"\n\nSOURCES:\n{ctx}")

    data = None
    for attempt in range(2):
        out = ask_llm(EXTRACT_SYS, [{"role": "user", "content": prompt}], 3500)
        m = re.search(r"\{.*\}", out, re.S)
        if m:
            try:
                # also fixes trailing commas
                data = json.loads(re.sub(r",\s*([}\]])", r"\1", m.group(0)))
                if data.get("steps"):
                    break
            except json.JSONDecodeError as e:
                print("Malformed JSON:", e)
        print("RAW LLM OUTPUT:", out)
    if not data or not data.get("steps"):
        raise RuntimeError(
            "The AI did not return a usable roadmap. Please try again.")

    for st in data["steps"]:
        if st.get("source_url") not in docs:
            st["source_url"] = list(docs)[0]
    resolve_action_urls(data["steps"], candidates, is_official)
    data.update(sources=list(docs), task=task, location=location,
                fetched_at=time.strftime("%Y-%m-%d %H:%M"), verified=False)
    return data


# routes
@app.route("/")
def index():
    return render_template("index.html")


@app.post("/api/roadmap")
def roadmap():
    j = request.json
    task, loc = j.get("task", "").strip(), j.get("location", "").strip()
    if not task:
        return jsonify(error="Please describe a civic task."), 400
    key = hashlib.md5(f"{task.lower()}|{loc.lower()}".encode()).hexdigest()
    db = load_db()
    if key in db and not j.get("refresh"):
        return jsonify(db[key])
    try:
        data = build_roadmap(task, loc)
    except Exception as e:
        traceback.print_exc()
        return jsonify(error=str(e)), 502
    data["id"] = key
    db[key] = data
    save_db(db)
    return jsonify(data)


def compact(rm):
    """Short plain-text version of the roadmap: far fewer tokens than raw JSON."""
    lines = [f"{rm['title']}: {rm['summary']}"]
    for i, s in enumerate(rm["steps"], 1):
        p = [f"{i}. {s['title']} ({s['type']}): {s['description']}"]
        for k, label in (("office", "Office"), ("fees", "Fee"),
                         ("typical_time", "Time"), ("eligibility", "Eligibility")):
            if s.get(k):
                p.append(f"{label}: {s[k]}")
        if s.get("forms"):
            p.append("Forms: " + ", ".join(s["forms"]))
        if s.get("documents"):
            p.append("Documents: " + ", ".join(s["documents"]))
        if s.get("action_url"):
            p.append("Link: " + s["action_url"])
        lines.append(" | ".join(p))
    return "\n".join(lines)


@app.post("/api/chat")
def chat():
    j = request.json
    rm = load_db().get(j.get("roadmap_id"))
    if not rm:
        return Response("Please generate a roadmap first, then ask me about it.", mimetype="text/plain")
    hist = [{"role": m["role"], "content": m["content"]}
            for m in j.get("history", [])[-6:]]
    hist.append({"role": "user", "content": j["message"]})
    msgs = [{"role": "system", "content": CHAT_SYS + compact(rm)}] + hist

    def gen():
        try:
            stream = client.chat.completions.create(
                model=CHAT_MODEL, messages=msgs, max_tokens=500, temperature=0.1, stream=True)
            for ch in stream:
                if ch.choices and ch.choices[0].delta.content:
                    yield ch.choices[0].delta.content
        except Exception as e:
            print("Chat error:", e)
            yield "\n\nSorry, the AI is busy right now. Please try again in a moment."

    return Response(stream_with_context(gen()), mimetype="text/plain",
                    headers={"X-Accel-Buffering": "no", "Cache-Control": "no-cache"})


# admin dashboard
@app.route("/admin", methods=["GET", "POST"])
def admin():
    if request.method == "POST" and request.form.get("password") == ADMIN_PASSWORD:
        session["admin"] = True
    if not session.get("admin"):
        return render_template("admin.html", login=True)
    return render_template("admin.html", login=False, items=load_db())


@app.route("/admin/logout")
def admin_logout():
    session.pop("admin", None)
    return redirect("/admin")


@app.post("/admin/save/<key>")
def admin_save(key):
    if not session.get("admin"):
        return jsonify(error="unauthorized"), 401
    db = load_db()
    try:
        d = json.loads(request.json["json"])
    except Exception as e:
        return jsonify(error=f"Invalid JSON: {e}"), 400
    d["verified"] = bool(request.json.get("verified"))
    db[key] = d
    save_db(db)
    return jsonify(ok=True)


@app.post("/admin/delete/<key>")
def admin_delete(key):
    if session.get("admin"):
        db = load_db()
        db.pop(key, None)
        save_db(db)
    return jsonify(ok=True)


if __name__ == "__main__":
    print_available_models()
    app.run(debug=False, port=5000)
