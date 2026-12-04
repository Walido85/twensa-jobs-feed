#!/usr/bin/env python3
"""
Twensa Jobs Feed Aggregator (v2.2)
Tunisia sources:
  1. TunisieTravail (WordPress REST API + RSS fallback — zero keys required)
  2. Keejob (curl_cffi Chrome TLS — fetches detail pages for real company name & job description)
  3. Tanitjobs (SCRAPERAPI_KEY / PROXY_URL bypass + curl_cffi + Playwright fallback)
Gulf & International sources:
  4. ATCT (Official Tunisian Technical Cooperation Agency — multi-paragraph description)
  5. Jobicy (Verified Remote JSON API)
  6. ReliefWeb, Jooble, Adzuna (Optional via GitHub Secrets)
"""

from __future__ import annotations

import hashlib
import html
import json
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urljoin, urlsplit, urlunsplit

import requests
from bs4 import BeautifulSoup

try:
    from curl_cffi import requests as cffi_requests
except ImportError:
    cffi_requests = None

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None

OUTPUT_PATH = Path("data/jobs.json")
REQUEST_TIMEOUT = 25

BROWSER_HEADERS = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "fr-TN,fr;q=0.9,en-US;q=0.8,en;q=0.7",
    "Cache-Control": "no-cache",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "same-origin",
    "Sec-Fetch-User": "?1",
}

API_USER_AGENT = "TwensaJobsBot/2.2 (+https://twensa.net)"

GULF_KEYWORDS = (
    "qatar", "doha", "uae", "united arab emirates", "dubai", "abu dhabi", "sharjah",
    "saudi", "arabie saoudite", "riyadh", "jeddah", "dammam", "kuwait", "koweit",
    "koweït", "oman", "muscat", "bahrain", "manama", "emirats", "émirats"
)

TUNISIA_KEYWORDS = (
    "tunisia", "tunisie", "tunis", "sfax", "sousse", "monastir", "nabeul",
    "bizerte", "gabes", "gabès", "ariana", "ben arous", "manouba", "kram",
    "lac 1", "lac 2", "berges du lac", "grombalia", "soukra", "charguia",
    "kairouan", "gafsa", "tozeur", "mahdia", "medenine", "djerba", "hammamet"
)

TUNISIA_CITIES = (
    "Tunis", "Ariana", "Ben Arous", "Manouba", "Sfax", "Sousse", "Monastir",
    "Nabeul", "Bizerte", "Gabès", "Kairouan", "Gafsa", "Mahdia", "Médenine",
    "Djerba", "Hammamet", "Les Berges du Lac", "La Soukra", "Charguia", "Centre Urbain Nord"
)


def clean_text(value: Any, max_len: int = 340) -> str:
    if not value:
        return ""
    text = html.unescape(str(value))
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > max_len:
        text = text[: max_len - 1].rsplit(" ", 1)[0].rstrip(" ,;:") + "…"
    return text


def clean_https_url(value: Any, max_len: int = 495) -> str:
    url = str(value or "").strip()
    if not url.startswith("https://"):
        return ""
    return url[:max_len]


def strip_query(url: str) -> str:
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, parts.path.rstrip("/") + "/", "", ""))


def detect_region(country: str, location: str, title: str = "") -> str:
    haystack = f"{country} {location} {title}".lower()
    if any(k in haystack for k in TUNISIA_KEYWORDS):
        return "tunisia"
    if any(k in haystack for k in GULF_KEYWORDS):
        return "gulf"
    return "international"


def detect_work_mode(text: str, default: str = "onsite") -> str:
    lower = (text or "").lower()
    if "hybrid" in lower or "hybride" in lower:
        return "hybrid"
    if any(k in lower for k in ("remote", "télétravail", "teletravail", "telecommute", "anywhere")):
        return "remote"
    return default


def detect_tunisia_city(text: str) -> str:
    lower = (text or "").lower()
    for city in TUNISIA_CITIES:
        if city.lower() in lower:
            return f"{city}, Tunisie" if "tunisie" not in city.lower() else city
    return "Tunisie"


def detect_contract(text: str) -> str:
    for ctype in ("CDI", "CDD", "SIVP", "CIVP", "Stage", "Freelance", "Temps plein", "Temps partiel"):
        if re.search(rf"\b{re.escape(ctype)}\b", text or "", re.I):
            return ctype
    return ""


def parse_iso_date(raw: str | None) -> str:
    if not raw:
        return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    raw = str(raw).strip()
    formats = (
        "%Y-%m-%dT%H:%M:%S%z",
        "%Y-%m-%dT%H:%M:%S.%f%z",
        "%Y-%m-%dT%H:%M:%SZ",
        "%Y-%m-%dT%H:%M:%S.%fZ",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d",
        "%d/%m/%Y",
        "%a, %d %b %Y %H:%M:%S %z",
    )
    for fmt in formats:
        try:
            dt = datetime.strptime(raw.replace("Z", "+0000"), fmt)
            if dt.tzinfo is not None:
                dt = dt.astimezone(timezone.utc)
            return dt.strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def make_hash(source_slug: str, external_id: str, apply_url: str) -> str:
    seed = f"{source_slug}|{external_id or apply_url}".encode("utf-8")
    return hashlib.sha256(seed).hexdigest()


