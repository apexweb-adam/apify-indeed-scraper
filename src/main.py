"""Apify Actor entrypoint: scrape Indeed via Crawlee PlaywrightCrawler.

Why PlaywrightCrawler + residential proxy instead of plain httpx:
- Indeed serves a Cloudflare "Security Check" page to any non-residential IP
  with a real browser fingerprint check (TLS JA3, header order, JS challenge).
- Apify's residential proxy group (in the user's Creator plan) gives us clean
  IPs, and headless Chromium gives us the fingerprint + JS execution to clear
  the bot wall.
- Crawlee handles retries, proxy rotation, request queueing, and concurrency
  out of the box.

Cost shape: each search page render is ~3-5 seconds of headless Chromium.
For maxItems=50 with detail-page fetching, expect ~1-2 minutes runtime and
~0.05 compute units (about half a cent on Apify's pricing).
"""
from __future__ import annotations

import asyncio
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

from apify import Actor
from crawlee.crawlers import PlaywrightCrawler, PlaywrightCrawlingContext
from crawlee.proxy_configuration import ProxyConfiguration

from .parser import parse_search_results, parse_detail_page, has_next_page


# ── Indeed URL builder ─────────────────────────────────────────────────────────

INDEED_DOMAIN = {
    "US": "https://www.indeed.com",
    "UK": "https://uk.indeed.com",
    "CA": "https://ca.indeed.com",
    "AU": "https://au.indeed.com",
    "DE": "https://de.indeed.com",
    "FR": "https://fr.indeed.com",
    "NL": "https://nl.indeed.com",
    "ES": "https://es.indeed.com",
    "IT": "https://it.indeed.com",
}


def build_search_url(*, country: str, position: str, location: str,
                     freshness_days: int, start: int) -> str:
    """Build an Indeed search URL. `start` is 0, 10, 20, ... for pagination."""
    base = INDEED_DOMAIN.get((country or "US").upper(), INDEED_DOMAIN["US"])
    qs: dict[str, str | int] = {
        "q": position,
        "l": location,
        "sort": "date",
        "start": start,
    }
    if freshness_days and freshness_days > 0:
        qs["fromage"] = freshness_days
    return f"{base}/jobs?{urlencode(qs)}"


# ── Main loop ──────────────────────────────────────────────────────────────────

async def main() -> None:
    async with Actor:
        actor_input = await Actor.get_input() or {}
        position       = str(actor_input.get("position", "Program Director"))
        location       = str(actor_input.get("location", "United States"))
        country        = str(actor_input.get("country", "US")).upper()
        max_items      = int(actor_input.get("maxItems", 50))
        freshness_days = int(actor_input.get("freshnessDays", 14))
        fetch_details  = bool(actor_input.get("fetchDetails", True))

        Actor.log.info(
            f"Indeed search: position={position!r} location={location!r} "
            f"country={country} maxItems={max_items} fromage={freshness_days}d "
            f"detailFetch={fetch_details}"
        )

        # Residential proxy. ProxyConfiguration auto-fetches creds when running
        # on the Apify platform; locally it falls back to whatever APIFY_PROXY_*
        # vars are set (we leave this blank for local dry-runs).
        proxy_cfg = None
        try:
            proxy_cfg = await Actor.create_proxy_configuration(
                groups=["RESIDENTIAL"],
                country_code=country,
            )
        except Exception as e:
            Actor.log.warning(f"Could not create residential proxy config: {e}. "
                              "Falling back to default proxy.")

        # Crawler state we mutate from request handlers
        state = {
            "collected": 0,
            "seen_keys": set(),
            "search_pages_visited": 0,
            "max_search_pages": 10,  # 10 pages * 15 jobs/page = 150 max
        }

        crawler = PlaywrightCrawler(
            proxy_configuration=proxy_cfg,
            headless=True,
            max_requests_per_crawl=max_items * 3,  # safety ceiling
            max_request_retries=3,
            # Crawlee 1.x expects a timedelta here, not a raw int (bug #1).
            request_handler_timeout=timedelta(seconds=60),
        )

        @crawler.router.default_handler
        async def handle_search_page(ctx: PlaywrightCrawlingContext) -> None:
            """Process an Indeed search-results page."""
            if state["collected"] >= max_items:
                return
            state["search_pages_visited"] += 1

            html = await ctx.page.content()
            # Detect Cloudflare bot wall
            if "Security Check" in html or "Just a moment" in html:
                ctx.log.warning(f"Cloudflare challenge at {ctx.request.url}, retrying with new proxy")
                raise RuntimeError("cloudflare-bot-wall")

            base_url = INDEED_DOMAIN.get(country, INDEED_DOMAIN["US"])
            stubs = parse_search_results(html, base_url)
            ctx.log.info(f"Page {state['search_pages_visited']}: parsed {len(stubs)} job stubs")

            for stub in stubs:
                if state["collected"] >= max_items:
                    break
                jk = stub["jobKey"]
                if jk in state["seen_keys"]:
                    continue
                state["seen_keys"].add(jk)

                if fetch_details:
                    # Enqueue detail page; the handler tags it with the stub
                    # data so we don't have to re-fetch the stub.
                    await ctx.enqueue_links(
                        urls=[stub["url"]],
                        user_data={"stub": stub, "kind": "detail"},
                        label="detail",
                    )
                else:
                    await _push_item(stub, description="")
                    state["collected"] += 1

            # Pagination
            if (state["collected"] < max_items
                    and state["search_pages_visited"] < state["max_search_pages"]
                    and has_next_page(html)):
                next_start = state["search_pages_visited"] * 10
                next_url = build_search_url(
                    country=country, position=position, location=location,
                    freshness_days=freshness_days, start=next_start,
                )
                await ctx.add_requests([next_url])

        @crawler.router.handler("detail")
        async def handle_detail_page(ctx: PlaywrightCrawlingContext) -> None:
            """Pull the full description from the detail page and push the item."""
            if state["collected"] >= max_items:
                return

            stub = (ctx.request.user_data or {}).get("stub") or {}
            html = await ctx.page.content()
            if "Security Check" in html or "Just a moment" in html:
                ctx.log.warning(f"Cloudflare on detail page {ctx.request.url}")
                raise RuntimeError("cloudflare-bot-wall")

            description = parse_detail_page(html)
            await _push_item(stub, description=description)
            state["collected"] += 1

        async def _push_item(stub: dict, *, description: str) -> None:
            await Actor.push_data({
                "positionName": stub.get("positionName") or "",
                "company": stub.get("company") or "",
                "location": stub.get("location") or "",
                "salary": stub.get("salary") or "",
                "postedAt": stub.get("postedAt") or "",
                "url": stub.get("url") or "",
                "description": description,
                "scrapedAt": datetime.now(timezone.utc).isoformat(),
            })

        start_url = build_search_url(
            country=country, position=position, location=location,
            freshness_days=freshness_days, start=0,
        )
        Actor.log.info(f"Start URL: {start_url}")
        await crawler.run([start_url])

        Actor.log.info(
            f"Done. Wrote {state['collected']} items across "
            f"{state['search_pages_visited']} search pages."
        )


if __name__ == "__main__":
    asyncio.run(main())
