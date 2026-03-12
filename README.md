# Simple UK Trades Collector

Uses Google Places Nearby Search to collect UK plumbers and electricians, stores data in SQLite, and exports an Apollo-ready CSV.

## What it stores

Single SQLite table: `listings`

- `place_id`
- `name`
- `area`
- `category`
- `review_count`
- `star_rating`
- `collected_at_utc`

Unique key is `(place_id, category)`.

## Setup

```powershell
python -m pip install -r requirements.txt
$env:GOOGLE_MAPS_API_KEY="YOUR_KEY"
```

## Run

```powershell
python .\google_maps_uk_trades.py
```

## Main options

- `--radius-km` search radius per grid point (max 50)
- `--step-factor` spacing between grid points (`radius * factor`)
- `--uk-bounds` crawl box as `min_lat,min_lon,max_lat,max_lon`
- `--keywords` defaults to `plumber electrician`
- `--split-threshold` if a search returns at least this many rows, split into 4 child searches (default `55`)
- `--max-split-depth` how many split levels to allow (default `1`)
- `--min-radius-km` stop splitting below this radius (default `8`)

## Outputs

- `uk_trades.db`
- `uk_trades_companies.csv`
- `apollo_upload_companies.csv`

Apollo CSV columns:

- `Company Name`
- `custom_area`
- `custom_google_reviews`
- `custom_google_rating`
- `custom_category`
- `BusinessName`
- `Area`
- `Trade`
- `trade`
- `X_Reviews`
- `X_Stars`
- `CompetitorName`
- `Y_Reviews`
- `Y_Stars`

For Apollo templates, use `X_Reviews`/`X_Stars` and `Y_Reviews`/`Y_Stars` as separate variables.