def extract_jsonld_jobposting(soup: BeautifulSoup) -> dict[str, Any] | None:
    for script in soup.find_all("script", type="application/ld+json"):
        raw = script.string or script.get_text()
        if not raw or "JobPosting" not in raw:
            continue
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            continue

        candidates: list[dict[str, Any]] = []
        if isinstance(data, dict):
            if "@graph" in data and isinstance(data["@graph"], list):
                candidates.extend(x for x in data["@graph"] if isinstance(x, dict))
            else:
                candidates.append(data)
        elif isinstance(data, list):
            candidates.extend(x for x in data if isinstance(x, dict))

        for obj in candidates:
            obj_type = obj.get("@type")
            if obj_type == "JobPosting" or (isinstance(obj_type, list) and "JobPosting" in obj_type):
                return obj
    return None


def normalize_job(
    *,
    source_slug: str,
    source_name: str,
    trust_tier: str,
    external_id: str,
    title: str,
    company: str,
    company_logo: str = "",
    country: str,
    location: str,
    region: str,
    work_mode: str,
    contract_type: str,
    category: str,
    salary: str,
    excerpt: str,
    apply_url: str,
    published_at: str,
    expires_at: str | None = None,
) -> dict[str, Any] | None:
    title = clean_text(title, 220)
    apply_url = (apply_url or "").strip()
    if not title or not apply_url.startswith(("http://", "https://")):
        return None

    return {
        "job_hash": make_hash(source_slug, str(external_id), apply_url),
        "source_slug": source_slug,
        "source_name": source_name,
        "trust_tier": trust_tier,
        "title": title,
        "company": clean_text(company, 140) or source_name,
        "company_logo": clean_https_url(company_logo),
        "country": clean_text(country, 90) or "International",
        "location": clean_text(location, 140) or clean_text(country, 90) or "International",
        "region": region if region in ("tunisia", "gulf", "international") else "international",
        "work_mode": work_mode if work_mode in ("remote", "onsite", "hybrid") else "onsite",
        "contract_type": clean_text(contract_type, 60),
        "category": clean_text(category, 90),
        "salary": clean_text(salary, 100),
        "excerpt": clean_text(excerpt, 340),
        "apply_url": apply_url,
        "published_at": parse_iso_date(published_at),
        "expires_at": parse_iso_date(expires_at) if expires_at else None,
    }


def fetch_via_scraperapi(urls: list[str], tag: str) -> dict[str, str]:
    api_key = os.getenv("SCRAPERAPI_KEY", "").strip()
    if not api_key:
        return {}
    results: dict[str, str] = {}
    for url in urls:
        try:
            proxy_url = "https://api.scraperapi.com/?" + urlencode({
                "api_key": api_key,
                "url": url,
            })
            r = requests.get(proxy_url, timeout=60)
            if r.status_code == 200 and len(r.text) > 2000:
                results[url] = r.text
                print(f"[{tag}] ScraperAPI HTTP 200 on {url}")
            else:
                print(f"[{tag}] ScraperAPI HTTP {r.status_code} on {url}", file=sys.stderr)
        except Exception as exc:
            print(f"[{tag}] ScraperAPI error on {url}: {exc}", file=sys.stderr)
    return results


def fetch_via_curl_cffi(urls: list[str], tag: str, warmup_url: str = "") -> dict[str, str]:
    results: dict[str, str] = {}
    if cffi_requests is None:
        return results

    proxy_url = os.getenv("PROXY_URL", "").strip()
    proxies = {"http": proxy_url, "https": proxy_url} if proxy_url else None

    try:
        with cffi_requests.Session(impersonate="chrome", proxies=proxies) as s:
            if warmup_url:
                w = s.get(warmup_url, headers=BROWSER_HEADERS, timeout=REQUEST_TIMEOUT)
                print(f"[{tag}] curl_cffi warmup HTTP {w.status_code}")
                time.sleep(1.0)
            for url in urls:
                headers = dict(BROWSER_HEADERS)
                if warmup_url:
                    headers["Referer"] = warmup_url
                r = s.get(url, headers=headers, timeout=REQUEST_TIMEOUT)
                if r.status_code == 200 and len(r.text) > 2000:
                    results[url] = r.text
                else:
                    print(
                        f"[{tag}] curl_cffi HTTP {r.status_code} on {url} "
                        f"(server={r.headers.get('server', 'unknown')})",
                        file=sys.stderr,
                    )
                time.sleep(0.8)
    except Exception as exc:
        print(f"[{tag}] curl_cffi error: {exc}", file=sys.stderr)

    return results


