import argparse
import csv
import math
import os
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path

import requests


NEARBY_SEARCH_URL = "https://maps.googleapis.com/maps/api/place/nearbysearch/json"
DEFAULT_KEYWORDS = ("plumber", "electrician")
DEFAULT_UK_BOUNDS = "49.8,-8.6,59.6,1.9"  # min_lat,min_lon,max_lat,max_lon
PAGE_TOKEN_DELAY_SECONDS = 2.5


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Simple UK plumbers/electricians collector using Google Places Nearby Search."
    )
    parser.add_argument("--api-key", default=os.getenv("GOOGLE_MAPS_API_KEY", ""))
    parser.add_argument("--areas-file", default="uk_areas.txt")
    parser.add_argument("--keywords", nargs="+", default=list(DEFAULT_KEYWORDS))
    parser.add_argument("--db-path", default="uk_trades.db")
    parser.add_argument("--output-csv", default="uk_trades_companies.csv")
    parser.add_argument("--apollo-csv", default="apollo_upload_companies.csv")
    parser.add_argument("--apollo-prefix", default="custom_")
    parser.add_argument("--uk-bounds", default=DEFAULT_UK_BOUNDS)
    parser.add_argument("--radius-km", type=float, default=50.0)
    parser.add_argument("--step-factor", type=float, default=1.3)
    parser.add_argument("--split-threshold", type=int, default=55)
    parser.add_argument("--max-split-depth", type=int, default=1)
    parser.add_argument("--min-radius-km", type=float, default=8.0)
    parser.add_argument("--timeout", type=int, default=30)
    parser.add_argument("--max-retries", type=int, default=5)
    return parser.parse_args()


def parse_bounds(bounds: str) -> tuple[float, float, float, float]:
    values = [v.strip() for v in bounds.split(",")]
    if len(values) != 4:
        raise ValueError("Expected --uk-bounds as: min_lat,min_lon,max_lat,max_lon")
    min_lat, min_lon, max_lat, max_lon = (float(v) for v in values)
    if min_lat >= max_lat or min_lon >= max_lon:
        raise ValueError("Invalid bounds. Ensure min values are smaller than max values.")
    return min_lat, min_lon, max_lat, max_lon


def km_to_lat_degrees(distance_km: float) -> float:
    return distance_km / 110.574


def km_to_lon_degrees(distance_km: float, at_lat: float) -> float:
    cosine = max(abs(math.cos(math.radians(at_lat))), 0.2)
    return distance_km / (111.320 * cosine)


def build_grid_points(
    min_lat: float,
    min_lon: float,
    max_lat: float,
    max_lon: float,
    radius_km: float,
    step_factor: float,
) -> list[tuple[float, float]]:
    lat_step = km_to_lat_degrees(radius_km * step_factor)
    points: list[tuple[float, float]] = []
    lat = min_lat
    row = 0

    while lat <= max_lat:
        lon_step = km_to_lon_degrees(radius_km * step_factor, lat)
        lon_offset = lon_step / 2 if row % 2 else 0.0
        lon = min_lon + lon_offset
        while lon <= max_lon:
            points.append((lat, lon))
            lon += lon_step
        lat += lat_step
        row += 1
    return points


def subdivide_point(point: tuple[float, float], radius_km: float) -> list[tuple[tuple[float, float], float]]:
    child_radius = radius_km / 2
    # This offset gives center overlap so dense cores are less likely to be missed.
    offset_km = child_radius / math.sqrt(2)
    lat, lon = point
    lat_offset = km_to_lat_degrees(offset_km)
    lon_offset = km_to_lon_degrees(offset_km, lat)

    children: list[tuple[tuple[float, float], float]] = []
    for lat_sign in (-1, 1):
        for lon_sign in (-1, 1):
            child_point = (lat + lat_sign * lat_offset, lon + lon_sign * lon_offset)
            children.append((child_point, child_radius))
    return children


def load_areas(path: Path) -> list[str]:
    if not path.exists():
        raise FileNotFoundError(f"Areas file not found: {path}")
    seen: set[str] = set()
    areas: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        value = line.strip()
        if not value or value.startswith("#"):
            continue
        key = value.lower()
        if key in seen:
            continue
        seen.add(key)
        areas.append(value)
    return areas


def find_area(address: str, area_names: list[str]) -> str:
    text = address.lower()
    for area in area_names:
        if area.lower() in text:
            return area
    return "Unknown"


def request_json(
    url: str,
    params: dict,
    timeout: int,
    max_retries: int,
) -> dict:
    for attempt in range(1, max_retries + 1):
        try:
            response = requests.get(url, params=params, timeout=timeout)
            response.raise_for_status()
            return response.json()
        except requests.RequestException:
            if attempt == max_retries:
                raise
            time.sleep(min(2**attempt, 15))
    return {}


