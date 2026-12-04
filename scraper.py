#!/usr/bin/env python3
"""
Twensa Jobs Feed Aggregator
Fetches verified job listings from official agencies and public REST APIs,
normalizes fields (including company_logo), deduplicates, and writes data/jobs.json.
"""

from __future__ import annotations

import hashlib
import html
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

OUTPUT_PATH = Path("data/jobs.json")
REQUEST_TIMEOUT = 25
USER_AGENT = "TwensaJobsBot/1.1 (+https://twensa.net)"

GULF_KEYWORDS = (
    "qatar", "doha", "uae", "united arab emirates", "dubai", "abu dhabi", "sharjah",
    "saudi", "arabie saoudite", "riyadh", "jeddah", "dammam", "kuwait", "koweit",
    "koweït", "oman", "muscat", "bahrain", "manama", "emirats", "émirats"
)

TUNISIA_KEYWORDS = (
    "tunisia", "tunisie", "tunis", "sfax", "sousse", "monastir", "nabeul",
    "bizerte", "gabes", "gabès", "ariana", "ben arous", "manouba"
)


def clean_text(value: Any, max_len: int = 300) -> str:
    if not value:
        return ""
    text = html.unescape(str(value))
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > max_len:
        text = text[: max_len - 1].rstrip() + "…"
    return text


def clean_https_url(value: Any, max_len: int = 495) -> str:
    url = str(value or "").strip()
    if not url.startswith("https://"):
        return ""
    return url[:max_len]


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
    if "remote" in lower or "télétravail" in lower or "anywhere" in lower:
        return "remote"
    return default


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
        "trust_tier": trust_tier,  # official_agency | un_ngo | verified_feed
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
        "excerpt": clean_text(excerpt, 320),
        "apply_url": apply_url,
        "published_at": parse_iso_date(published_at),
        "expires_at": parse_iso_date(expires_at) if expires_at else None,
    }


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

                paragraphs = [
                    clean_text(p.get_text(" ", strip=True), 320)
                    for p in d_soup.select("main p, article p, .entry-content p")
                    if len(p.get_text(strip=True)) > 35
                ]
                excerpt = paragraphs[0] if paragraphs else f"Offre officielle publiée par l'ATCT ({country or 'International'})."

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
        "filter": {
            "field": "status",
            "value": "open"
        }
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
                params={
                    "app_id": app_id,
                    "app_key": app_key,
                    "results_per_page": 25,
                    "sort_by": "date",
                },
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
    session.headers.update({"User-Agent": USER_AGENT})

    all_jobs: list[dict[str, Any]] = []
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