def fetch_via_playwright(urls: list[str], tag: str, warmup_url: str = "") -> dict[str, str]:
    results: dict[str, str] = {}
    if sync_playwright is None:
        return results

    proxy_url = os.getenv("PROXY_URL", "").strip()
    launch_kwargs: dict[str, Any] = {
        "headless": True,
        "args": [
            "--disable-blink-features=AutomationControlled",
            "--no-sandbox",
            "--disable-dev-shm-usage",
        ],
    }
    if proxy_url:
        launch_kwargs["proxy"] = {"server": proxy_url}

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(**launch_kwargs)
            context = browser.new_context(
                locale="fr-TN",
                timezone_id="Africa/Tunis",
                viewport={"width": 1366, "height": 900},
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/131.0.0.0 Safari/537.36"
                ),
            )
            page = context.new_page()
            page.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined});")

            if warmup_url:
                page.goto(warmup_url, wait_until="domcontentloaded", timeout=35000)
                page.wait_for_timeout(2500)

            for url in urls:
                resp = page.goto(url, wait_until="domcontentloaded", timeout=35000)
                page.wait_for_timeout(3000)
                status = resp.status if resp else 0
                html_text = page.content()
                if status == 200 and len(html_text) > 2000 and "Attention Required!" not in html_text:
                    results[url] = html_text
                else:
                    print(f"[{tag}] Playwright HTTP {status} on {url} (title='{clean_text(page.title(), 60)}')", file=sys.stderr)
            browser.close()
    except Exception as exc:
        print(f"[{tag}] Playwright error: {exc}", file=sys.stderr)

    return results


def parse_tanitjobs_listing_html(html_text: str, base_url: str) -> list[dict[str, Any]]:
    soup = BeautifulSoup(html_text, "html.parser")
    jobs: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for a in soup.find_all("a", href=True):
        full_url = urljoin(base_url, a["href"])
        m = re.search(r"tanitjobs\.com/job/(\d+)/", full_url)
        if not m:
            continue
        job_id = m.group(1)
        if job_id in seen_ids:
            continue

        title = clean_text(a.get_text(" ", strip=True), 220)
        if not title or len(title) < 4 or title.lower() in ("voir plus", "postuler", "détails"):
            continue

        seen_ids.add(job_id)
        detail_url = strip_query(full_url)

        card = a.find_parent("article") or a.find_parent("div", class_=re.compile(r"listing|job|card|media", re.I))
        company = ""
        location = "Tunisie"
        contract = ""
        published = ""
        excerpt = ""
        logo = ""

        if card is not None:
            img = card.find("img", src=True)
            if img:
                src = urljoin(base_url, img.get("data-src") or img["src"])
                if src.startswith("https://") and not any(x in src.lower() for x in ("placeholder", "default", "logo-tanit")):
                    logo = src
            comp_el = card.select_one(".listing-item-company, .company, [class*='company']")
            if comp_el:
                company = clean_text(comp_el.get_text(" ", strip=True), 140)
            loc_el = card.select_one(".listing-item-location, .location, [class*='location']")
            if loc_el:
                location = clean_text(loc_el.get_text(" ", strip=True), 140)
            date_el = card.select_one(".listing-item-date, time, [class*='date']")
            if date_el:
                dm = re.search(r"\d{2}/\d{2}/\d{4}|\d{4}-\d{2}-\d{2}", clean_text(date_el.get_text(" ", strip=True), 30))
                if dm:
                    published = dm.group(0)
            desc_el = card.select_one(".listing-item-desc, .description, p")
            if desc_el:
                excerpt = clean_text(desc_el.get_text(" ", strip=True), 340)
            card_text = clean_text(card.get_text(" ", strip=True), 600)
            contract = detect_contract(card_text)
            if not published:
                dm = re.search(r"\b(\d{2}/\d{2}/\d{4})\b", card_text)
                if dm:
                    published = dm.group(1)

        item = normalize_job(
            source_slug="tanitjobs",
            source_name="Tanitjobs",
            trust_tier="verified_feed",
            external_id=job_id,
            title=title,
            company=company or "Entreprise en Tunisie",
            company_logo=logo,
            country="Tunisia",
            location=location or "Tunisie",
            region="tunisia",
            work_mode=detect_work_mode(f"{title} {location} {contract} {excerpt}", "onsite"),
            contract_type=contract,
            category="",
            salary="",
            excerpt=excerpt or f"Offre d'emploi en Tunisie publiée sur Tanitjobs ({location or 'Tunisie'}).",
            apply_url=detail_url,
            published_at=published,
            expires_at=None,
        )
        if item:
            jobs.append(item)

    return jobs


def fetch_tanitjobs() -> list[dict[str, Any]]:
    warmup_url = "https://www.tanitjobs.com/"
    list_urls = [
        "https://www.tanitjobs.com/jobs/",
        "https://www.tanitjobs.com/jobs/?page=2",
    ]

    pages = fetch_via_scraperapi(list_urls, "Tanitjobs")
    if not pages:
        pages = fetch_via_curl_cffi(list_urls, "Tanitjobs", warmup_url=warmup_url)
    if not pages:
        pages = fetch_via_playwright(list_urls, "Tanitjobs", warmup_url=warmup_url)

    if not pages:
        print("[Tanitjobs] Skipped: Cloudflare blocked runner IP (add free SCRAPERAPI_KEY or PROXY_URL secret to unlock).", file=sys.stderr)
        return []

    jobs: list[dict[str, Any]] = []
    for url, html_text in pages.items():
        jobs.extend(parse_tanitjobs_listing_html(html_text, url))

    print(f"[Tanitjobs] Collected {len(jobs)} Tunisia jobs.")
    return jobs


def split_company_title(raw_title: str) -> tuple[str, str]:
    m = re.match(r"^(.+?)\s+(?:recrute|is hiring|cherche|recherche)\s+(.+)$", raw_title, re.I)
    if m:
        return clean_text(m.group(1), 140), clean_text(m.group(2), 220)
    return "Entreprise en Tunisie", clean_text(raw_title, 220)