def fetch_nearby_results(
    api_key: str,
    keyword: str,
    location: tuple[float, float],
    radius_meters: int,
    timeout: int,
    max_retries: int,
) -> tuple[list[dict], int]:
    params: dict[str, str | int] = {
        "key": api_key,
        "keyword": keyword,
        "location": f"{location[0]:.6f},{location[1]:.6f}",
        "radius": radius_meters,
        "region": "uk",
        "language": "en",
    }

    results: list[dict] = []
    http_calls = 0
    token_wait_retries = 0

    while True:
        data = request_json(NEARBY_SEARCH_URL, params, timeout, max_retries)
        http_calls += 1
        status = data.get("status", "")

        if status == "INVALID_REQUEST" and "pagetoken" in params and token_wait_retries < 3:
            token_wait_retries += 1
            time.sleep(PAGE_TOKEN_DELAY_SECONDS)
            continue
        if status not in {"OK", "ZERO_RESULTS"}:
            message = data.get("error_message", "No error message")
            raise RuntimeError(f"Google API status={status} keyword='{keyword}' message='{message}'")

        results.extend(data.get("results", []))
        next_token = data.get("next_page_token")
        if not next_token:
            break

        time.sleep(PAGE_TOKEN_DELAY_SECONDS)
        params = {"key": api_key, "pagetoken": next_token}
        token_wait_retries = 0

    return results, http_calls


