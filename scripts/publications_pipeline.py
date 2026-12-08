#!/usr/bin/env python3
from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import os
import re
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT / "data"
OVERRIDES_PATH = DATA_DIR / "publication-overrides.json"
OUTPUT_PATH = DATA_DIR / "publications.json"

CATEGORY_ORDER = ("journal", "conference", "preprint", "report")
CATEGORY_LABELS = {
    "all": "All",
    "journal": "Journal",
    "conference": "Conference",
    "preprint": "Preprints",
    "report": "Technical Reports",
}
MONTH_LABELS = [
    "Jan.",
    "Feb.",
    "Mar.",
    "Apr.",
    "May",
    "Jun.",
    "Jul.",
    "Aug.",
    "Sep.",
    "Oct.",
    "Nov.",
    "Dec.",
]
REQUEST_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}


def load_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def save_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def save_publications_and_render_site(payload: dict[str, Any]) -> None:
    from site_data_pipeline import INDEX_PATH, PROFILE_PATH, load_json as load_site_json, render_document

    current_index = INDEX_PATH.read_text(encoding="utf-8")
    profile = load_site_json(PROFILE_PATH)
    rendered_index = render_document(current_index, profile, payload)
    save_json(OUTPUT_PATH, payload)
    INDEX_PATH.write_text(rendered_index, encoding="utf-8")


def format_pretty_date(date_value: dt.date) -> str:
    return f"{MONTH_LABELS[date_value.month - 1]} {date_value.day}, {date_value.year}"


def emit_warning(message: str) -> None:
    if os.environ.get("GITHUB_ACTIONS") == "true":
        print(f"::warning::{message}")
    else:
        print(f"Warning: {message}", file=sys.stderr)


def make_timestamp_fields(moment: dt.datetime) -> dict[str, str]:
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=dt.timezone.utc)
    return {
        "at": moment.isoformat(),
        "label": format_pretty_date(moment.date()),
    }


def load_existing_source() -> dict[str, Any]:
    current_payload = load_json(OUTPUT_PATH)
    return current_payload.get("source", {}) if current_payload else {}


def build_status(
    *,
    result: str,
    message: str,
    attempt_fields: dict[str, str],
    source: dict[str, Any] | None = None,
) -> dict[str, Any]:
    source = source or {}
    return {
        "result": result,
        "message": message,
        "attempted_at": attempt_fields["at"],
        "attempted_at_label": attempt_fields["label"],
        "last_successful_sync_at": source.get("last_successful_sync_at"),
        "last_successful_sync_label": source.get("last_successful_sync_label"),
        "last_successful_sync_mode": source.get("last_successful_sync_mode"),
        "publications": source.get("publications"),
        "citations": source.get("citations"),
    }


def write_status_json(path_value: str | None, payload: dict[str, Any]) -> None:
    if not path_value:
        return
    save_json(Path(path_value), payload)


def slugify(text: str) -> str:
    text = html.unescape(text)
    text = text.replace("–", "-").replace("—", "-").replace("’", "'").replace("“", '"').replace("”", '"')
    text = text.lower()
    text = re.sub(r"[^a-z0-9]+", "-", text)
    return text.strip("-")


def strip_tags(raw_html: str) -> str:
    text = re.sub(r"<[^>]+>", " ", raw_html)
    text = html.unescape(text)
    text = text.replace("\xa0", " ")
    text = re.sub(r"\s+", " ", text).strip(" ,")
    if any(marker in text for marker in ("â", "Â", "Ã")):
        try:
            text = text.encode("latin-1").decode("utf-8")
        except UnicodeError:
            pass
    return text


def derive_venue(venue_line: str) -> str:
    if not venue_line:
        return ""
    if "·" in venue_line:
        venue_line = venue_line.split("·", 1)[0].strip()
    parts = [part.strip() for part in venue_line.split(",") if part.strip()]
    return parts[0] if parts else venue_line.strip()