def fetch_tunisietravail(session: requests.Session) -> list[dict[str, Any]]:
    """Fetch verified Tunisia listings from TunisieTravail WordPress REST API (with RSS fallback)."""
    jobs: list[dict[str, Any]] = []
    wp_api_url = "https://www.tunisietravail.net/wp-json/wp/v2/posts"

    try:
        resp = session.get(
            wp_api_url,
            params={"per_page": 35, "_embed": "1"},
            headers={"Accept": "application/json"},
            timeout=REQUEST_TIMEOUT,
        )
        if resp.status_code == 200:
            posts = resp.json()
            if isinstance(posts, list):
                for post in posts:
                    raw_title = clean_text((post.get("title") or {}).get("rendered"), 220)
                    link = str(post.get("link") or "").strip()
                    if not raw_title or not link:
                        continue
                    company, role_title = split_company_title(raw_title)
                    raw_excerpt = clean_text((post.get("excerpt") or {}).get("rendered"), 340)
                    content_text = clean_text((post.get("content") or {}).get("rendered"), 900)
                    excerpt = content_text[:340] if len(raw_excerpt) < 90 and len(content_text) > len(raw_excerpt) else raw_excerpt
                    combined = f"{raw_title} {excerpt} {content_text}"

                    logo = ""
                    embedded = post.get("_embedded") or {}
                    media_list = embedded.get("wp:featuredmedia") or []
                    if isinstance(media_list, list) and media_list and isinstance(media_list[0], dict):
                        logo = str(media_list[0].get("source_url") or "")

                    location = detect_tunisia_city(combined)
                    item = normalize_job(
                        source_slug="tunisietravail",
                        source_name="TunisieTravail",
                        trust_tier="verified_feed",
                        external_id=str(post.get("id", "")),
                        title=role_title,
                        company=company,
                        company_logo=logo,
                        country="Tunisia",
                        location=location,
                        region="tunisia",
                        work_mode=detect_work_mode(combined, "onsite"),
                        contract_type=detect_contract(combined),
                        category="",
                        salary="",
                        excerpt=excerpt or content_text,
                        apply_url=link,
                        published_at=str(post.get("date_gmt") or post.get("date") or ""),
                        expires_at=None,
                    )
                    if item:
                        jobs.append(item)

                print(f"[TunisieTravail] Collected {len(jobs)} Tunisia jobs via WP REST API.")
                return jobs
        else:
            print(f"[TunisieTravail] WP REST API returned HTTP {resp.status_code}, trying RSS...", file=sys.stderr)
    except Exception as exc:
        print(f"[TunisieTravail] WP REST API error ({exc}), trying RSS...", file=sys.stderr)

    try:
        r = session.get("https://www.tunisietravail.net/feed/", timeout=REQUEST_TIMEOUT)
        if r.status_code == 200:
            root = ET.fromstring(r.content)
            for item_el in root.findall(".//item")[:35]:
                raw_title = clean_text(item_el.findtext("title"), 220)
                link = (item_el.findtext("link") or "").strip()
                desc = clean_text(item_el.findtext("description"), 340)
                pub = (item_el.findtext("pubDate") or "").strip()
                company, role_title = split_company_title(raw_title)
                combined = f"{raw_title} {desc}"
                item = normalize_job(
                    source_slug="tunisietravail",
                    source_name="TunisieTravail",
                    trust_tier="verified_feed",
                    external_id=link,
                    title=role_title,
                    company=company,
                    country="Tunisia",
                    location=detect_tunisia_city(combined),
                    region="tunisia",
                    work_mode=detect_work_mode(combined, "onsite"),
                    contract_type=detect_contract(combined),
                    category="",
                    salary="",
                    excerpt=desc,
                    apply_url=link,
                    published_at=pub,
                    expires_at=None,
                )
                if item:
                    jobs.append(item)
            print(f"[TunisieTravail] Collected {len(jobs)} Tunisia jobs via RSS.")
    except Exception as exc:
        print(f"[TunisieTravail] RSS fallback failed: {exc}", file=sys.stderr)

    return jobs


