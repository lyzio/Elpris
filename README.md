# Elpris

Self-hosted Swedish electricity prices with weather and European market data, an analysis of what moves the price, and a
private charging page that tells you on Signal (or anything [Apprise](https://github.com/caronc/apprise) supports) when
it's cheap to charge.

**Documentation:** https://lyzio.github.io/Elpris/

![Prices](docs/img/prices.png)

## Features

- **Prices** – 15-minute day-ahead prices for SE1–SE4 from Nord Pool, with three years of history from ENTSO-E.
  Hourly, daily, weekly and monthly views; overlays for wind, sun and neighbouring zones (Germany, Poland, Lithuania, Denmark).
- **Weather** – wind at 10 m and turbine height, temperature and sunshine for a few points per zone (Open-Meteo).
- **Market data** – neighbour prices, cross-border flows, wind output, load, hydro reservoirs and nuclear outages (ENTSO-E).
- **Analysis** – every hour compared with its normal price, grouped by weather and market drivers.
- **Production & CO₂** – generation mix per zone and carbon intensity per hour, including imports.
- **Forecast** – estimated prices for the six days after tomorrow, with an uncertainty band and a backtest against "same as last week".
- **Map** – Nordic and Baltic zones coloured by price hour by hour, cable flows as arrows, live SMHI stations.
- **Charging page** (6-digit PIN) – any number of chargers, each with its own zone, fees, VAT, colour thresholds,
  recipients and notification rules: daily price, tomorrow's prices, price- or CO₂-below-limit alerts, and the cheapest N-hour
  window before a set time. A charging log shows what each session cost, saved and emitted.
- **Public page, widget and push** – opt-in link per charger with today's and tomorrow's price, a compact widget view, and web push
- **Public compare page** – one link with the chargers you choose side by side: cheapest now/today/tomorrow, best 4-hour window, a line per charger, a widget and push
  ("tomorrow's price is out", "cheap right now") for anyone with the link – installable on the home screen.

## Quick start

```bash
git clone https://github.com/lyzio/Elpris.git elpris && cd elpris
cp .env.example .env && chmod 600 .env   # add your ENTSO-E token and a 6-digit PIN
docker compose up -d                     # or: podman-compose up -d
```

Open http://127.0.0.1:8095 and put a reverse proxy with https in front (see `Caddyfile.example`).
For Signal, see [Setup → Signal](https://lyzio.github.io/Elpris/setup.html#signal).

All settings and secrets live in `.env`; see [`.env.example`](.env.example). Data is one SQLite file in `./data`.

## Development

```bash
pip install -r app/requirements.txt pytest
pytest -q
cd app && DB_PATH=../data/dev.db CHARGING_PIN=123456 COOKIE_SECURE=0 flask --app app run --debug
```

Pushes to `master` run the tests and publish `ghcr.io/lyzio/elpris:latest` (amd64 + arm64); tags `vX.Y.Z` publish versioned images.

## Data sources

Nord Pool (unofficial public endpoint, may change), ENTSO-E Transparency Platform (free token), Open-Meteo (free,
non-commercial) and the ECB. Elpris ships no data; each installation fetches its own. Check each source's terms before using
the data beyond personal use. Not affiliated with any of them.

## License

[GNU AGPL-3.0](LICENSE). If you run a modified version as a service for others, you must offer them its source.
Bundled: Chart.js (MIT), Leaflet (BSD-2-Clause), zone outlines from
[Electricity Maps](https://github.com/electricitymaps/electricitymaps-contrib) (AGPL-3.0). Map tiles © OpenStreetMap contributors.