def infer_category(title: str, venue_line: str) -> str:
    combined = f"{title} {venue_line}".lower()
    if "arxiv" in combined or "preprint" in combined:
        return "preprint"
    if any(
        marker in combined
        for marker in (
            "proceedings",
            "conference",
            "annual meeting",
            "automotiveui",
            "adjunct",
            "ieee cai",
        )
    ):
        return "conference"
    if any(marker in combined for marker in ("transportation institute", "rosa", "national transportation library", "brief")):
        return "report"
    return "journal"


def normalize_links(raw_links: list[dict[str, Any]] | None, scholar_url: str) -> list[dict[str, str]]:
    links: list[dict[str, str]] = []
    for link in raw_links or []:
        label = str(link.get("label", "")).strip()
        href = str(link.get("href", "")).strip()
        if label.lower() == "scholar" and scholar_url:
            href = scholar_url
        if label and href:
            links.append({"label": label, "href": href})
    if not links and scholar_url:
        links.append({"label": "Scholar", "href": scholar_url})
    return links


def current_publications_by_slug() -> dict[str, dict[str, Any]]:
    current_payload = load_json(OUTPUT_PATH)
    publications = current_payload.get("publications", [])
    return {str(item.get("slug")): item for item in publications if item.get("slug")}


def fetch_url(url: str) -> str:
    request = urllib.request.Request(url, headers=REQUEST_HEADERS)
    contexts: list[ssl.SSLContext] = [ssl.create_default_context()]

    try:
        import certifi  # type: ignore
    except ImportError:
        certifi = None

    if certifi is not None:
        contexts.append(ssl.create_default_context(cafile=certifi.where()))

    contexts.append(ssl._create_unverified_context())

    last_error: Exception | None = None
    for context in contexts:
        try:
            with urllib.request.urlopen(request, timeout=30, context=context) as response:
                payload = response.read()
                for encoding in ("utf-8", "latin-1"):
                    try:
                        return payload.decode(encoding)
                    except UnicodeDecodeError:
                        continue
                return payload.decode("utf-8", errors="replace")
        except urllib.error.URLError as error:
            last_error = error

    if last_error is not None:
        raise last_error
    raise RuntimeError(f"Unable to fetch {url}")


def fetch_google_scholar_html(user_id: str) -> tuple[str, str]:
    url = f"https://scholar.google.com/citations?user={user_id}&hl=en&view_op=list_works&pagesize=100&sortby=pubdate"
    return fetch_url(url), url


def fetch_serpapi_scholar_author(user_id: str, api_key: str) -> tuple[dict[str, Any], str]:
    params = {
        "engine": "google_scholar_author",
        "author_id": user_id,
        "hl": "en",
        "sort": "pubdate",
        "num": "100",
        "api_key": api_key,
    }
    url = "https://serpapi.com/search.json?" + urllib.parse.urlencode(params)
    payload = json.loads(fetch_url(url))
    if payload.get("error"):
        raise RuntimeError(f"SerpAPI returned an error: {payload['error']}")
    metadata = payload.get("search_metadata") or {}
    if metadata.get("status") and metadata.get("status") != "Success":
        raise RuntimeError(f"SerpAPI search status was {metadata['status']}")
    return payload, url


def parse_google_scholar_metrics(html_text: str) -> dict[str, Any]:
    table_match = re.search(r'<table[^>]+id="gsc_rsb_st"[^>]*>(.*?)</table>', html_text, re.S)
    table_html = table_match.group(1) if table_match else ""
    since_match = re.search(r"Since\s+(\d{4})", strip_tags(table_html))
    metrics: dict[str, Any] = {
        "since_label": f"Since {since_match.group(1)}" if since_match else "Since recent",
        "citations_per_year": [],
    }
    metric_names = {
        "Citations": "citations",
        "h-index": "h_index",
        "i10-index": "i10_index",
    }
    for row_html in re.findall(r"<tr[^>]*>(.*?)</tr>", table_html, re.S):
        row_label = strip_tags(row_html)
        metric_key = next((key for label, key in metric_names.items() if label in row_label), None)
        if not metric_key:
            continue
        values = [int(value) for value in re.findall(r'class="gsc_rsb_std"[^>]*>\s*(\d+)', row_html)]
        if len(values) >= 2:
            metrics[metric_key] = {"all": values[0], "since": values[1]}

    graph_match = re.search(r'<div class="gsc_md_hist_b">(.*?)</div>', html_text, re.S)
    graph_html = graph_match.group(1) if graph_match else ""
    years = [int(year) for year in re.findall(r'class="gsc_g_t"[^>]*>(\d{4})</span>', graph_html)]
    citations = [int(value) for value in re.findall(r'class="gsc_g_al"[^>]*>(\d+)</span>', graph_html)]
    if len(years) == len(citations):
        metrics["citations_per_year"] = [
            {"year": year, "citations": count} for year, count in zip(years, citations)
        ]
    return metrics