def parse_keejob_detail_html(html_text: str, fallback_company: str, fallback_location: str) -> dict[str, Any]:
    """Extract real company name, full description, contract, salary, and dates from a Keejob detail page."""
    soup = BeautifulSoup(html_text, "html.parser")
    data: dict[str, Any] = {
        "company": fallback_company,
        "location": fallback_location,
        "contract": "",
        "salary": "",
        "excerpt": "",
        "published": "",
        "expires": None,
        "logo": "",
        "work_mode": "onsite",
    }

    jp = extract_jsonld_jobposting(soup)
    if jp:
        org = jp.get("hiringOrganization")
        if isinstance(org, dict):
            name = clean_text(org.get("name"), 140)
            if name:
                data["company"] = name
            raw_logo = org.get("logo")
            if isinstance(raw_logo, dict):
                data["logo"] = str(raw_logo.get("url") or "")
            elif isinstance(raw_logo, str):
                data["logo"] = raw_logo
        elif isinstance(org, str) and org.strip():
            data["company"] = clean_text(org, 140)

        desc = clean_text(jp.get("description"), 340)
        if len(desc) >= 40:
            data["excerpt"] = desc

        emp_type = jp.get("employmentType")
        if isinstance(emp_type, list):
            data["contract"] = ", ".join(clean_text(x, 30) for x in emp_type if x)
        elif emp_type:
            data["contract"] = clean_text(emp_type, 60)

        loc = jp.get("jobLocation")
        loc_obj = loc[0] if isinstance(loc, list) and loc else loc
        if isinstance(loc_obj, dict):
            addr = loc_obj.get("address")
            if isinstance(addr, dict):
                parts = [clean_text(addr.get(k), 60) for k in ("addressLocality", "addressRegion") if addr.get(k)]
                if parts:
                    data["location"] = ", ".join(dict.fromkeys(parts))

        if jp.get("datePosted"):
            data["published"] = str(jp.get("datePosted"))
        if jp.get("validThrough"):
            data["expires"] = str(jp.get("validThrough"))

        loc_type = str(jp.get("jobLocationType") or "")
        data["work_mode"] = detect_work_mode(f"{loc_type} {data['excerpt']} {data['contract']}", "onsite")

    if not data["company"] or data["company"] == "Entreprise en Tunisie":
        comp_link = soup.select_one("a[href*='/offres-emploi/companies/'], .company-name, h2.company, .employer-name")
        if comp_link:
            cname = clean_text(comp_link.get_text(" ", strip=True), 140)
            if cname and len(cname) >= 2:
                data["company"] = cname

    if len(data["excerpt"]) < 50:
        desc_container = soup.select_one(
            ".block_a.span12, .job-description, #job-description, [itemprop='description'], article .description"
        )
        if desc_container:
            txt = clean_text(desc_container.get_text(" ", strip=True), 340)
            if len(txt) >= 40:
                data["excerpt"] = txt

    if len(data["excerpt"]) < 50:
        good_paras: list[str] = []
        for el in soup.select("main p, article p, .block_white p, .content p, section p"):
            ptxt = clean_text(el.get_text(" ", strip=True), 340)
            low = ptxt.lower()
            if len(ptxt) < 45:
                continue
            if any(skip in low for skip in ("cookies", "newsletter", "inscrivez-vous", "tous droits réservés", "keejob")):
                continue
            if ptxt == data["company"]:
                continue
            good_paras.append(ptxt)
            if len(" ".join(good_paras)) >= 260:
                break
        if good_paras:
            data["excerpt"] = clean_text(" ".join(good_paras), 340)

    if len(data["excerpt"]) < 40:
        meta_desc = soup.find("meta", attrs={"name": "description"})
        if meta_desc and meta_desc.get("content"):
            data["excerpt"] = clean_text(meta_desc["content"], 340)

    return data


def fetch_keejob() -> list[dict[str, Any]]:
    """Fetch Tunisia listings + detail descriptions from Keejob using curl_cffi Chrome TLS."""
    if cffi_requests is None:
        return []

    proxy_url = os.getenv("PROXY_URL", "").strip()
    proxies = {"http": proxy_url, "https": proxy_url} if proxy_url else None
    list_url = "https://www.keejob.com/offres-emploi/"

    jobs: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    try:
        with cffi_requests.Session(impersonate="chrome", proxies=proxies) as s:
            w = s.get("https://www.keejob.com/", headers=BROWSER_HEADERS, timeout=REQUEST_TIMEOUT)
            print(f"[Keejob] curl_cffi warmup HTTP {w.status_code}")
            time.sleep(0.8)

            headers = dict(BROWSER_HEADERS)
            headers["Referer"] = "https://www.keejob.com/"
            resp = s.get(list_url, headers=headers, timeout=REQUEST_TIMEOUT)
            if resp.status_code != 200 or len(resp.text) < 2000:
                print(f"[Keejob] List HTTP {resp.status_code}", file=sys.stderr)
                return []

            soup = BeautifulSoup(resp.text, "html.parser")
            candidates: list[dict[str, str]] = []

            for a in soup.find_all("a", href=True):
                full_url = urljoin(list_url, a["href"])
                m = re.search(r"keejob\.com/offres-emploi/(\d+)/", full_url)
                if not m:
                    continue
                job_id = m.group(1)
                if job_id in seen_ids:
                    continue
                title = clean_text(a.get_text(" ", strip=True), 220)
                if not title or len(title) < 4:
                    continue
                seen_ids.add(job_id)

                card = a.find_parent("article") or a.find_parent("div", class_=re.compile(r"block_white|job|offer|card", re.I))
                card_company = "Entreprise en Tunisie"
                card_location = "Tunisie"
                card_logo = ""
                card_contract = ""
                card_published = ""

                if card is not None:
                    img = card.find("img", src=True)
                    if img:
                        src = urljoin(list_url, img.get("data-src") or img["src"])
                        if src.startswith("https://") and "default" not in src.lower():
                            card_logo = src
                    comp_el = card.select_one("a[href*='/companies/'], .company, p")
                    if comp_el:
                        ctext = clean_text(comp_el.get_text(" ", strip=True), 140)
                        if ctext and len(ctext) <= 80 and ctext.lower() != title.lower():
                            card_company = ctext
                    card_text = clean_text(card.get_text(" ", strip=True), 600)
                    card_location = detect_tunisia_city(card_text)
                    card_contract = detect_contract(card_text)
                    dm = re.search(r"\b(\d{2}/\d{2}/\d{4})\b", card_text)
                    if dm:
                        card_published = dm.group(1)

                candidates.append({
                    "job_id": job_id,
                    "title": title,
                    "url": strip_query(full_url),
                    "company": card_company,
                    "location": card_location,
                    "logo": card_logo,
                    "contract": card_contract,
                    "published": card_published,
                })

            for cand in candidates[:25]:
                time.sleep(0.45)
                detail_data: dict[str, Any] = {}
                try:
                    d_headers = dict(BROWSER_HEADERS)
                    d_headers["Referer"] = list_url
                    d_resp = s.get(cand["url"], headers=d_headers, timeout=REQUEST_TIMEOUT)
                    if d_resp.status_code == 200 and len(d_resp.text) > 1500:
                        detail_data = parse_keejob_detail_html(d_resp.text, cand["company"], cand["location"])
                except Exception as exc:
                    print(f"[Keejob] Detail error ({cand['url']}): {exc}", file=sys.stderr)

                company = detail_data.get("company") or cand["company"]
                location = detail_data.get("location") or cand["location"]
                contract = detail_data.get("contract") or cand["contract"]
                logo = detail_data.get("logo") or cand["logo"]
                excerpt = detail_data.get("excerpt") or f"Poste de {cand['title']} chez {company} ({location})."
                published = detail_data.get("published") or cand["published"]
                expires = detail_data.get("expires")
                work_mode = detail_data.get("work_mode") or detect_work_mode(f"{cand['title']} {excerpt}", "onsite")

                item = normalize_job(
                    source_slug="keejob",
                    source_name="Keejob",
                    trust_tier="verified_feed",
                    external_id=cand["job_id"],
                    title=cand["title"],
                    company=company,
                    company_logo=logo,
                    country="Tunisia",
                    location=location,
                    region="tunisia",
                    work_mode=work_mode,
                    contract_type=contract,
                    category="",
                    salary=detail_data.get("salary", ""),
                    excerpt=excerpt,
                    apply_url=cand["url"],
                    published_at=published,
                    expires_at=expires,
                )
                if item:
                    jobs.append(item)
    except Exception as exc:
        print(f"[Keejob] Error: {exc}", file=sys.stderr)

    print(f"[Keejob] Collected {len(jobs)} Tunisia jobs with descriptions.")
    return jobs


