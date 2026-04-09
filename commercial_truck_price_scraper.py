"""
Scrape used commercial truck listing prices and store snapshots in CSV.

Primary output columns:
- truck_name
- price
- date_found

Extra context columns are included to make downstream analysis easier.

Usage examples:
    python commercial_truck_price_scraper.py --source rfrused
    python commercial_truck_price_scraper.py --source commercialtrucktrader --max-listings 80
    python commercial_truck_price_scraper.py --source truckpaper --backfill-wayback --start-date 2018-01-01
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup


DEFAULT_OUTPUT = Path("truck_price_history.csv")

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    )
}

SOURCE_CONFIG = {
    "rfrused": {
        "base_url": "https://www.rfrused.com",
        "search_urls": [
            "https://www.rfrused.com/inventory/trucks",
            "https://www.rfrused.com/inventory/tractors",
        ],
    },
    "commercialtrucktrader": {
        "base_url": "https://www.commercialtrucktrader.com",
        "search_urls": [
            "https://www.commercialtrucktrader.com/Used/trucks-for-sale",
        ],
    },
    "truckpaper": {
        "base_url": "https://www.truckpaper.com",
        "search_urls": [
            "https://www.truckpaper.com/listings/search?Category=16000",
        ],
    },
    "ritchiebros": {
        "base_url": "https://www.rbauction.com",
        "search_urls": [
            "https://www.rbauction.com/cp/trucks",
        ],
    },
}


@dataclass
class Listing:
    source: str
    listing_url: str
    truck_name: str
    price: str
    date_found: str
    year: str = ""
    make: str = ""
    model: str = ""
    mileage: str = ""
    currency: str = "USD"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Scrape used commercial truck prices into CSV."
    )
    parser.add_argument(
        "--source",
        choices=sorted(SOURCE_CONFIG.keys()),
        default="rfrused",
        help="Listing source to scrape.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT,
        help=f"CSV output path (default: {DEFAULT_OUTPUT}).",
    )
    parser.add_argument(
        "--max-listings",
        type=int,
        default=60,
        help="Maximum listings to write for this run.",
    )
    parser.add_argument(
        "--request-delay-seconds",
        type=float,
        default=0.8,
        help="Delay between requests to avoid aggressive scraping.",
    )
    parser.add_argument(
        "--timeout-seconds",
        type=float,
        default=30.0,
        help="HTTP timeout per request.",
    )
    parser.add_argument(
        "--backfill-wayback",
        action="store_true",
        help=(
            "Try quarterly historical snapshots via Internet Archive (best effort). "
            "Useful for collecting older price snapshots where available."
        ),
    )
    parser.add_argument(
        "--start-date",
        type=str,
        default="2019-01-01",
        help="Start date for Wayback backfill in YYYY-MM-DD.",
    )
    parser.add_argument(
        "--end-date",
        type=str,
        default=dt.date.today().isoformat(),
        help="End date for Wayback backfill in YYYY-MM-DD.",
    )
    return parser.parse_args()


def to_quarter_dates(start_date: dt.date, end_date: dt.date) -> list[dt.date]:
    dates: list[dt.date] = []
    year = start_date.year
    quarter_month = ((start_date.month - 1) // 3) * 3 + 1
    cursor = dt.date(year, quarter_month, 1)
    while cursor <= end_date:
        dates.append(cursor)
        next_month = cursor.month + 3
        next_year = cursor.year + (1 if next_month > 12 else 0)
        next_month = next_month if next_month <= 12 else next_month - 12
        cursor = dt.date(next_year, next_month, 1)
    return dates


def request_text(url: str, timeout_seconds: float) -> str:
    response = requests.get(url, headers=HEADERS, timeout=timeout_seconds)
    response.raise_for_status()
    return response.text


def extract_listing_links(html: str, base_url: str) -> list[str]:
    soup = BeautifulSoup(html, "html.parser")
    links: set[str] = set()
    for a_tag in soup.select("a[href]"):
        href = a_tag.get("href", "").strip()
        if not href:
            continue
        abs_url = urljoin(base_url, href)
        lowered = abs_url.lower()
        looks_like_listing = any(
            token in lowered
            for token in (
                "/listing/",
                "/inventory/",
                "/truck/",
                "/equipment/",
                "ad-",
                "stock",
                "vin",
            )
        )
        if looks_like_listing and abs_url.startswith("http"):
            links.add(abs_url.split("#")[0])
    return sorted(links)


def parse_price(text: str) -> str:
    match = re.search(r"\$[\d,]+(?:\.\d{2})?", text)
    return match.group(0) if match else ""


def infer_vehicle_parts(name: str) -> tuple[str, str, str]:
    name_clean = re.sub(r"\s+", " ", name).strip()
    if not name_clean:
        return "", "", ""
    parts = name_clean.split(" ")
    year = parts[0] if parts and re.fullmatch(r"(19|20)\d{2}", parts[0]) else ""
    make = parts[1] if year and len(parts) > 1 else ""
    model = " ".join(parts[2:]) if year and len(parts) > 2 else ""
    return year, make, model


def parse_listing_page(html: str, url: str, source: str, date_found: str) -> Listing:
    soup = BeautifulSoup(html, "html.parser")

    name = ""
    price = ""
    mileage = ""
    year = ""
    make = ""
    model = ""

    # JSON-LD is usually the most structured source for listing details.
    for script_tag in soup.select('script[type="application/ld+json"]'):
        raw = script_tag.string or script_tag.text or ""
        if not raw.strip():
            continue
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            continue
        nodes = payload if isinstance(payload, list) else [payload]
        for node in nodes:
            if not isinstance(node, dict):
                continue
            node_type = str(node.get("@type", "")).lower()
            if "vehicle" in node_type or "product" in node_type:
                name = str(node.get("name", "")).strip() or name
                if not price:
                    offers = node.get("offers")
                    if isinstance(offers, dict):
                        raw_price = offers.get("price")
                        if raw_price:
                            price = f"${raw_price}"
                if not mileage:
                    odometer = node.get("mileageFromOdometer")
                    if isinstance(odometer, dict):
                        mileage_value = odometer.get("value")
                        if mileage_value:
                            mileage = str(mileage_value)
                year = str(node.get("vehicleModelDate", "")).strip() or year
                brand = node.get("brand")
                if isinstance(brand, dict):
                    make = str(brand.get("name", "")).strip() or make
                model = str(node.get("model", "")).strip() or model

    if not name:
        h1 = soup.find("h1")
        name = h1.get_text(" ", strip=True) if h1 else ""
    if not name:
        og_title = soup.find("meta", attrs={"property": "og:title"})
        if og_title and og_title.get("content"):
            name = og_title["content"].strip()
    if not price:
        price = parse_price(soup.get_text(" ", strip=True))

    if not any((year, make, model)):
        parsed_year, parsed_make, parsed_model = infer_vehicle_parts(name)
        year = year or parsed_year
        make = make or parsed_make
        model = model or parsed_model

    return Listing(
        source=source,
        listing_url=url,
        truck_name=name,
        price=price,
        date_found=date_found,
        year=year,
        make=make,
        model=model,
        mileage=mileage,
    )


def unique_non_empty(listings: Iterable[Listing]) -> list[Listing]:
    seen: set[tuple[str, str, str]] = set()
    result: list[Listing] = []
    for item in listings:
        key = (item.source, item.listing_url, item.date_found)
        if key in seen:
            continue
        seen.add(key)
        if item.price or item.truck_name:
            result.append(item)
    return result


def scrape_ritchiebros_from_next_data(
    search_html: str, source: str, date_found: str, max_listings: int
) -> list[Listing]:
    soup = BeautifulSoup(search_html, "html.parser")
    next_data = soup.find("script", id="__NEXT_DATA__")
    if not next_data or not next_data.string:
        return []
    try:
        payload = json.loads(next_data.string)
    except json.JSONDecodeError:
        return []

    records = (
        payload.get("props", {})
        .get("pageProps", {})
        .get("data", {})
        .get("results", {})
        .get("records", [])
    )
    if not isinstance(records, list):
        return []

    out: list[Listing] = []
    for record in records[:max_listings]:
        if not isinstance(record, dict):
            continue
        year = str(record.get("manufactureYear", "")).strip()
        make = str(record.get("manufacturerLocalized", "")).strip()
        model = str(record.get("modelLocalized", "")).strip()
        desc = str(record.get("assetDescription", "")).strip()
        mileage = str(record.get("usageHours", "")).strip()
        currency = str(record.get("priceCurrency", "USD")).strip() or "USD"
        start_price = record.get("startPrice")
        price = ""
        if isinstance(start_price, (int, float)):
            price = f"${start_price:,.0f}"

        truck_name = desc or " ".join(part for part in [year, make, model] if part).strip()
        listing_id = str(record.get("listingId", "")).strip()
        listing_url = (
            f"https://www.rbauction.com/asset-detail/{listing_id}"
            if listing_id
            else "https://www.rbauction.com/cp/trucks"
        )
        out.append(
            Listing(
                source=source,
                listing_url=listing_url,
                truck_name=truck_name,
                price=price,
                date_found=date_found,
                year=year,
                make=make,
                model=model,
                mileage=mileage,
                currency=currency,
            )
        )
    return out


def scrape_current_snapshot(
    source: str,
    max_listings: int,
    request_delay_seconds: float,
    timeout_seconds: float,
) -> list[Listing]:
    cfg = SOURCE_CONFIG[source]
    date_found = dt.date.today().isoformat()
    found: list[Listing] = []

    for search_url in cfg["search_urls"]:
        try:
            html = request_text(search_url, timeout_seconds=timeout_seconds)
        except requests.RequestException as exc:
            print(f"[WARN] Could not fetch search URL {search_url}: {exc}")
            continue

        if source == "ritchiebros":
            found.extend(
                scrape_ritchiebros_from_next_data(
                    search_html=html,
                    source=source,
                    date_found=date_found,
                    max_listings=max_listings,
                )
            )
            if len(found) >= max_listings:
                break
            continue

        links = extract_listing_links(html, cfg["base_url"])
        for link in links:
            if len(found) >= max_listings:
                break
            try:
                detail_html = request_text(link, timeout_seconds=timeout_seconds)
            except requests.RequestException:
                continue
            listing = parse_listing_page(
                detail_html,
                url=link,
                source=source,
                date_found=date_found,
            )
            if listing.truck_name or listing.price:
                found.append(listing)
            time.sleep(request_delay_seconds)
        if len(found) >= max_listings:
            break

    return unique_non_empty(found)


def wayback_snapshot_url(target_url: str, snapshot_date: dt.date) -> str | None:
    # Returns closest archived snapshot for the quarter date, if present.
    timestamp = snapshot_date.strftime("%Y%m%d")
    cdx_url = (
        "https://web.archive.org/cdx/search/cdx"
        f"?url={target_url}"
        "&output=json"
        "&fl=timestamp,original,statuscode,mimetype"
        "&filter=statuscode:200"
        "&filter=mimetype:text/html"
        f"&from={timestamp}&to={timestamp}1231"
        "&limit=1"
    )
    try:
        response = requests.get(cdx_url, headers=HEADERS, timeout=25)
        response.raise_for_status()
        rows = response.json()
    except Exception:
        return None
    if not isinstance(rows, list) or len(rows) < 2:
        return None
    record = rows[1]
    if len(record) < 2:
        return None
    ts = record[0]
    original = record[1]
    return f"https://web.archive.org/web/{ts}/{original}"


def scrape_wayback_quarters(
    source: str,
    max_listings: int,
    request_delay_seconds: float,
    timeout_seconds: float,
    start_date: dt.date,
    end_date: dt.date,
) -> list[Listing]:
    cfg = SOURCE_CONFIG[source]
    rows: list[Listing] = []

    for quarter_start in to_quarter_dates(start_date, end_date):
        quarter_date = quarter_start.isoformat()
        print(f"[INFO] Quarter snapshot: {quarter_date}")
        for search_url in cfg["search_urls"]:
            archived_search = wayback_snapshot_url(search_url, quarter_start)
            if not archived_search:
                continue
            try:
                search_html = request_text(archived_search, timeout_seconds=timeout_seconds)
            except requests.RequestException:
                continue
            links = extract_listing_links(search_html, cfg["base_url"])
            for link in links[:max_listings]:
                archived_detail = wayback_snapshot_url(link, quarter_start)
                if not archived_detail:
                    continue
                try:
                    detail_html = request_text(
                        archived_detail,
                        timeout_seconds=timeout_seconds,
                    )
                except requests.RequestException:
                    continue
                listing = parse_listing_page(
                    detail_html,
                    url=link,
                    source=source,
                    date_found=quarter_date,
                )
                if listing.truck_name or listing.price:
                    rows.append(listing)
                time.sleep(request_delay_seconds)
    return unique_non_empty(rows)


def append_to_csv(path: Path, listings: list[Listing]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = [
        "truck_name",
        "price",
        "date_found",
        "source",
        "listing_url",
        "year",
        "make",
        "model",
        "mileage",
        "currency",
    ]

    existing_keys: set[tuple[str, str, str]] = set()
    if path.exists():
        with path.open("r", newline="", encoding="utf-8") as fh:
            reader = csv.DictReader(fh)
            for row in reader:
                existing_keys.add(
                    (row.get("source", ""), row.get("listing_url", ""), row.get("date_found", ""))
                )

    wrote_header = not path.exists()
    with path.open("a", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        if wrote_header:
            writer.writeheader()
        for listing in listings:
            dedupe_key = (listing.source, listing.listing_url, listing.date_found)
            if dedupe_key in existing_keys:
                continue
            writer.writerow(
                {
                    "truck_name": listing.truck_name,
                    "price": listing.price,
                    "date_found": listing.date_found,
                    "source": listing.source,
                    "listing_url": listing.listing_url,
                    "year": listing.year,
                    "make": listing.make,
                    "model": listing.model,
                    "mileage": listing.mileage,
                    "currency": listing.currency,
                }
            )
            existing_keys.add(dedupe_key)


def main() -> int:
    args = parse_args()
    source = args.source
    print(f"[INFO] Source: {source}")

    listings = scrape_current_snapshot(
        source=source,
        max_listings=args.max_listings,
        request_delay_seconds=args.request_delay_seconds,
        timeout_seconds=args.timeout_seconds,
    )

    if args.backfill_wayback:
        try:
            start_date = dt.date.fromisoformat(args.start_date)
            end_date = dt.date.fromisoformat(args.end_date)
        except ValueError as exc:
            print(f"[ERROR] Invalid date: {exc}")
            return 2
        if end_date < start_date:
            print("[ERROR] end-date must be >= start-date")
            return 2
        listings.extend(
            scrape_wayback_quarters(
                source=source,
                max_listings=min(args.max_listings, 25),
                request_delay_seconds=args.request_delay_seconds,
                timeout_seconds=args.timeout_seconds,
                start_date=start_date,
                end_date=end_date,
            )
        )

    listings = unique_non_empty(listings)
    append_to_csv(args.output, listings)
    print(f"[INFO] Wrote {len(listings)} rows to {args.output}")
    print("[INFO] Tip: run this script every 3 months to build a price history.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