def parse_google_scholar_html(html_text: str) -> tuple[list[dict[str, Any]], int | None, dict[str, Any]]:
    publications: list[dict[str, Any]] = []
    rows = re.findall(r'<tr class="gsc_a_tr">(.*?)</tr>', html_text, re.S)
    for row_html in rows:
        title_match = re.search(r'<a href="([^"]*citation_for_view=[^"]+)" class="gsc_a_at">(.*?)</a>', row_html, re.S)
        if not title_match:
            continue

        entry_href = html.unescape(title_match.group(1))
        title = strip_tags(title_match.group(2))
        gray_lines = re.findall(r'<div class="gs_gray">(.*?)</div>', row_html, re.S)
        authors = strip_tags(gray_lines[0]) if gray_lines else ""
        venue_line = strip_tags(gray_lines[1]) if len(gray_lines) > 1 else ""
        citation_count_match = re.search(r'class="gsc_a_ac[^"]*">(.*?)</a>', row_html, re.S)
        year_match = re.search(r'<span class="gsc_a_h gsc_a_hc gs_ibl">(\d{4})</span>', row_html)
        citation_id_match = re.search(r'citation_for_view=[^:]+:([^"&]+)', entry_href)
        citations_text = strip_tags(citation_count_match.group(1)) if citation_count_match else ""

        publications.append(
            {
                "slug": slugify(title),
                "scholar_id": citation_id_match.group(1) if citation_id_match else slugify(title),
                "title": title,
                "authors": authors,
                "venue_line": venue_line,
                "year": int(year_match.group(1)) if year_match else 0,
                "citations": int(citations_text) if citations_text.isdigit() else 0,
                "scholar_url": f"https://scholar.google.com{entry_href}" if entry_href.startswith("/") else entry_href,
            }
        )

    description_match = re.search(r'<meta name="description" content="([^"]+)"', html_text)
    total_citations = None
    if description_match:
        description = html.unescape(description_match.group(1))
        citations_match = re.search(r"Cited by (\d+)", description)
        if citations_match:
            total_citations = int(citations_match.group(1))

    return publications, total_citations, parse_google_scholar_metrics(html_text)


def parse_serpapi_scholar_metrics(cited_by: dict[str, Any]) -> dict[str, Any]:
    metrics: dict[str, Any] = {"since_label": "Since recent", "citations_per_year": []}
    since_year = None
    for row in cited_by.get("table", []) or []:
        for metric_key in ("citations", "h_index", "i10_index"):
            values = row.get(metric_key)
            if not isinstance(values, dict) or values.get("all") is None:
                continue
            since_key = next((key for key in values if str(key).startswith("since_")), None)
            if since_key:
                since_year = str(since_key).removeprefix("since_")
            metrics[metric_key] = {
                "all": int(values.get("all", 0) or 0),
                "since": int(values.get(since_key, 0) or 0) if since_key else 0,
            }
    if since_year:
        metrics["since_label"] = f"Since {since_year}"
    metrics["citations_per_year"] = [
        {"year": int(point.get("year", 0) or 0), "citations": int(point.get("citations", 0) or 0)}
        for point in cited_by.get("graph", []) or []
        if int(point.get("year", 0) or 0) > 0
    ]
    return metrics