def fetch_atct(session: requests.Session) -> list[dict[str, Any]]:
    jobs: list[dict[str, Any]] = []
    endpoints = [
        ("https://www.atct.tn/atct-offer/", "Offre ATCT"),
        ("https://www.atct.tn/atct-notice/", "Avis de recrutement ATCT"),
    ]
    seen_urls: set[str] = set()

    for list_url, default_cat in endpoints:
        try:
            resp = session.get(list_url, timeout=REQUEST_TIMEOUT)
            resp.raise_for_status()
        except Exception as exc:
            print(f"[ATCT] List fetch failed ({list_url}): {exc}", file=sys.stderr)
            continue

        soup = BeautifulSoup(resp.text, "html.parser")
        links = []
        for a in soup.find_all("a", href=True):
            href = urljoin(list_url, a["href"]).rstrip("/")
            if ("/atct-offer/" in href or "/atct-notice/" in href) and href not in (
                "https://www.atct.tn/atct-offer",
                "https://www.atct.tn/atct-notice",
            ):
                if href not in seen_urls:
                    seen_urls.add(href)
                    links.append((href, clean_text(a.get_text(" ", strip=True), 220)))

        for detail_url, anchor_title in links[:30]:
            try:
                d_resp = session.get(detail_url, timeout=REQUEST_TIMEOUT)
                d_resp.raise_for_status()
                d_soup = BeautifulSoup(d_resp.text, "html.parser")

                h1 = d_soup.find("h1")
                title = clean_text(h1.get_text(" ", strip=True), 220) if h1 else anchor_title
                page_text = d_soup.get_text("\n", strip=True)

                def extract_field(pattern: str) -> str:
                    m = re.search(pattern, page_text, re.IGNORECASE)
                    return clean_text(m.group(1), 120) if m else ""

                country = extract_field(r"Pays de destination\s*\n\s*([^\n]+)")
                city = extract_field(r"Ville\s*/\s*lieu\s*\n\s*([^\n]+)")
                contract = extract_field(r"Contrat\s*\n\s*([^\n]+)")
                sector = extract_field(r"Secteur d'activité\s*\n?\s*([^\n]+)") or default_cat
                deadline = extract_field(r"Date limite de candidature\s*\n\s*(\d{4}-\d{2}-\d{2}|\d{2}/\d{2}/\d{4})")
                published = extract_field(r"Publiée le\s*(\d{2}/\d{2}/\d{4})")

                if not country:
                    for kw in GULF_KEYWORDS + ("canada", "allemagne", "france", "belgique", "suisse"):
                        if kw in title.lower():
                            country = kw.title()
                            break

                blocks = [
                    clean_text(el.get_text(" ", strip=True), 240)
                    for el in d_soup.select("main p, main li, article p, article li, .entry-content p, .entry-content li")
                    if len(el.get_text(strip=True)) > 25
                ]
                joined = clean_text(" ".join(blocks[:4]), 340) if blocks else ""
                excerpt = joined or f"Offre officielle publiée par l'ATCT ({country or 'International'})."

                region = detect_region(country, city, title)
                item = normalize_job(
                    source_slug="atct",
                    source_name="ATCT (Officiel)",
                    trust_tier="official_agency",
                    external_id=detail_url.split("/")[-1],
                    title=title,
                    company="ATCT — Agence Tunisienne de Coopération Technique",
                    country=country or "International",
                    location=city or country or "International",
                    region=region,
                    work_mode="onsite",
                    contract_type=contract or "Officiel",
                    category=sector,
                    salary="",
                    excerpt=excerpt,
                    apply_url=detail_url,
                    published_at=published,
                    expires_at=deadline or None,
                )
                if item:
                    jobs.append(item)
            except Exception as exc:
                print(f"[ATCT] Detail fetch failed ({detail_url}): {exc}", file=sys.stderr)

    return jobs


