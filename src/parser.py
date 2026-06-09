"""HTML parsers for Indeed search result pages and job detail pages.

We keep the selector logic in one place because Indeed periodically renames
classes. Each function returns a list of dicts or a single dict; callers stay
ignorant of the underlying HTML structure.
"""
from __future__ import annotations

import re
from typing import Iterable
from urllib.parse import urljoin

from selectolax.parser import HTMLParser


# ── Search results page ────────────────────────────────────────────────────────

_TITLE_SELECTORS = (
    "h2.jobTitle a",                # current pattern
    "a.jcs-JobTitle",                # legacy 2024 pattern
    "h2.jobTitle span[title]",       # fallback if anchor is wrapped
    "h2[class*='jobTitle'] a",
)
_COMPANY_SELECTORS = (
    "span[data-testid='company-name']",
    "span.companyName",
    "[data-testid='company-name']",
)
_LOCATION_SELECTORS = (
    "div[data-testid='text-location']",
    "div.companyLocation",
    "[data-testid='text-location']",
)
_SALARY_SELECTORS = (
    "div.metadata.salary-snippet-container",
    "div.salary-snippet",
    "[data-testid='attribute_snippet_testid']",
)
_POSTED_SELECTORS = (
    "span[data-testid='myJobsStateDate']",
    "span.date",
    "[data-testid='myJobsStateDate']",
)


def _first(node, selectors: Iterable[str]) -> str:
    """Try each selector; return the first match's stripped text."""
    for sel in selectors:
        try:
            hit = node.css_first(sel)
        except Exception:
            continue
        if hit and hit.text(strip=True):
            return hit.text(strip=True)
    return ""


def _job_id_from_card(card) -> str:
    """Extract Indeed's 'jk' job key from a card."""
    # Most cards have data-jk on the outer div OR on an inner anchor
    jk = card.attributes.get("data-jk")
    if jk:
        return jk
    anchor = card.css_first("a[data-jk]")
    if anchor:
        return anchor.attributes.get("data-jk", "")
    # Fallback: pull jk= from href
    a = card.css_first("a[href*='jk=']")
    if a:
        m = re.search(r"jk=([A-Za-z0-9]+)", a.attributes.get("href", ""))
        if m:
            return m.group(1)
    return ""


def parse_search_results(html: str, base_url: str) -> list[dict]:
    """Parse a single Indeed search-results page; return a list of job stubs.

    Each stub has positionName, company, location, salary, postedAt, url, jobKey.
    The detail-page fetch (in main.py) fills in `description`.
    """
    tree = HTMLParser(html)
    # The DOM hierarchy varies by Indeed experiment. The stable anchor is the
    # job card div carrying data-jk OR wrapping a header containing the title.
    cards = tree.css("div.job_seen_beacon, div[data-result-id], div[data-jk]")
    if not cards:
        # Fallback: each <h2.jobTitle> has a parent card
        titles = tree.css("h2.jobTitle, h2[class*='jobTitle']")
        cards = [t.parent.parent for t in titles if t.parent and t.parent.parent]

    seen: set[str] = set()
    out: list[dict] = []
    for card in cards:
        if card is None:
            continue
        jk = _job_id_from_card(card)
        if not jk or jk in seen:
            continue
        seen.add(jk)

        title = _first(card, _TITLE_SELECTORS)
        company = _first(card, _COMPANY_SELECTORS)
        location = _first(card, _LOCATION_SELECTORS)
        salary = _first(card, _SALARY_SELECTORS)
        posted = _first(card, _POSTED_SELECTORS)
        if posted:
            posted = posted.replace("Posted", "").replace("Active", "").strip()

        url = urljoin(base_url, f"/viewjob?jk={jk}")
        if not title or not company:
            # Card was malformed or it's an ad placeholder; skip
            continue

        out.append({
            "positionName": title,
            "company": company,
            "location": location,
            "salary": salary,
            "postedAt": posted,
            "url": url,
            "jobKey": jk,
        })
    return out


def has_next_page(html: str) -> bool:
    """True if there's a 'Next' link in the pagination block."""
    tree = HTMLParser(html)
    next_link = tree.css_first("a[data-testid='pagination-page-next'], a[aria-label='Next Page'], a[aria-label='Next']")
    return next_link is not None and next_link.attributes.get("href") is not None


# ── Detail page ───────────────────────────────────────────────────────────────

def parse_detail_page(html: str) -> str:
    """Extract the job description text from a viewjob page."""
    tree = HTMLParser(html)
    # The full description container is consistent across Indeed redesigns
    for sel in (
        "div#jobDescriptionText",
        "div[id='jobDescriptionText']",
        "div.jobsearch-JobComponent-description",
        "div[class*='jobsearch-JobComponent-description']",
    ):
        node = tree.css_first(sel)
        if node:
            text = node.text(separator="\n", strip=True)
            # Compact runs of blank lines for cleaner downstream LLM scoring
            text = re.sub(r"\n{3,}", "\n\n", text)
            return text[:12000]
    return ""