def parse_serpapi_scholar_author(
    payload: dict[str, Any], author_id: str
) -> tuple[list[dict[str, Any]], int | None, dict[str, Any]]:
    publications: list[dict[str, Any]] = []
    for article in payload.get("articles", []) or []:
        title = strip_tags(str(article.get("title", "")))
        if not title:
            continue
        citation_id = str(article.get("citation_id", "")).strip()
        scholar_id = citation_id.split(":", 1)[1] if ":" in citation_id else slugify(title)
        scholar_url = str(article.get("link", "")).strip()
        if not scholar_url and citation_id:
            scholar_url = (
                "https://scholar.google.com/citations?view_op=view_citation"
                f"&hl=en&user={author_id}&citation_for_view={citation_id}"
            )
        cited_by = article.get("cited_by") or {}
        citations = cited_by.get("value", 0)
        year_match = re.search(r"\d{4}", str(article.get("year", "")))

        publications.append(
            {
                "slug": slugify(title),
                "scholar_id": scholar_id,
                "title": title,
                "authors": strip_tags(str(article.get("authors", ""))),
                "venue_line": strip_tags(str(article.get("publication", ""))),
                "year": int(year_match.group(0)) if year_match else 0,
                "citations": int(citations or 0),
                "scholar_url": scholar_url,
            }
        )

    total_citations = None
    cited_by_summary = payload.get("cited_by") or {}
    for row in cited_by_summary.get("table", []) or []:
        citations = row.get("citations")
        if isinstance(citations, dict) and citations.get("all") is not None:
            total_citations = int(citations["all"])
            break
    if total_citations is None and publications:
        total_citations = sum(int(publication.get("citations", 0) or 0) for publication in publications)

    return publications, total_citations, parse_serpapi_scholar_metrics(cited_by_summary)


def parse_bibtex_entries(raw_text: str) -> list[dict[str, str]]:
    entries: list[dict[str, str]] = []
    index = 0
    while True:
        start = raw_text.find("@", index)
        if start < 0:
            break
        brace_start = raw_text.find("{", start)
        if brace_start < 0:
            break

        depth = 0
        end = brace_start
        while end < len(raw_text):
            char = raw_text[end]
            if char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth == 0:
                    break
            end += 1
        block = raw_text[start : end + 1]
        entries.append(parse_single_bibtex_block(block))
        index = end + 1
    return [entry for entry in entries if entry]


def parse_single_bibtex_block(block: str) -> dict[str, str]:
    header_match = re.match(r"@(\w+)\s*\{\s*([^,]+)\s*,", block, re.S)
    if not header_match:
        return {}
    body = block[header_match.end() :].rstrip("}").strip()
    parsed: dict[str, str] = {"entry_type": header_match.group(1), "entry_key": header_match.group(2)}
    position = 0
    while position < len(body):
        field_match = re.match(r"\s*([A-Za-z][A-Za-z0-9_-]*)\s*=\s*", body[position:])
        if not field_match:
            break
        field_name = field_match.group(1).lower()
        position += field_match.end()
        if position >= len(body):
            break

        opener = body[position]
        if opener == "{":
            depth = 0
            start = position + 1
            cursor = position
            while cursor < len(body):
                char = body[cursor]
                if char == "{":
                    depth += 1
                elif char == "}":
                    depth -= 1
                    if depth == 0:
                        break
                cursor += 1
            value = body[start:cursor]
            position = cursor + 1
        elif opener == '"':
            cursor = position + 1
            escaped = False
            while cursor < len(body):
                char = body[cursor]
                if char == '"' and not escaped:
                    break
                escaped = char == "\\" and not escaped
                cursor += 1
            value = body[position + 1 : cursor]
            position = cursor + 1
        else:
            cursor = position
            while cursor < len(body) and body[cursor] not in ",\n":
                cursor += 1
            value = body[position:cursor]
            position = cursor

        parsed[field_name] = re.sub(r"\s+", " ", value).strip()
        while position < len(body) and body[position] in ", \n\r\t":
            position += 1
    return parsed