def fetch_jobicy(session: requests.Session) -> list[dict[str, Any]]:
    jobs: list[dict[str, Any]] = []
    url = "https://jobicy.com/api/jobs"
    try:
        resp = session.get(url, params={"count": 60}, headers={"Accept": "application/json"}, timeout=REQUEST_TIMEOUT)
        resp.raise_for_status()
        payload = resp.json()
    except Exception as exc:
        print(f"[Jobicy] Fetch failed: {exc}", file=sys.stderr)
        return jobs

    for raw in payload.get("jobs", []):
        geo = clean_text(raw.get("jobGeo") or "Anywhere", 100)
        industries = raw.get("jobIndustry") or []
        job_types = raw.get("jobType") or []
        sal_min = raw.get("salaryMin")
        sal_max = raw.get("salaryMax")
        sal_cur = raw.get("salaryCurrency") or ""
        sal_per = raw.get("salaryPeriod") or ""
        salary = ""
        if sal_min or sal_max:
            salary = f"{sal_min or ''} - {sal_max or ''} {sal_cur} {sal_per}".strip(" -")

        item = normalize_job(
            source_slug="jobicy",
            source_name="Jobicy Remote",
            trust_tier="verified_feed",
            external_id=str(raw.get("id", "")),
            title=raw.get("jobTitle", ""),
            company=raw.get("companyName", ""),
            company_logo=str(raw.get("companyLogo") or ""),
            country=geo,
            location=f"Remote ({geo})",
            region=detect_region(geo, geo),
            work_mode="remote",
            contract_type=", ".join(job_types) if isinstance(job_types, list) else str(job_types),
            category=industries[0] if isinstance(industries, list) and industries else "Remote",
            salary=salary,
            excerpt=raw.get("jobExcerpt", ""),
            apply_url=raw.get("url", ""),
            published_at=raw.get("pubDate", ""),
            expires_at=raw.get("expiryDate"),
        )
        if item:
            jobs.append(item)

    return jobs


def fetch_reliefweb(session: requests.Session) -> list[dict[str, Any]]:
    appname = os.getenv("RELIEFWEB_APPNAME", "").strip()
    if not appname:
        print("[ReliefWeb] Skipped: RELIEFWEB_APPNAME secret not set.")
        return []

    jobs: list[dict[str, Any]] = []
    url = f"https://api.reliefweb.int/v2/jobs?appname={appname}"
    body = {
        "limit": 60,
        "preset": "latest",
        "fields": {
            "include": [
                "title", "url", "date.created", "date.closing",
                "country.name", "source.name", "type.name", "career_categories.name", "body"
            ]
        },
        "filter": {"field": "status", "value": "open"},
    }

    try:
        resp = session.post(url, json=body, timeout=REQUEST_TIMEOUT)
        resp.raise_for_status()
        payload = resp.json()
    except Exception as exc:
        print(f"[ReliefWeb] Fetch failed: {exc}", file=sys.stderr)
        return jobs

    for row in payload.get("data", []):
        fields = row.get("fields", {})
        countries = [c.get("name", "") for c in fields.get("country", []) if isinstance(c, dict)]
        sources = [s.get("name", "") for s in fields.get("source", []) if isinstance(s, dict)]
        types = [t.get("name", "") for t in fields.get("type", []) if isinstance(t, dict)]
        cats = [c.get("name", "") for c in fields.get("career_categories", []) if isinstance(c, dict)]
        country_str = countries[0] if countries else "International"
        dates = fields.get("date", {}) or {}

        item = normalize_job(
            source_slug="reliefweb",
            source_name="UN / ReliefWeb",
            trust_tier="un_ngo",
            external_id=str(row.get("id", "")),
            title=fields.get("title", ""),
            company=sources[0] if sources else "International Organization",
            country=country_str,
            location=", ".join(countries[:2]) if countries else "International",
            region=detect_region(country_str, " ".join(countries), fields.get("title", "")),
            work_mode=detect_work_mode(fields.get("title", "") + " " + fields.get("body", ""), "onsite"),
            contract_type=types[0] if types else "UN / NGO",
            category=cats[0] if cats else "Humanitarian & Development",
            salary="",
            excerpt=fields.get("body", ""),
            apply_url=fields.get("url", ""),
            published_at=dates.get("created", ""),
            expires_at=dates.get("closing"),
        )
        if item:
            jobs.append(item)

    return jobs