def init_db(connection: sqlite3.Connection) -> None:
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS listings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            place_id TEXT NOT NULL,
            name TEXT NOT NULL,
            area TEXT NOT NULL,
            category TEXT NOT NULL,
            review_count INTEGER NOT NULL,
            star_rating REAL NOT NULL,
            collected_at_utc TEXT NOT NULL,
            UNIQUE(place_id, category)
        )
        """
    )
    connection.commit()


def upsert_listing(
    connection: sqlite3.Connection,
    place_id: str,
    name: str,
    area: str,
    category: str,
    review_count: int,
    star_rating: float,
) -> None:
    now_utc = datetime.now(timezone.utc).isoformat()
    connection.execute(
        """
        INSERT INTO listings (
            place_id, name, area, category, review_count, star_rating, collected_at_utc
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(place_id, category) DO UPDATE SET
            name = excluded.name,
            area = excluded.area,
            review_count = MAX(listings.review_count, excluded.review_count),
            star_rating = CASE
                WHEN excluded.review_count >= listings.review_count THEN excluded.star_rating
                ELSE listings.star_rating
            END,
            collected_at_utc = excluded.collected_at_utc
        """,
        (place_id, name, area, category, review_count, star_rating, now_utc),
    )


def export_main_csv(connection: sqlite3.Connection, output_path: Path) -> None:
    rows = connection.execute(
        """
        SELECT name, area, review_count, star_rating
        FROM listings
        ORDER BY area ASC, review_count DESC, name ASC
        """
    ).fetchall()
    with output_path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["name", "area", "review_count", "star_rating"])
        writer.writerows(rows)


def export_apollo_csv(connection: sqlite3.Connection, output_path: Path, apollo_prefix: str) -> None:
    prefix = (apollo_prefix or "custom_").strip()
    rows = connection.execute(
        """
        SELECT
            l.name AS business_name,
            l.area AS area,
            l.category AS trade,
            LOWER(l.category) AS trade_lower,
            l.review_count AS x_reviews,
            l.star_rating AS x_stars,
            COALESCE((
                SELECT c.name
                FROM listings c
                WHERE c.area = l.area
                  AND c.category = l.category
                  AND c.place_id <> l.place_id
                ORDER BY c.review_count DESC, c.star_rating DESC, c.name ASC
                LIMIT 1
            ), '') AS competitor_name,
            COALESCE((
                SELECT c.review_count
                FROM listings c
                WHERE c.area = l.area
                  AND c.category = l.category
                  AND c.place_id <> l.place_id
                ORDER BY c.review_count DESC, c.star_rating DESC, c.name ASC
                LIMIT 1
            ), 0) AS y_reviews,
            COALESCE((
                SELECT c.star_rating
                FROM listings c
                WHERE c.area = l.area
                  AND c.category = l.category
                  AND c.place_id <> l.place_id
                ORDER BY c.review_count DESC, c.star_rating DESC, c.name ASC
                LIMIT 1
            ), 0) AS y_stars
        FROM listings l
        ORDER BY l.area ASC, l.review_count DESC, l.name ASC
        """
    ).fetchall()
    with output_path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(
            [
                "Company Name",
                f"{prefix}area",
                f"{prefix}google_reviews",
                f"{prefix}google_rating",
                f"{prefix}category",
                "BusinessName",
                "Area",
                "Trade",
                "trade",
                "X_Reviews",
                "X_Stars",
                "CompetitorName",
                "Y_Reviews",
                "Y_Stars",
            ]
        )
        for (
            business_name,
            area,
            trade,
            trade_lower,
            x_reviews,
            x_stars,
            competitor_name,
            y_reviews,
            y_stars,
        ) in rows:
            writer.writerow(
                [
                    business_name,
                    area,
                    x_reviews,
                    x_stars,
                    trade,
                    business_name,
                    area,
                    trade,
                    trade_lower,
                    x_reviews,
                    x_stars,
                    competitor_name,
                    y_reviews,
                    y_stars,
                ]
            )


def validate_args(args: argparse.Namespace) -> None:
    if not args.api_key:
        raise ValueError("Google Maps API key is required. Use --api-key or GOOGLE_MAPS_API_KEY.")
    if args.radius_km <= 0 or args.radius_km > 50:
        raise ValueError("--radius-km must be > 0 and <= 50")
    if args.step_factor <= 0:
        raise ValueError("--step-factor must be > 0")
    if args.split_threshold <= 0:
        raise ValueError("--split-threshold must be > 0")
    if args.max_split_depth < 0:
        raise ValueError("--max-split-depth must be >= 0")
    if args.min_radius_km <= 0 or args.min_radius_km > 50:
        raise ValueError("--min-radius-km must be > 0 and <= 50")
    if args.timeout <= 0:
        raise ValueError("--timeout must be > 0")
    if args.max_retries < 1:
        raise ValueError("--max-retries must be >= 1")


def run() -> None:
    args = parse_args()
    validate_args(args)

    areas = load_areas(Path(args.areas_file))
    min_lat, min_lon, max_lat, max_lon = parse_bounds(args.uk_bounds)
    points = build_grid_points(
        min_lat=min_lat,
        min_lon=min_lon,
        max_lat=max_lat,
        max_lon=max_lon,
        radius_km=args.radius_km,
        step_factor=args.step_factor,
    )

    connection = sqlite3.connect(args.db_path)
    init_db(connection)

    total_http_calls = 0
    processed_rows = 0
    searches_executed = 0
    split_searches = 0

    try:
        for keyword in args.keywords:
            for idx, point in enumerate(points, start=1):
                queue: list[tuple[tuple[float, float], float, int]] = [(point, args.radius_km, 0)]
                while queue:
                    current_point, current_radius_km, depth = queue.pop(0)
                    searches_executed += 1
                    print(
                        f"[{keyword}] base {idx}/{len(points)} depth={depth} "
                        f"r={current_radius_km:.1f}km at ({current_point[0]:.4f},{current_point[1]:.4f})"
                    )

                    results, http_calls = fetch_nearby_results(
                        api_key=args.api_key,
                        keyword=keyword,
                        location=current_point,
                        radius_meters=int(current_radius_km * 1000),
                        timeout=args.timeout,
                        max_retries=args.max_retries,
                    )
                    total_http_calls += http_calls

                    for place in results:
                        place_id = place.get("place_id")
                        name = place.get("name")
                        if not place_id or not name:
                            continue
                        review_count = int(place.get("user_ratings_total") or 0)
                        rating = float(place.get("rating") or 0.0)
                        address = str(place.get("vicinity") or place.get("formatted_address") or "")
                        area = find_area(address, areas)
                        upsert_listing(
                            connection=connection,
                            place_id=place_id,
                            name=str(name).strip(),
                            area=area,
                            category=keyword,
                            review_count=review_count,
                            star_rating=rating,
                        )
                        processed_rows += 1
                    connection.commit()

                    can_split = (
                        len(results) >= args.split_threshold
                        and depth < args.max_split_depth
                        and (current_radius_km / 2) >= args.min_radius_km
                    )
                    if can_split:
                        for child_point, child_radius in subdivide_point(current_point, current_radius_km):
                            queue.append((child_point, child_radius, depth + 1))
                            split_searches += 1
    finally:
        export_main_csv(connection, Path(args.output_csv))
        export_apollo_csv(connection, Path(args.apollo_csv), args.apollo_prefix)
        total_unique = connection.execute("SELECT COUNT(*) FROM listings").fetchone()[0]
        connection.close()

    print("")
    print("Done.")
    print(f"Grid points: {len(points)}")
    print(f"Searches executed (base + splits): {searches_executed}")
    print(f"Split searches added: {split_searches}")
    print(f"HTTP requests sent: {total_http_calls}")
    print(f"Raw rows processed: {processed_rows}")
    print(f"Unique listings stored: {total_unique}")
    print(f"SQLite DB: {Path(args.db_path).resolve()}")
    print(f"CSV: {Path(args.output_csv).resolve()}")
    print(f"Apollo CSV: {Path(args.apollo_csv).resolve()}")


if __name__ == "__main__":
    run()