def bibtex_to_publications(bibtex_path: Path, scholar_profile_url: str) -> list[dict[str, Any]]:
    current_by_slug = current_publications_by_slug()
    entries = parse_bibtex_entries(bibtex_path.read_text(encoding="utf-8"))
    publications: list[dict[str, Any]] = []
    for entry in entries:
        title = strip_tags(entry.get("title", ""))
        if not title:
            continue
        slug = slugify(title)
        current = current_by_slug.get(slug, {})
        venue_line = (
            entry.get("journal")
            or entry.get("booktitle")
            or entry.get("publisher")
            or entry.get("howpublished")
            or current.get("venue_line", "")
        )
        authors = entry.get("author", "").replace(" and ", ", ")
        links: list[dict[str, str]] = []
        if entry.get("doi"):
            links.append({"label": "DOI", "href": f"https://doi.org/{entry['doi']}"})
        elif entry.get("url"):
            links.append({"label": "Link", "href": entry["url"]})

        publications.append(
            {
                "slug": slug,
                "scholar_id": current.get("scholar_id", slug),
                "title": title,
                "authors": authors,
                "venue_line": venue_line,
                "year": int(re.search(r"\d{4}", entry.get("year", "")).group(0)) if re.search(r"\d{4}", entry.get("year", "")) else int(current.get("year", 0) or 0),
                "citations": int(current.get("citations", 0) or 0),
                "scholar_url": current.get("scholar_url", scholar_profile_url),
                "fallback_links": links,
            }
        )
    return publications