def fetch_jooble(session: requests.Session) -> list[dict[str, Any]]:
    raw_cfg = os.getenv("JOOBLE_KEYS_JSON", "").strip()
    if not raw_cfg:
        print("[Jooble] Skipped: JOOBLE_KEYS_JSON secret not set.")
        return []

    try:
        configs = json.loads(raw_cfg)
    except json.JSONDecodeError as exc:
        print(f"[Jooble] Invalid JOOBLE_KEYS_JSON: {exc}", file=sys.stderr)
        return []

    jobs: list[dict[str, Any]] = []
    for label, cfg in configs.items():
        api_key = str(cfg.get("key", "")).strip()
        location = str(cfg.get("location", "")).strip()
        keywords = str(cfg.get("keywords", "")).strip()
        if not api_key:
            continue
        try:
            resp = session.post(
                f"https://jooble.org/api/{api_key}",
                json={"keywords": keywords, "location": location, "page": "1", "ResultOnPage": 40},
                timeout=REQUEST_TIMEOUT,
            )
            resp.raise_for_status()
            data = resp.json()
        except Exception as exc:
            print(f"[Jooble:{label}] Fetch failed: {exc}", file=sys.stderr)
            continue

        for raw in data.get("jobs", []):
            loc = raw.get("location") or location
            item = normalize_job(
                source_slug="jooble",
                source_name="Jooble Verified",
                trust_tier="verified_feed",
                external_id=str(raw.get("id", "")),
                title=raw.get("title", ""),
                company=raw.get("company", ""),
                country=location or loc,
                location=loc,
                region=detect_region(location, loc, raw.get("title", "")),
                work_mode=detect_work_mode(f"{raw.get('title', '')} {loc} {raw.get('snippet', '')}", "onsite"),
                contract_type=raw.get("type", ""),
                category="",
                salary=raw.get("salary", ""),
                excerpt=raw.get("snippet", ""),
                apply_url=raw.get("link", ""),
                published_at=raw.get("updated", ""),
                expires_at=None,
            )
            if item:
                jobs.append(item)

    return jobs


def fetch_adzuna(session: requests.Session) -> list[dict[str, Any]]:
    app_id = os.getenv("ADZUNA_APP_ID", "").strip()
    app_key = os.getenv("ADZUNA_APP_KEY", "").strip()
    if not app_id or not app_key:
        print("[Adzuna] Skipped: ADZUNA_APP_ID / ADZUNA_APP_KEY secrets not set.")
        return []

    countries = [c.strip().lower() for c in os.getenv("ADZUNA_COUNTRIES", "fr,gb,de,ca").split(",") if c.strip()]
    jobs: list[dict[str, Any]] = []

    for code in countries:
        url = f"https://api.adzuna.com/v1/api/jobs/{code}/search/1"
        try:
            resp = session.get(
                url,
                headers={"Accept": "application/json"},
                params={"app_id": app_id, "app_key": app_key, "results_per_page": 25, "sort_by": "date"},
                timeout=REQUEST_TIMEOUT,
            )
            resp.raise_for_status()
            data = resp.json()
        except Exception as exc:
            print(f"[Adzuna:{code}] Fetch failed: {exc}", file=sys.stderr)
            continue

        for raw in data.get("results", []):
            company = (raw.get("company") or {}).get("display_name", "")
            location = (raw.get("location") or {}).get("display_name", code.upper())
            category = (raw.get("category") or {}).get("label", "")
            sal_min = raw.get("salary_min")
            sal_max = raw.get("salary_max")
            salary = f"{int(sal_min):,} - {int(sal_max):,}" if sal_min and sal_max else ""

            item = normalize_job(
                source_slug="adzuna",
                source_name="Adzuna",
                trust_tier="verified_feed",
                external_id=str(raw.get("id", "")),
                title=raw.get("title", ""),
                company=company,
                country=code.upper(),
                location=location,
                region="international",
                work_mode=detect_work_mode(f"{raw.get('title', '')} {raw.get('description', '')}", "onsite"),
                contract_type=raw.get("contract_time", ""),
                category=category,
                salary=salary,
                excerpt=raw.get("description", ""),
                apply_url=raw.get("redirect_url", ""),
                published_at=raw.get("created", ""),
                expires_at=None,
            )
            if item:
                jobs.append(item)

    return jobs


def main() -> None:
    session = requests.Session()
    session.headers.update({"User-Agent": API_USER_AGENT})

    all_jobs: list[dict[str, Any]] = []
    all_jobs.extend(fetch_tunisietravail(session))
    all_jobs.extend(fetch_keejob())
    all_jobs.extend(fetch_tanitjobs())
    all_jobs.extend(fetch_atct(session))
    all_jobs.extend(fetch_jobicy(session))
    all_jobs.extend(fetch_reliefweb(session))
    all_jobs.extend(fetch_jooble(session))
    all_jobs.extend(fetch_adzuna(session))

    deduped: dict[str, dict[str, Any]] = {}
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    for job in all_jobs:
        if job["expires_at"] and job["expires_at"] < now_str:
            continue
        deduped[job["job_hash"]] = job

    sorted_jobs = sorted(deduped.values(), key=lambda x: x["published_at"], reverse=True)

    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": 2,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "total": len(sorted_jobs),
        "jobs": sorted_jobs,
    }
    OUTPUT_PATH.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"Wrote {len(sorted_jobs)} verified jobs to {OUTPUT_PATH}")


if __name__ == "__main__":
    main()