def merge_publications(
    raw_publications: list[dict[str, Any]],
    overrides: dict[str, Any],
    mode: str,
    citations_total: int | None = None,
    scholar_metrics: dict[str, Any] | None = None,
) -> dict[str, Any]:
    today = dt.datetime.now(dt.timezone.utc)
    timestamp_fields = make_timestamp_fields(today)
    current_by_slug = current_publications_by_slug()
    override_items = overrides.get("items", {})
    accepted_journals = {
        item["slug"]: item for item in overrides.get("manual_publications", [])
        if item.get("category") == "journal" and item.get("status") == "accepted"
    }
    merged_publications: list[dict[str, Any]] = []

    for publication in raw_publications:
        slug = publication["slug"]
        override = override_items.get(slug, {})
        current = current_by_slug.get(slug, {})
        if slug in accepted_journals and infer_category("", publication.get("venue_line", "")) == "preprint":
            # Scholar may index a preprint before it indexes the accepted journal article.
            override = {**accepted_journals[slug], **override}
        year = override.get("year", publication.get("year") or current.get("year") or 0)
        venue_line = override.get("venue_line") or publication.get("venue_line") or current.get("venue_line", "")
        merged = {
            "slug": slug,
            "scholar_id": publication.get("scholar_id") or current.get("scholar_id") or slug,
            "title": override.get("title") or publication["title"],
            "authors": override.get("authors") or current.get("authors") or publication.get("authors", ""),
            "authors_html": override.get("authors_html") or current.get("authors_html", ""),
            "venue": override.get("venue") or current.get("venue") or derive_venue(venue_line),
            "venue_line": venue_line,
            "citation_details": override.get("citation_details") or current.get("citation_details", ""),
            "year": int(year) if year is not None else None,
            "citations": int(publication.get("citations", current.get("citations", 0)) or 0),
            "category": override.get("category") or current.get("category") or infer_category(publication["title"], venue_line),
            "summary_html": override.get("summary_html") or current.get("summary_html", ""),
            "tags": override.get("tags") or current.get("tags", []),
            "links": normalize_links(
                override.get("links") or publication.get("fallback_links") or current.get("links", []),
                publication.get("scholar_url", current.get("scholar_url", "")),
            ),
            "visual": override.get("visual") or current.get("visual"),
            "visual_alt": override.get("visual_alt") or current.get("visual_alt") or f"Visual preview for {publication['title'].lower()}",
            "featured": bool(override.get("featured") or current.get("featured")),
            "award": override.get("award") or current.get("award", ""),
            "sort_priority": int(override.get("sort_priority", current.get("sort_priority", 999))),
            "scholar_url": publication.get("scholar_url", current.get("scholar_url", "")),
            "source_title": publication["title"],
            "source_authors": publication.get("authors", ""),
            "source_venue_line": publication.get("venue_line", ""),
        }
        if not year and override.get("expected_year"):
            merged["expected_year"] = override["expected_year"]
        merged_publications.append(merged)

    indexed_count = len(merged_publications)
    indexed_slugs = {item["slug"] for item in merged_publications}
    merged_publications.extend(
        dict(item) for item in overrides.get("manual_publications", [])
        if item["slug"] not in indexed_slugs
    )

    merged_publications.sort(
        key=lambda item: (
            CATEGORY_ORDER.index(item["category"]) if item["category"] in CATEGORY_ORDER else len(CATEGORY_ORDER),
            item["sort_priority"],
            -int(item.get("year", 0) or 0),
            -int(item.get("citations", 0) or 0),
            item["title"].lower(),
        )
    )

    counts = {"all": len(merged_publications)}
    for category in CATEGORY_ORDER:
        counts[category] = sum(1 for item in merged_publications if item["category"] == category)

    featured_slug = overrides.get("featured_slug") or next(
        (item["slug"] for item in merged_publications if item.get("featured")),
        merged_publications[0]["slug"] if merged_publications else "",
    )
    requested_featured_slugs = overrides.get("featured_slugs") or [featured_slug]
    available_slugs = {item["slug"] for item in merged_publications}
    featured_slugs = [slug for slug in requested_featured_slugs if slug in available_slugs]
    if not featured_slugs and featured_slug:
        featured_slugs = [featured_slug]

    existing_source = load_json(OUTPUT_PATH).get("source", {})
    preserved_citations_total = citations_total
    if preserved_citations_total is None:
        preserved_citations_total = existing_source.get("citations", 0)
    preserved_metrics = scholar_metrics or existing_source.get("metrics", {})

    return {
        "generated_at": timestamp_fields["at"],
        "generated_at_label": timestamp_fields["label"],
        "source": {
            "mode": mode,
            "label": "Google Scholar indexed works",
            "url": overrides.get("scholar_profile_url", ""),
            "citations": int(preserved_citations_total or 0),
            "publications": indexed_count,
            "manual_publications": len(merged_publications) - indexed_count,
            "metrics": preserved_metrics,
            "last_successful_sync_at": timestamp_fields["at"],
            "last_successful_sync_label": timestamp_fields["label"],
            "last_successful_sync_mode": mode,
        },
        "counts": counts,
        "category_order": list(CATEGORY_ORDER),
        "category_labels": CATEGORY_LABELS,
        "featured_slug": featured_slug,
        "featured_slugs": featured_slugs,
        "publications": merged_publications,
    }


def run_sync_scholar(soft_fail: bool = False, status_json: str | None = None) -> dict[str, Any]:
    overrides = load_json(OVERRIDES_PATH)
    user_id = overrides.get("scholar_user_id")
    if not user_id:
        raise SystemExit(f"Missing scholar_user_id in {OVERRIDES_PATH}")

    attempt_fields = make_timestamp_fields(dt.datetime.now(dt.timezone.utc))
    existing_source = load_existing_source()
    serpapi_key = os.environ.get("SERPAPI_API_KEY", "").strip()
    sync_mode = "scholar-sync"
    try:
        html_text, _ = fetch_google_scholar_html(user_id)
        publications, citations_total, scholar_metrics = parse_google_scholar_html(html_text)
    except urllib.error.HTTPError as error:
        message = f"Google Scholar sync blocked with HTTP {error.code} {error.reason}."
        if serpapi_key:
            emit_warning(f"{message} Falling back to SerpAPI Google Scholar Author API.")
            try:
                serpapi_payload, _ = fetch_serpapi_scholar_author(user_id, serpapi_key)
                publications, citations_total, scholar_metrics = parse_serpapi_scholar_author(serpapi_payload, user_id)
                sync_mode = "serpapi-scholar-sync"
            except Exception as serpapi_error:
                message = f"{message} SerpAPI fallback failed ({serpapi_error})."
                if soft_fail and OUTPUT_PATH.exists():
                    emit_warning(f"{message} Keeping existing data/publications.json.")
                    status = build_status(
                        result="reused_existing_data",
                        message=f"{message} Existing publications.json was kept.",
                        attempt_fields=attempt_fields,
                        source=existing_source,
                    )
                    write_status_json(status_json, status)
                    return status
                status = build_status(result="failed", message=message, attempt_fields=attempt_fields, source=existing_source)
                write_status_json(status_json, status)
                raise SystemExit(f"Unable to fetch Google Scholar profile: {message}") from serpapi_error
        elif soft_fail and OUTPUT_PATH.exists():
            emit_warning(f"{message} Keeping existing data/publications.json.")
            status = build_status(
                result="reused_existing_data",
                message=f"{message} Existing publications.json was kept.",
                attempt_fields=attempt_fields,
                source=existing_source,
            )
            write_status_json(status_json, status)
            return status
        else:
            status = build_status(result="failed", message=message, attempt_fields=attempt_fields, source=existing_source)
            write_status_json(status_json, status)
            raise SystemExit(f"Unable to fetch Google Scholar profile: {message}") from error
    except urllib.error.URLError as error:
        message = f"Google Scholar sync failed ({error})."
        if serpapi_key:
            emit_warning(f"{message} Falling back to SerpAPI Google Scholar Author API.")
            try:
                serpapi_payload, _ = fetch_serpapi_scholar_author(user_id, serpapi_key)
                publications, citations_total, scholar_metrics = parse_serpapi_scholar_author(serpapi_payload, user_id)
                sync_mode = "serpapi-scholar-sync"
            except Exception as serpapi_error:
                message = f"{message} SerpAPI fallback failed ({serpapi_error})."
                if soft_fail and OUTPUT_PATH.exists():
                    emit_warning(f"{message} Keeping existing data/publications.json.")
                    status = build_status(
                        result="reused_existing_data",
                        message=f"{message} Existing publications.json was kept.",
                        attempt_fields=attempt_fields,
                        source=existing_source,
                    )
                    write_status_json(status_json, status)
                    return status
                status = build_status(result="failed", message=message, attempt_fields=attempt_fields, source=existing_source)
                write_status_json(status_json, status)
                raise SystemExit(f"Unable to fetch Google Scholar profile: {message}") from serpapi_error
        elif soft_fail and OUTPUT_PATH.exists():
            emit_warning(f"Google Scholar sync failed ({error}). Keeping existing data/publications.json.")
            status = build_status(
                result="reused_existing_data",
                message=f"Google Scholar sync failed ({error}). Existing publications.json was kept.",
                attempt_fields=attempt_fields,
                source=existing_source,
            )
            write_status_json(status_json, status)
            return status
        else:
            status = build_status(result="failed", message=message, attempt_fields=attempt_fields, source=existing_source)
            write_status_json(status_json, status)
            raise SystemExit(f"Unable to fetch Google Scholar profile: {error}") from error

    if len(publications) < 5:
        if soft_fail and OUTPUT_PATH.exists():
            emit_warning(
                f"Google Scholar sync returned only {len(publications)} publications. Keeping existing data/publications.json."
            )
            status = build_status(
                result="reused_existing_data",
                message=f"Google Scholar sync returned only {len(publications)} publications. Existing publications.json was kept.",
                attempt_fields=attempt_fields,
                source=existing_source,
            )
            write_status_json(status_json, status)
            return status
        message = f"Scholar sync returned only {len(publications)} publications; aborting to avoid wiping current data."
        status = build_status(result="failed", message=message, attempt_fields=attempt_fields, source=existing_source)
        write_status_json(status_json, status)
        raise SystemExit(message)

    payload = merge_publications(
        publications,
        overrides,
        mode=sync_mode,
        citations_total=citations_total,
        scholar_metrics=scholar_metrics,
    )
    old_output = OUTPUT_PATH.read_text(encoding="utf-8") if OUTPUT_PATH.exists() else None
    save_publications_and_render_site(payload)
    print(f"Wrote {len(payload['publications'])} publications to {OUTPUT_PATH}")
    output_changed = old_output != OUTPUT_PATH.read_text(encoding="utf-8")
    status = build_status(
        result="success",
        message=(
            "Google Scholar sync completed successfully."
            if sync_mode == "scholar-sync"
            else "Google Scholar sync completed successfully through SerpAPI fallback."
        ),
        attempt_fields=attempt_fields,
        source=payload.get("source", {}),
    )
    status["output_changed"] = output_changed
    write_status_json(status_json, status)
    return status


def run_import_bibtex(path_arg: str, status_json: str | None = None) -> dict[str, Any]:
    overrides = load_json(OVERRIDES_PATH)
    bibtex_path = Path(path_arg).expanduser().resolve()
    if not bibtex_path.exists():
        raise SystemExit(f"BibTeX file not found: {bibtex_path}")

    publications = bibtex_to_publications(bibtex_path, overrides.get("scholar_profile_url", ""))
    if not publications:
        raise SystemExit(f"No BibTeX entries were imported from {bibtex_path}")

    payload = merge_publications(publications, overrides, mode="manual-bibtex-import")
    save_publications_and_render_site(payload)
    print(f"Imported {len(payload['publications'])} publications from {bibtex_path}")
    status = build_status(
        result="success",
        message=f"Imported publications from {bibtex_path.name}.",
        attempt_fields=make_timestamp_fields(dt.datetime.now(dt.timezone.utc)),
        source=payload.get("source", {}),
    )
    status["output_changed"] = True
    write_status_json(status_json, status)
    return status


def write_workflow_summary(status_json: str) -> None:
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return
    status = load_json(Path(status_json))
    if not status:
        return

    lines = [
        "## Google Scholar Sync",
        "",
        f"- Result: {status.get('message', 'No status message available.')}",
        f"- Attempted: {status.get('attempted_at_label', 'Unknown')}",
    ]
    if status.get("last_successful_sync_label"):
        lines.append(f"- Last successful sync: {status['last_successful_sync_label']}")
    if status.get("publications") is not None and status.get("citations") is not None:
        lines.append(f"- Indexed counts: {status['publications']} publications / {status['citations']} citations")
    if "output_changed" in status:
        lines.append(
            "- Publications file: "
            + ("updated during this run" if status.get("output_changed") else "no content change detected")
        )
    lines.append("")
    with Path(summary_path).open("a", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Build publications.json from Google Scholar or a manual BibTeX export.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    sync_scholar = subparsers.add_parser(
        "sync-scholar",
        help="Fetch the public Google Scholar profile and rebuild data/publications.json.",
    )
    sync_scholar.add_argument(
        "--soft-fail",
        action="store_true",
        help="Keep the existing publications.json and exit successfully when Google Scholar blocks automation.",
    )
    sync_scholar.add_argument(
        "--status-json",
        help="Optional path for writing a machine-readable sync status payload.",
    )

    import_bibtex = subparsers.add_parser(
        "import-bibtex",
        help="Use a manual Google Scholar BibTeX export as a fallback source and rebuild data/publications.json.",
    )
    import_bibtex.add_argument("path", help="Path to the exported .bib file.")
    import_bibtex.add_argument(
        "--status-json",
        help="Optional path for writing a machine-readable import status payload.",
    )

    write_summary = subparsers.add_parser(
        "write-summary",
        help="Write a GitHub Actions workflow summary from a status JSON file.",
    )
    write_summary.add_argument("status_json", help="Path to the status JSON generated by sync-scholar or import-bibtex.")

    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()

    if args.command == "sync-scholar":
        run_sync_scholar(soft_fail=args.soft_fail, status_json=args.status_json)
    elif args.command == "import-bibtex":
        run_import_bibtex(args.path, status_json=args.status_json)
    elif args.command == "write-summary":
        write_workflow_summary(args.status_json)
    else:
        parser.error(f"Unknown command: {args.command}")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
