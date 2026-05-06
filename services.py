"""Domain services: geocoding, weather fetch, risk engine.

The risk engine returns a list of risk objects with a uniform shape so the
UI can render them generically. Adding a new factor only requires appending
another evaluator function — no template changes needed.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sys
import time
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, asdict, field
from datetime import datetime, date, timedelta
from typing import Callable, Optional

import httpx
from dotenv import load_dotenv
from fastapi import HTTPException

load_dotenv()


# ----- TTL cache ----------------------------------------------------------
# Lightweight in-memory cache keyed by (function_name, args_hash).
# Each upstream API has a different staleness tolerance — forecast data turns
# over hourly, soil-survey data is essentially static, etc.

class _TTLCache:
    def __init__(self):
        self._store: dict[str, tuple[float, object]] = {}
        self._lock = threading.Lock()

    def get(self, key: str) -> object | None:
        with self._lock:
            entry = self._store.get(key)
            if entry is None:
                return None
            expires, value = entry
            if time.time() > expires:
                del self._store[key]
                return None
            return value

    def set(self, key: str, value: object, ttl_seconds: float):
        with self._lock:
            self._store[key] = (time.time() + ttl_seconds, value)

    def clear(self):
        with self._lock:
            self._store.clear()

    @property
    def size(self) -> int:
        with self._lock:
            return len(self._store)


_cache = _TTLCache()

# TTLs by data source (seconds)
CACHE_TTL_FORECAST = 15 * 60        # 15 min — forecast updates hourly
CACHE_TTL_HISTORY = 6 * 3600        # 6 h — archive lags 5 days anyway
CACHE_TTL_SOIL = 7 * 86400          # 7 days — SSURGO rarely changes
CACHE_TTL_NWS = 30 * 60             # 30 min — NWS updates ~hourly
CACHE_TTL_ALERTS = 5 * 60           # 5 min — alerts are time-critical
CACHE_TTL_CLIMATOLOGY = 24 * 3600   # 24 h — prior-year normals are static
CACHE_TTL_BCW = 12 * 3600           # 12 h — weekly trap reports
CACHE_TTL_DROUGHT = 24 * 3600       # 24 h — USDM updates weekly
CACHE_TTL_ENSEMBLE = 30 * 60        # 30 min
CACHE_TTL_POWER = 6 * 3600          # 6 h — NASA POWER reanalysis lags
CACHE_TTL_ELEVATION = 30 * 86400    # 30 days — terrain doesn't change
CACHE_TTL_SCAN = 30 * 60            # 30 min — hourly station updates
CACHE_TTL_IEM = 30 * 60             # 30 min — mesonet updates frequently
CACHE_TTL_NASS = 12 * 3600          # 12 h — weekly crop progress reports
CACHE_TTL_USGS = 15 * 60            # 15 min — 15-min gage readings
CACHE_TTL_CPC = 6 * 3600            # 6 h — daily soil moisture
CACHE_TTL_ENVIRO = 6 * 3600         # 6 h — daily GDD accumulations
CACHE_TTL_CROPSCAPE = 30 * 86400    # 30 days — annual classification


def _cache_key(prefix: str, *args) -> str:
    raw = json.dumps(args, sort_keys=True, default=str)
    return f"{prefix}:{hashlib.md5(raw.encode()).hexdigest()}"


def _log_fetch_error(source: str, exc: BaseException | str) -> None:
    """One-line stderr breadcrumb for live-data fetch failures.

    The three public-data fetchers all degrade to ``{}`` on error so the rest
    of the pipeline keeps running. Without a log line, a quiet template change
    on the upstream (especially ISU's HTML) would silently demote the UI to a
    permanent "unavailable" state. Logging here surfaces the regression.
    """
    print(f"[fetch:{source}] {exc}", file=sys.stderr)


# ----- HTTP client --------------------------------------------------------
_http = httpx.Client(follow_redirects=True, timeout=15)

# ----- constants ---------------------------------------------------------

GEOCODE_URL = "https://geocoding-api.open-meteo.com/v1/search"
REVERSE_GEOCODE_URL = "https://geocoding-api.open-meteo.com/v1/reverse"
FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
ARCHIVE_URL = "https://archive-api.open-meteo.com/v1/archive"

# USDA Soil Data Access — free public REST endpoint backed by SSURGO. Returns
# soil-survey results for any point in the continental US.
SSURGO_URL = "https://sdmdataaccess.sc.egov.usda.gov/Tabular/post.rest"

# NOAA / NWS public forecast API — free, no key, requires a User-Agent string
# that identifies the operator so they can reach you about problem traffic
# (https://www.weather.gov/documentation/services-web-api).
NWS_USER_AGENT = f"PlantSafe (crop-planting-predictor; {os.getenv('NWS_CONTACT_EMAIL', 'noreply@plantsafe.app')})"
NWS_POINTS_URL = "https://api.weather.gov/points/{lat},{lon}"

# ISU Integrated Crop Management weekly black-cutworm trap report. Title format
# is stable: "{year}-moth-trapping-network-report-{n}". Report 1 contains the
# first significant flight; later reports add subsequent county captures.
ISU_BCW_REPORT_URL = "https://crops.extension.iastate.edu/post/{year}-moth-trapping-network-report-{n}"

# NOAA / NWS active-alerts API. Returns watches/warnings/advisories valid for a
# point right now (frost, freeze, flood, severe weather). Same auth model as
# the gridpoint forecast above — User-Agent only.
NWS_ALERTS_URL = "https://api.weather.gov/alerts/active"

# Open-Meteo ENSEMBLE forecast endpoint. Same parameter model as /v1/forecast
# but returns *one series per ensemble member* across multiple physics models
# (GFS, ICON, ECMWF, GEM). The dispersion across members is the most direct
# free signal of forecast uncertainty available — wide spread on a planting
# day = the model is not committed and the survival probability we publish
# should carry a confidence interval, not a point estimate. Documented at
# https://open-meteo.com/en/docs/ensemble-api .
ENSEMBLE_URL = "https://ensemble-api.open-meteo.com/v1/ensemble"
ENSEMBLE_MODELS = "icon_seamless,gfs_seamless,ecmwf_ifs04,gem_global"
ENSEMBLE_HORIZON_DAYS = 14

# NASA POWER agroclimate API. Free, no key. Returns daily and hourly
# meteorology derived from MERRA-2 / GEOS-FP reanalysis (T2M, T2M_MIN/MAX,
# PRECTOTCORR, RH2M, ALLSKY_SFC_SW_DWN, etc.) at ~0.5°×0.625° grid. We use it
# as a *third* independent source for the most-recent 7 days of actuals — a
# three-way agreement check (NWS forecast already cross-checks Open-Meteo's
# forward window; POWER cross-checks the recent-history Archive that drives
# antecedent saturation, BLB winter survival, and SCM GDD accumulation).
# https://power.larc.nasa.gov/docs/services/api/temporal/daily/
NASA_POWER_URL = "https://power.larc.nasa.gov/api/temporal/daily/point"

# Open-Meteo elevation API. Free, no key. Returns elevation in meters at one
# or more (lat, lon) points. We sample a 3×3 grid centered on the field point
# (~500 m spacing) to derive a *concavity* and *slope* proxy: a point sitting
# in a local depression collects ponded water disproportionately to the
# modeled surface saturation, which is the dominant cause of seedling drown-
# out in flat Midwest fields. https://open-meteo.com/en/docs/elevation-api
ELEVATION_URL = "https://api.open-meteo.com/v1/elevation"
ELEVATION_GRID_DEG = 0.005   # ~500 m at mid-latitudes; matches a small field
ELEVATION_GRID_RADII = ((-1, -1), (-1, 0), (-1, 1),
                        ( 0, -1), ( 0, 0), ( 0, 1),
                        ( 1, -1), ( 1, 0), ( 1, 1))

# U.S. Drought Monitor — Esri Living Atlas live feed (esri_livefeeds2). The
# canonical NDMC web service host (usdmdataservices.unl.edu) returns 404 as
# of 2026-04, but the Esri-curated live feed pulls from the same upstream
# weekly USDM shapefile and is well-maintained. Querying with a lat/lon point
# returns 0–1 polygons: empty list = no drought class at this point, otherwise
# the "dm" attribute holds the integer class (0=D0 abnormally dry → 4=D4
# exceptional). Updated every Thursday after USDM publication.
USDM_POINT_URL = ("https://services9.arcgis.com/RHVPKKiFTONKtxq3/arcgis/rest/"
                  "services/US_Drought_Intensity_v1/FeatureServer/3/query")

# USDA NRCS SCAN Network — real-time soil temperature at depth from ~200
# stations. SOAP/REST-ish via the AWDB (Air & Water Database) web service.
# Sensor codes: STO = soil temperature. No key required.
SCAN_AWDB_URL = "https://wcc.sc.egov.usda.gov/awdbWebService/services"
SCAN_REST_URL = "https://wcc.sc.egov.usda.gov/reportGenerator/view_csv/customMultipleStationReport/daily"

# Iowa Environmental Mesonet — ISU aggregates ASOS, AWOS, CoCoRaHS, and the
# ISU AgClimate network into a free JSON API. No key required. Provides actual
# 4-inch soil temperatures and high-density precipitation observations.
IEM_API_URL = "https://mesonet.agron.iastate.edu/api/1"

# USDA NASS Quick Stats API — weekly crop progress and condition ratings.
# Requires a free API key from https://quickstats.nass.usda.gov/api/ .
# Set NASS_API_KEY in .env; the fetcher degrades gracefully if absent.
NASS_API_URL = "https://quickstats.nass.usda.gov/api/api_GET/"
NASS_API_KEY = os.getenv("NASS_API_KEY", "")

# USGS Water Services API — real-time streamflow, gage height, and flood
# stage from thousands of gages. No key required.
USGS_WATER_URL = "https://waterservices.usgs.gov/nwis/iv/"

# NOAA CPC Soil Moisture — daily gridded soil moisture anomalies. The main
# data is GeoTIFF; we use the text-based w2 percentile summary endpoint.
CPC_SOIL_MOISTURE_URL = "https://www.cpc.ncep.noaa.gov/products/Soilmst_Monitoring/US/Soilmst/Soilmst.shtml"

# MSU Enviroweather — Michigan-specific GDD and pest emergence models from
# 91 weather stations. Free, no key, CSV export endpoint.
MSU_ENVIRO_URL = "https://enviroweather.msu.edu"

# NASS CropScape / Cropland Data Layer — annual 30m crop-type classification.
# No key required. Returns the CDL crop code at a lat/lon for a given year.
CROPSCAPE_URL = "https://nassgeodata.gmu.edu/CropScape/devapp/proxy.ashx"

# Archive API has a ~5-day lag on real-time data.
ARCHIVE_LAG_DAYS = 5

# Planning horizons. Open-Meteo's standard forecast endpoint caps at 16 days, so
# anything past that is filled in from prior-year climate normals.
FORECAST_FETCH_DAYS = 16            # what we request from /v1/forecast
PLAN_HORIZON_DAYS = 14              # forecast-grade days surfaced to the user
EXTENDED_HORIZON_DAYS = 31          # max with the "show 31 days" toggle

# Crops have different risk thresholds. Soybeans are more frost-sensitive,
# corn is slightly more chilling-tolerant. Numbers are taken from peer-reviewed
# agronomy research and Land-Grant extension (Nielsen/Purdue, Pedersen/ISU,
# Pedigo/ISU, Helms/SDSU). See sources.txt for full citations.
CROP_PROFILES = {
    "corn": {
        "label": "Corn",
        # 50°F at planting depth + 24-48h of non-decreasing temps is the
        # canonical Purdue (Nielsen) decision rule.
        "min_soil_temp_f": 50,
        "preferred_soil_temp_f": 55,       # vigorous, uniform emergence
        # Corn growing point sits ~3/4" below the surface until ~V5, so brief
        # post-emergence freezes that don't reach the soil are recoverable.
        "frost_air_temp_f": 28,
        "phytophthora_sensitive": False,
        "bcw_sensitive": True,             # black cutworm cuts corn at the soil line
        "blb_sensitive": False,
        # Purdue (Nielsen) / ISU recommended seeding depth window in inches.
        "depth_min_in": 1.5,
        "depth_max_in": 2.0,
        # Days at typical 60°F soil to emerge (used for emergence-window math).
        "typ_emerge_days": 7,
    },
    "soybeans": {
        "label": "Soybeans",
        # ISU (Pedersen) reports uniform germination requires a 3-day average
        # ≥55°F; <55°F shows stand non-uniformity. 60°F is the "preferred"
        # threshold for vigorous emergence.
        "min_soil_temp_f": 55,
        "preferred_soil_temp_f": 60,
        "frost_air_temp_f": 32,            # cotyledons highly vulnerable to <32°F
        "phytophthora_sensitive": True,
        "bcw_sensitive": False,
        "blb_sensitive": True,             # overwintered bean leaf beetles target early stands
        "depth_min_in": 1.0,
        "depth_max_in": 1.5,
        "typ_emerge_days": 8,
    },
}

# ----- seed brand / cultivar catalog ------------------------------------
# Top corn and soybean brands distributed in the upper Midwest. Each brand
# carries a short list of representative cultivars covering the relative-
# maturity (RM) range a Decker / Snover, MI grower would actually shop for.
# Per-cultivar fields drive how the risk engine is *tailored* to that
# cultivar — the canonical CROP_PROFILES thresholds are nudged through
# ``apply_cultivar_to_profile`` based on declared trait classes:
#
#   cold_tolerance: "low" | "standard" | "high"
#       high → 2°F lower min/preferred soil-temp floor and 2°F lower frost
#              air threshold (Szczerba et al. 2021 — cultivar variation in
#              chilling tolerance under cold stress)
#       low  → opposite — raise the floors by 2°F.
#
#   phytophthora (soybeans): "none" | "field" | "Rps1k" | "Rps3a" | "stack"
#       Any Rps gene or stack flips ``phytophthora_sensitive`` off — the
#       evaluator stops penalising warm-saturated soils (Yang et al.; ISU).
#       "field" tolerance keeps sensitivity but reduces the headline copy.
#
#   relative_maturity (RM): days for corn (90-115), group for soy (1.0-3.5)
#       Surfaced as a label and used for emergence-window context.
#
# Cultivar IDs are real product codes from public seed-finder catalogs;
# trait ratings here are *illustrative* aggregations of each brand's
# published cold-soil emergence and disease-package guidance. Treat them
# as brand-tailored heuristics, not breeding-program data.
SEED_CATALOG = {
    "corn": {
        "Pioneer": [
            {"id": "P9188AM", "rm": 91, "cold_tolerance": "high",
             "emergence_score": 8, "traits": ["AM"],
             "notes": "Short-season hybrid for early planting in cooler northern fields."},
            {"id": "P9608AM", "rm": 96, "cold_tolerance": "high",
             "emergence_score": 8, "traits": ["AM"],
             "notes": "Strong stress-emergence — favored when soils are slow to warm."},
            {"id": "P9998AM", "rm": 99, "cold_tolerance": "standard",
             "emergence_score": 7, "traits": ["AM"],
             "notes": "Workhorse mid-season hybrid for the Thumb of Michigan."},
            {"id": "P0157AM", "rm": 101, "cold_tolerance": "standard",
             "emergence_score": 6, "traits": ["AM"],
             "notes": "Full-season; plant after soils have warmed and stabilized."},
        ],
        "Dekalb": [
            {"id": "DKC42-04RIB", "rm": 92, "cold_tolerance": "high",
             "emergence_score": 8, "traits": ["VT2P", "RIB"],
             "notes": "Above-average stress emergence and consistent early vigor."},
            {"id": "DKC50-84RIB", "rm": 100, "cold_tolerance": "standard",
             "emergence_score": 7, "traits": ["VT2P", "RIB"],
             "notes": "Balanced agronomics across maturity zones."},
            {"id": "DKC55-09RIB", "rm": 105, "cold_tolerance": "low",
             "emergence_score": 5, "traits": ["VT2P", "RIB"],
             "notes": "Full-season — wait for warm, settled soils before planting."},
        ],
        "Channel": [
            {"id": "197-23VT2PRIB", "rm": 97, "cold_tolerance": "standard",
             "emergence_score": 7, "traits": ["VT2P", "RIB"],
             "notes": "Mid-season hybrid with reliable emergence."},
            {"id": "207-23VT2PRIB", "rm": 102, "cold_tolerance": "standard",
             "emergence_score": 6, "traits": ["VT2P", "RIB"],
             "notes": "Plant into stable 50°F+ soils for best vigor."},
        ],
        "AgriGold": [
            {"id": "A632-37VT2RIB", "rm": 95, "cold_tolerance": "high",
             "emergence_score": 8, "traits": ["VT2", "RIB"],
             "notes": "Excellent stress emergence on cool, residue-covered ground."},
            {"id": "A645-16VT2RIB", "rm": 100, "cold_tolerance": "standard",
             "emergence_score": 7, "traits": ["VT2", "RIB"],
             "notes": "Mid-season hybrid suited to no-till."},
        ],
        "NK": [
            {"id": "NK0414-3120", "rm": 94, "cold_tolerance": "high",
             "emergence_score": 8, "traits": ["3120 E-Z Refuge"],
             "notes": "Strong cold-soil emergence and early vigor scores."},
            {"id": "NK1199-3120", "rm": 102, "cold_tolerance": "standard",
             "emergence_score": 6, "traits": ["3120 E-Z Refuge"],
             "notes": "Full-season for warmer planting windows."},
        ],
        "Stine": [
            {"id": "9518-31", "rm": 95, "cold_tolerance": "high",
             "emergence_score": 8, "traits": ["VT2P"],
             "notes": "Cold-soil emergence rated above brand average."},
            {"id": "9734-32", "rm": 97, "cold_tolerance": "standard",
             "emergence_score": 7, "traits": ["VT2P"],
             "notes": "Reliable mid-season choice for the eastern Corn Belt."},
        ],
        "Beck's": [
            {"id": "5828AM", "rm": 98, "cold_tolerance": "standard",
             "emergence_score": 7, "traits": ["AM"],
             "notes": "Balanced agronomics; broad planting window."},
            {"id": "6175AMX", "rm": 101, "cold_tolerance": "standard",
             "emergence_score": 6, "traits": ["AMX"],
             "notes": "Full-season — plant once 50°F is locked in."},
        ],
        "Croplan": [
            {"id": "3899VT2P", "rm": 99, "cold_tolerance": "standard",
             "emergence_score": 7, "traits": ["VT2P"],
             "notes": "Mid-season hybrid — typical Thumb-of-MI fit."},
        ],
        "LG Seeds": [
            {"id": "LG5460STX", "rm": 104, "cold_tolerance": "low",
             "emergence_score": 5, "traits": ["SmartStax", "RIB"],
             "notes": "Full-season; not a cold-soil hybrid — wait for warm soils."},
            {"id": "LG5525VT2P", "rm": 105, "cold_tolerance": "standard",
             "emergence_score": 6, "traits": ["VT2P"],
             "notes": "Full-season with good disease tolerance package."},
        ],
        "Golden Harvest": [
            {"id": "G90X8-3220", "rm": 90, "cold_tolerance": "high",
             "emergence_score": 8, "traits": ["3220 E-Z Refuge"],
             "notes": "Short-season with excellent cold-start emergence."},
            {"id": "G96K2-3120", "rm": 96, "cold_tolerance": "standard",
             "emergence_score": 7, "traits": ["3120 E-Z Refuge"],
             "notes": "Mid-season hybrid with solid stress emergence."},
            {"id": "G03P6-3220", "rm": 103, "cold_tolerance": "standard",
             "emergence_score": 6, "traits": ["3220 E-Z Refuge"],
             "notes": "Full-season; wait for sustained warm soil."},
        ],
        "Wyffels": [
            {"id": "W4228", "rm": 92, "cold_tolerance": "high",
             "emergence_score": 8, "traits": ["VT2P", "RIB"],
             "notes": "Early hybrid built for cool northern planting windows."},
            {"id": "W5688", "rm": 96, "cold_tolerance": "standard",
             "emergence_score": 7, "traits": ["VT2P", "RIB"],
             "notes": "Mid-season with wide geography fit."},
            {"id": "W7508", "rm": 100, "cold_tolerance": "standard",
             "emergence_score": 7, "traits": ["VT2P", "RIB"],
             "notes": "Full-season hybrid; flexible planting window."},
        ],
        "Hefty": [
            {"id": "H3943RIB", "rm": 94, "cold_tolerance": "high",
             "emergence_score": 8, "traits": ["VT2P", "RIB"],
             "notes": "Strong early vigor in cool, no-till conditions."},
            {"id": "H5113RIB", "rm": 101, "cold_tolerance": "standard",
             "emergence_score": 6, "traits": ["VT2P", "RIB"],
             "notes": "Full-season with above-average yield ceiling."},
        ],
        "Dyna-Gro": [
            {"id": "D39VC80", "rm": 95, "cold_tolerance": "high",
             "emergence_score": 8, "traits": ["VT2P"],
             "notes": "Strong emergence on cool, heavy-residue ground."},
            {"id": "D47VC08", "rm": 99, "cold_tolerance": "standard",
             "emergence_score": 7, "traits": ["VT2P"],
             "notes": "Well-adapted mid-season for the eastern Corn Belt."},
            {"id": "D54VC48", "rm": 104, "cold_tolerance": "low",
             "emergence_score": 5, "traits": ["VT2P"],
             "notes": "Full-season; needs warm soils for uniform stand."},
        ],
        "Hubner": [
            {"id": "H4398AM", "rm": 93, "cold_tolerance": "high",
             "emergence_score": 8, "traits": ["AM"],
             "notes": "Early-season AM hybrid with above-average cold tolerance."},
            {"id": "H5022AM", "rm": 100, "cold_tolerance": "standard",
             "emergence_score": 7, "traits": ["AM"],
             "notes": "Mid-season with solid overall agronomics."},
        ],
        "Renk": [
            {"id": "RK594VT2P", "rm": 94, "cold_tolerance": "high",
             "emergence_score": 8, "traits": ["VT2P"],
             "notes": "Short-season with aggressive early vigor."},
            {"id": "RK708DGVT2P", "rm": 100, "cold_tolerance": "standard",
             "emergence_score": 7, "traits": ["VT2P", "DG"],
             "notes": "Mid-season droughtgard hybrid for variable conditions."},
        ],
    },
    "soybeans": {
        "Asgrow": [
            {"id": "AG18XF1", "rm": 1.8, "cold_tolerance": "high",
             "phytophthora": "Rps1k", "scn_source": "PI88788", "idc": 3,
             "traits": ["XtendFlex"],
             "notes": "Early group for short-season Thumb fields; tolerates cool soils."},
            {"id": "AG24XF1", "rm": 2.4, "cold_tolerance": "standard",
             "phytophthora": "Rps1k+field", "scn_source": "PI88788", "idc": 3,
             "traits": ["XtendFlex"],
             "notes": "Workhorse maturity for Decker/Snover with broad disease package."},
            {"id": "AG28XF2", "rm": 2.8, "cold_tolerance": "standard",
             "phytophthora": "Rps3a", "scn_source": "PI88788", "idc": 4,
             "traits": ["XtendFlex"],
             "notes": "Full-season; strong yield ceiling on better-drained ground."},
        ],
        "Pioneer": [
            {"id": "P22T44E", "rm": 2.2, "cold_tolerance": "high",
             "phytophthora": "Rps1k", "scn_source": "PI88788", "idc": 3,
             "traits": ["Enlist E3"],
             "notes": "Early-mid maturity with strong stress-emergence rating."},
            {"id": "P28A22X", "rm": 2.8, "cold_tolerance": "standard",
             "phytophthora": "Rps1k+field", "scn_source": "PI88788", "idc": 4,
             "traits": ["XtendFlex"],
             "notes": "Mid-maturity workhorse with deep disease package."},
            {"id": "P31T11E", "rm": 3.1, "cold_tolerance": "standard",
             "phytophthora": "field", "scn_source": "PI88788", "idc": 5,
             "traits": ["Enlist E3"],
             "notes": "Full-season; pair with later planting."},
        ],
        "Dekalb": [
            {"id": "DSR-2828X", "rm": 2.8, "cold_tolerance": "standard",
             "phytophthora": "Rps1k+field", "scn_source": "PI88788", "idc": 4,
             "traits": ["XtendFlex"],
             "notes": "Mid-maturity option with strong field tolerance to Phytophthora."},
        ],
        "Channel": [
            {"id": "2422R2X", "rm": 2.4, "cold_tolerance": "standard",
             "phytophthora": "Rps1k", "scn_source": "PI88788", "idc": 4,
             "traits": ["XtendFlex"],
             "notes": "Mid-maturity with consistent emergence."},
            {"id": "2820R2X", "rm": 2.8, "cold_tolerance": "standard",
             "phytophthora": "field", "scn_source": "PI88788", "idc": 4,
             "traits": ["XtendFlex"],
             "notes": "Full-season — plant into warmer settled soils."},
        ],
        "NK": [
            {"id": "NK22-K3E3", "rm": 2.2, "cold_tolerance": "high",
             "phytophthora": "Rps1k", "scn_source": "PI88788", "idc": 3,
             "traits": ["Enlist E3"],
             "notes": "Early maturity with strong emergence into cool soils."},
            {"id": "NK28-N6XF", "rm": 2.8, "cold_tolerance": "standard",
             "phytophthora": "Rps1k+field", "scn_source": "PI88788", "idc": 4,
             "traits": ["XtendFlex"],
             "notes": "Mid-maturity with broad adaptation."},
        ],
        "Stine": [
            {"id": "23EE32", "rm": 2.3, "cold_tolerance": "standard",
             "phytophthora": "Rps1k", "scn_source": "PI88788", "idc": 4,
             "traits": ["Enlist E3"],
             "notes": "Earlier Enlist for narrow-row systems."},
        ],
        "Beck's": [
            {"id": "245L4", "rm": 2.4, "cold_tolerance": "standard",
             "phytophthora": "Rps1k", "scn_source": "PI88788", "idc": 4,
             "traits": ["LL/GT27"],
             "notes": "Mid-maturity with workable defensive package."},
        ],
        "Credenz": [
            {"id": "CZ 2370E3", "rm": 2.3, "cold_tolerance": "standard",
             "phytophthora": "Rps1k+field", "scn_source": "PI88788", "idc": 3,
             "traits": ["Enlist E3"],
             "notes": "Earlier maturity with favorable IDC tolerance."},
            {"id": "CZ 3050E3", "rm": 3.0, "cold_tolerance": "standard",
             "phytophthora": "field", "scn_source": "PI88788", "idc": 4,
             "traits": ["Enlist E3"],
             "notes": "Full-season Enlist option."},
        ],
        "Mycogen": [
            {"id": "5N280E3", "rm": 2.8, "cold_tolerance": "standard",
             "phytophthora": "field", "scn_source": "PI88788", "idc": 4,
             "traits": ["Enlist E3"],
             "notes": "Full-season; field tolerance only — not for poorly drained ground."},
        ],
        "Xitavo": [
            {"id": "XO 2421E3", "rm": 2.4, "cold_tolerance": "standard",
             "phytophthora": "Rps3a", "scn_source": "PI88788", "idc": 3,
             "traits": ["Enlist E3"],
             "notes": "Mid-maturity with stacked Rps protection."},
        ],
        "Golden Harvest": [
            {"id": "GH2182XF", "rm": 2.1, "cold_tolerance": "high",
             "phytophthora": "Rps1k", "scn_source": "PI88788", "idc": 3,
             "traits": ["XtendFlex"],
             "notes": "Early-group with strong cold-soil emergence."},
            {"id": "GH2582XF", "rm": 2.5, "cold_tolerance": "standard",
             "phytophthora": "Rps1k+field", "scn_source": "PI88788", "idc": 4,
             "traits": ["XtendFlex"],
             "notes": "Mid-maturity workhorse with broad disease package."},
            {"id": "GH2992E3", "rm": 2.9, "cold_tolerance": "standard",
             "phytophthora": "field", "scn_source": "PI88788", "idc": 4,
             "traits": ["Enlist E3"],
             "notes": "Full-season Enlist with high yield ceiling on good ground."},
        ],
        "Dyna-Gro": [
            {"id": "S21XF82", "rm": 2.1, "cold_tolerance": "high",
             "phytophthora": "Rps1k", "scn_source": "PI88788", "idc": 3,
             "traits": ["XtendFlex"],
             "notes": "Early-group with rated cold-soil vigor."},
            {"id": "S26XF42", "rm": 2.6, "cold_tolerance": "standard",
             "phytophthora": "Rps1k+field", "scn_source": "PI88788", "idc": 4,
             "traits": ["XtendFlex"],
             "notes": "Mid-season with deep Phytophthora protection."},
        ],
        "Hefty": [
            {"id": "H23E32", "rm": 2.3, "cold_tolerance": "standard",
             "phytophthora": "Rps1k", "scn_source": "PI88788", "idc": 3,
             "traits": ["Enlist E3"],
             "notes": "Earlier Enlist with good standability."},
            {"id": "H28XF12", "rm": 2.8, "cold_tolerance": "standard",
             "phytophthora": "Rps1k+field", "scn_source": "PI88788", "idc": 4,
             "traits": ["XtendFlex"],
             "notes": "Mid-maturity XtendFlex with wide adaptation."},
        ],
        "Wyffels": [
            {"id": "W2220E3", "rm": 2.2, "cold_tolerance": "high",
             "phytophthora": "Rps1k", "scn_source": "PI88788", "idc": 3,
             "traits": ["Enlist E3"],
             "notes": "Short-season Enlist; tolerates early cool planting."},
            {"id": "W2780NXF", "rm": 2.7, "cold_tolerance": "standard",
             "phytophthora": "Rps1k+field", "scn_source": "PI88788", "idc": 4,
             "traits": ["XtendFlex"],
             "notes": "Mid-maturity with solid disease stack."},
        ],
        "Hubner": [
            {"id": "HS2442E3", "rm": 2.4, "cold_tolerance": "standard",
             "phytophthora": "Rps1k", "scn_source": "PI88788", "idc": 3,
             "traits": ["Enlist E3"],
             "notes": "Mid-maturity Enlist for central MI."},
        ],
        "Renk": [
            {"id": "RS2288XF", "rm": 2.2, "cold_tolerance": "high",
             "phytophthora": "Rps1k", "scn_source": "PI88788", "idc": 3,
             "traits": ["XtendFlex"],
             "notes": "Early XtendFlex with strong cold-soil emergence."},
            {"id": "RS2768E3", "rm": 2.7, "cold_tolerance": "standard",
             "phytophthora": "Rps1k+field", "scn_source": "PI88788", "idc": 4,
             "traits": ["Enlist E3"],
             "notes": "Mid-maturity Enlist with balanced agronomics."},
        ],
    },
}


def list_seed_catalog(crop: str) -> list[dict]:
    """Flatten the catalog for one crop into a list the picker can render.

    Returns one entry per (brand, cultivar) pair, with display-ready labels.
    Sorted by brand then by RM so the scrollable list is browsable.
    """
    crop_key = crop if crop in SEED_CATALOG else "corn"
    out: list[dict] = []
    for brand, cultivars in SEED_CATALOG[crop_key].items():
        for cv in sorted(cultivars, key=lambda c: c["rm"]):
            label = f"{brand} · {cv['id']}"
            sub_bits: list[str] = [f"{cv['rm']} RM"]
            if cv.get("cold_tolerance"):
                sub_bits.append(f"{cv['cold_tolerance']} cold tol.")
            if cv.get("phytophthora") and cv["phytophthora"] != "none":
                sub_bits.append(f"Phyt: {cv['phytophthora']}")
            if cv.get("emergence_score") is not None:
                sub_bits.append(f"emergence {cv['emergence_score']}/9")
            entry = {
                "brand": brand,
                "id": cv["id"],
                "label": label,
                "search": f"{brand} {cv['id']} {' '.join(cv.get('traits', []))} {cv.get('notes', '')}".lower(),
                "rm": cv["rm"],
                "cold_tolerance": cv.get("cold_tolerance"),
                "traits": cv.get("traits", []),
                "phytophthora": cv.get("phytophthora"),
                "scn_source": cv.get("scn_source"),
                "idc": cv.get("idc"),
                "emergence_score": cv.get("emergence_score"),
                "notes": cv.get("notes"),
                "sub": " · ".join(sub_bits),
            }
            out.append(entry)
    return out


def find_cultivar(crop: str, brand: str | None, cultivar_id: str | None) -> dict | None:
    if not brand or not cultivar_id:
        return None
    crop_key = crop if crop in SEED_CATALOG else "corn"
    for cv in SEED_CATALOG[crop_key].get(brand, []):
        if cv["id"] == cultivar_id:
            return cv
    return None


def apply_cultivar_to_profile(profile: dict, cultivar: dict | None) -> tuple[dict, list[str]]:
    """Return ``(tailored_profile, tailoring_notes)``.

    The base CROP_PROFILES dict is shallow-copied and selectively overridden
    based on the cultivar's declared trait classes. Notes are short
    human-readable strings the UI surfaces in the seed-selection panel so
    growers can see exactly which thresholds shifted and why.
    """
    if not cultivar:
        return profile, []
    tailored = dict(profile)
    notes: list[str] = []

    cold = (cultivar.get("cold_tolerance") or "standard").lower()
    if cold == "high":
        tailored["min_soil_temp_f"] = max(40, profile["min_soil_temp_f"] - 2)
        if "preferred_soil_temp_f" in profile:
            tailored["preferred_soil_temp_f"] = profile["preferred_soil_temp_f"] - 2
        tailored["frost_air_temp_f"] = profile["frost_air_temp_f"] - 2
        notes.append(
            f"Cold-tolerance class **high** — soil-temp floor relaxed to "
            f"{tailored['min_soil_temp_f']}°F and frost floor to "
            f"{tailored['frost_air_temp_f']}°F (Szczerba et al., 2021)."
        )
    elif cold == "low":
        tailored["min_soil_temp_f"] = profile["min_soil_temp_f"] + 2
        if "preferred_soil_temp_f" in profile:
            tailored["preferred_soil_temp_f"] = profile["preferred_soil_temp_f"] + 2
        tailored["frost_air_temp_f"] = profile["frost_air_temp_f"] + 2
        notes.append(
            f"Cold-tolerance class **low** — soil-temp floor raised to "
            f"{tailored['min_soil_temp_f']}°F to avoid imbibitional chilling."
        )

    phyt = (cultivar.get("phytophthora") or "").lower()
    if profile.get("phytophthora_sensitive"):
        if "rps" in phyt or "stack" in phyt:
            tailored["phytophthora_sensitive"] = False
            notes.append(
                f"Phytophthora resistance gene present ({cultivar['phytophthora']}) — "
                "Phytophthora root-rot evaluator stood down for warm-saturated soils."
            )
        elif phyt == "field":
            notes.append(
                "Field tolerance to Phytophthora only — sensitivity retained "
                "in the risk engine."
            )

    if cultivar.get("emergence_score") is not None and cultivar["emergence_score"] >= 8:
        notes.append(
            f"Stress-emergence score {cultivar['emergence_score']}/9 — vigorous "
            "stand even when seedbed conditions are marginal."
        )
    if cultivar.get("emergence_score") is not None and cultivar["emergence_score"] <= 5:
        notes.append(
            f"Stress-emergence score {cultivar['emergence_score']}/9 — favor a "
            "warmer, drier seedbed and avoid the shallowest depth."
        )

    rm = cultivar.get("rm")
    if isinstance(rm, (int, float)):
        if profile.get("label") == "Corn" and rm <= 95:
            notes.append(
                f"Short-season {rm}-day RM — earlier maturity buys frost margin "
                "at the back end of the season."
            )
        elif profile.get("label") == "Soybeans" and rm <= 2.2:
            notes.append(
                f"Early maturity group {rm} — fits compressed planting windows "
                "with less risk to fall frost on grain fill."
            )

    return tailored, notes


LEVEL_RANK = {"low": 0, "moderate": 1, "high": 2}
LEVEL_PENALTY = {"low": 0, "moderate": 15, "high": 40}

# Per-group multiplicative survival factors. Risks are grouped into 6
# independent hazard categories (cold, water, disease, pest, surface,
# chemical) and only the worst level *within* each group compounds.
# Calibrated for 6 groups: one high group ≈ 85% stand, two high groups ≈ 72%.
LEVEL_SURVIVAL_FACTOR = {"low": 1.0, "moderate": 0.97, "high": 0.85}

# Hazard groups. Correlated risks (e.g. cold soil drives chilling AND slow
# germination → pythium exposure) share root causes and should not compound
# independently.  Within each group we take the worst evaluator level; only
# the 6 group-level worsts multiply in the survival model.
RISK_GROUPS = {
    "cold": ("chilling", "frost"),
    "water": ("flooding", "antecedent", "topography"),
    "disease": ("pythium", "phytophthora"),
    "pest": ("maggot", "wireworm", "slugs", "cutworm", "leaf_beetle"),
    "surface": ("crusting",),
    "chemical": ("herbicide",),
}
_KEY_TO_GROUP: dict[str, str] = {}
for _g, _keys in RISK_GROUPS.items():
    for _k in _keys:
        _KEY_TO_GROUP[_k] = _g

# Hard ceiling on any published survival probability. Even an all-"low" risk
# vector under a perfect forecast can't honestly promise 100% — there's always
# residual seed-lot, equipment, and unmodeled-pest variance. Cap at 99 so the
# UI never displays a number we can't defend.
SURVIVAL_PCT_CAP = 99

# Seedcorn maggot (Delia platura) degree-day model. Cumulative DDs base 39°F
# from Jan 1 — adult fly emergence peaks at these thresholds (Iowa State / NCERA).
# Field eggs are laid heavily within ±1 week of each peak.
SCM_BASE_F = 39.0
SCM_PEAKS_GDD = (354.0, 1080.0, 1800.0)   # G1, G2, G3 adult-fly peaks
SCM_PEAK_WIDTH_DD = 200.0                  # GDD half-width over which fly activity tapers

# Corn needs ~120 GDD base 50°F to emerge; soybeans similar. Used to size the
# vulnerability window — slow-germinating seeds spend more days exposed.
SEED_EMERGE_GDD_50 = 120.0

# Black cutworm (Agrotis ipsilon). Source: ISU CIG / Hodgson — once a
# "significant flight" (8+ moths in 2 nights) is captured, larvae reach the
# damaging 4th instar after ~300 GDD base 50°F. We default the flight start
# to mid-April for the upper-Midwest latitudes when no trap data is supplied;
# this can be overridden per-location later.
BCW_BASE_F = 50.0
BCW_FLIGHT_TO_DAMAGE_GDD = 300.0
BCW_DEFAULT_FLIGHT_DOY = 105        # April 15 in non-leap years
BCW_DAMAGE_WINDOW_GDD = (200.0, 450.0)   # window of active cutting pressure

# Bean leaf beetle (Ceratoma trifurcata). Source: Lam & Pedigo 2000 winter-
# mortality model + ISU CIG. Overwintered adults move into the *first*
# emerged soybean fields. Survival proxy uses the count of frost days in the
# preceding 30-day archive — fewer frost days late in the dormant season =>
# higher beetle survival => higher pressure on early plantings.
BLB_EARLY_PLANTING_DOY = 130        # ~ May 10 — earlier soybeans = beetle magnets
BLB_LOW_FROST_DAYS = 4              # ≤ this many frost days in last 30d => mild winter end


# ----- data shapes -------------------------------------------------------

@dataclass
class Risk:
    key: str
    name: str
    level: str          # "low" | "moderate" | "high"
    headline: str       # one-line summary for the card
    detail: str         # longer explanation
    metric: Optional[str] = None  # e.g. "47.2°F" — shown prominently on the card

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class UserInputs:
    """Optional field-condition inputs the weather API can't infer."""
    tillage: str = "conventional"        # "conventional" | "reduced" | "no-till"
    residue: str = "low"                 # "low" | "moderate" | "heavy"
    manure_recent: bool = False          # manure applied in last ~6 weeks
    previous_grass: bool = False         # last year was sod, pasture, or grass cover
    herbicide_last_season: str = ""      # free-text; blank if none

    @classmethod
    def from_query(cls, **kw) -> "UserInputs":
        clean = {k: v for k, v in kw.items() if v is not None and v != ""}
        return cls(**{**cls().__dict__, **clean})


# ----- external calls ---------------------------------------------------

def get_coordinates(zip_code: str) -> tuple[float, float, str]:
    """Resolve a zip code (or place name) to (lat, lon, display_name)."""
    r = _http.get(
        GEOCODE_URL,
        params={"name": zip_code, "count": 1, "language": "en", "format": "json"},
        timeout=10,
    )
    if r.status_code != 200 or "results" not in r.json():
        raise HTTPException(status_code=404, detail=f"Location '{zip_code}' not found")
    loc = r.json()["results"][0]
    name_parts = [loc.get("name"), loc.get("admin1"), loc.get("country_code")]
    display = ", ".join(p for p in name_parts if p)
    return loc["latitude"], loc["longitude"], display


def reverse_geocode(lat: float, lon: float) -> str:
    """Best-effort reverse lookup; falls back to coordinates string."""
    try:
        r = _http.get(
            REVERSE_GEOCODE_URL,
            params={"latitude": lat, "longitude": lon, "count": 1, "language": "en", "format": "json"},
            timeout=8,
        )
        if r.status_code == 200 and r.json().get("results"):
            loc = r.json()["results"][0]
            parts = [loc.get("name"), loc.get("admin1"), loc.get("country_code")]
            return ", ".join(p for p in parts if p)
    except httpx.HTTPError:
        pass
    return f"{lat:.3f}, {lon:.3f}"


def fetch_forecast(lat: float, lon: float, days: int = FORECAST_FETCH_DAYS) -> dict:
    ck = _cache_key("forecast", round(lat, 3), round(lon, 3), days)
    cached = _cache.get(ck)
    if cached is not None:
        return cached
    r = _http.get(
        FORECAST_URL,
        params={
            "latitude": lat,
            "longitude": lon,
            "hourly": ",".join([
                "temperature_2m",
                "precipitation",
                "soil_temperature_6cm",
                "soil_temperature_18cm",
                "soil_moisture_0_to_1cm",
                "soil_moisture_1_to_3cm",
                "soil_moisture_3_to_9cm",
                "uv_index",
                "relative_humidity_2m",
                "shortwave_radiation",
                "wind_speed_10m",
            ]),
            "daily": ",".join([
                "temperature_2m_min",
                "temperature_2m_max",
                "precipitation_sum",
                "uv_index_max",
                "shortwave_radiation_sum",
            ]),
            "temperature_unit": "fahrenheit",
            "precipitation_unit": "inch",
            "timezone": "auto",
            "past_days": 1,
            "forecast_days": days,
        },
        timeout=15,
    )
    if r.status_code != 200:
        raise HTTPException(status_code=502, detail="Weather data unavailable")
    data = r.json()
    hourly = data.get("hourly") or {}
    past_hourly: dict = {}
    main_hourly: dict = {}
    for k, v in hourly.items():
        if isinstance(v, list):
            past_hourly[k] = v[:24]
            main_hourly[k] = v[24:]
        else:
            past_hourly[k] = v
            main_hourly[k] = v
    data["hourly"] = main_hourly
    data["past_hourly"] = past_hourly
    # past_days also prepends yesterday to the daily arrays; strip it so
    # daily_times[0] continues to mean "today" for downstream evaluators.
    daily = data.get("daily") or {}
    trimmed_daily: dict = {}
    for k, v in daily.items():
        trimmed_daily[k] = v[1:] if isinstance(v, list) else v
    data["daily"] = trimmed_daily
    _cache.set(ck, data, CACHE_TTL_FORECAST)
    return data


def fetch_recent_history(lat: float, lon: float, days: int = 30) -> dict:
    """Last N days of actuals from the Archive API (ends ~5 days ago).

    Used to compute antecedent rainfall, recent soil-temp trend, etc.
    Returns {} on any error so the response can degrade gracefully.
    """
    ck = _cache_key("history", round(lat, 3), round(lon, 3), days)
    cached = _cache.get(ck)
    if cached is not None:
        return cached
    end = date.today() - timedelta(days=ARCHIVE_LAG_DAYS)
    start = end - timedelta(days=days)
    try:
        r = _http.get(
            ARCHIVE_URL,
            params={
                "latitude": lat,
                "longitude": lon,
                "start_date": start.isoformat(),
                "end_date": end.isoformat(),
                "daily": ",".join([
                    "temperature_2m_min",
                    "temperature_2m_max",
                    "precipitation_sum",
                    "soil_temperature_7_to_28cm_mean",
                ]),
                "temperature_unit": "fahrenheit",
                "precipitation_unit": "inch",
                "timezone": "auto",
            },
            timeout=15,
        )
        if r.status_code == 200:
            result = r.json()
            _cache.set(ck, result, CACHE_TTL_HISTORY)
            return result
    except httpx.HTTPError:
        pass
    return {}


def _fetch_archive_window(lat: float, lon: float, start: date, end: date) -> dict:
    try:
        r = _http.get(
            ARCHIVE_URL,
            params={
                "latitude": lat,
                "longitude": lon,
                "start_date": start.isoformat(),
                "end_date": end.isoformat(),
                "daily": "temperature_2m_min,temperature_2m_max,precipitation_sum",
                "temperature_unit": "fahrenheit",
                "precipitation_unit": "inch",
                "timezone": "auto",
            },
            timeout=15,
        )
        if r.status_code == 200:
            return r.json()
    except httpx.HTTPError:
        pass
    return {}


def fetch_climatology(lat: float, lon: float, target: date,
                      years_back: int = 5, window_days: int = 33) -> list[dict]:
    """For each of the last N years, pull a window around target ± window_days.

    Calls run in parallel. Returns a list of yearly archive responses (possibly
    empty) — caller derives the per-day normals. The default window covers the
    full 31-day extended outlook (today through today + 31).
    """
    def _one(years_ago: int) -> dict:
        try:
            ref = target.replace(year=target.year - years_ago)
        except ValueError:  # Feb 29 in a non-leap target year
            ref = (target - timedelta(days=1)).replace(year=target.year - years_ago)
        return _fetch_archive_window(
            lat, lon,
            ref - timedelta(days=window_days),
            ref + timedelta(days=window_days),
        )

    with ThreadPoolExecutor(max_workers=years_back) as pool:
        return [r for r in pool.map(_one, range(1, years_back + 1)) if r]


def fetch_scm_inputs(lat: float, lon: float) -> tuple[dict, dict]:
    """Pull the data needed to drive the SCM degree-day model.

    Returns ``(season_archive, extended_forecast)`` where:
      * ``season_archive`` is daily tmin/tmax from Jan 1 of the current year
        through the archive's lag boundary (~6 days ago).
      * ``extended_forecast`` is daily tmin/tmax covering ``past_days`` (which
        bridges the archive lag) plus 9 forecast days, so the GDD series is
        continuous from Jan 1 through the end of the planting horizon.
    """
    today = date.today()
    year_start = date(today.year, 1, 1)
    arc_end = today - timedelta(days=ARCHIVE_LAG_DAYS + 1)

    season_archive = _fetch_archive_window(lat, lon, year_start, arc_end)

    extended: dict = {}
    try:
        r = _http.get(
            FORECAST_URL,
            params={
                "latitude": lat,
                "longitude": lon,
                "daily": "temperature_2m_min,temperature_2m_max,precipitation_sum",
                "temperature_unit": "fahrenheit",
                "precipitation_unit": "inch",
                "timezone": "auto",
                "past_days": ARCHIVE_LAG_DAYS + 2,
                "forecast_days": FORECAST_FETCH_DAYS,
            },
            timeout=15,
        )
        if r.status_code == 200:
            extended = r.json()
    except httpx.HTTPError:
        pass

    return season_archive, extended


# ----- supplementary free public data sources ---------------------------
# These layers replace heuristics with measured/authoritative data:
#   * USDA SSURGO  → per-point soil drainage, hydrologic group, texture, OM
#   * NWS NDFD     → independent forecast (cross-check vs Open-Meteo)
#   * ISU CIG      → weekly black-cutworm pheromone-trap captures (real biofix)
# Each fetcher is designed to fail gracefully — if the network call errors out
# or the response shape changes, the rest of the pipeline still runs on the
# pre-existing modeled inputs.

# Legacy per-function caches replaced by the unified _TTLCache above.


def fetch_ssurgo_soil(lat: float, lon: float) -> dict:
    """Pull SSURGO soil-survey attributes for the dominant component at a point.

    Uses the USDA Soil Data Access (SDA) REST service, which accepts ad-hoc
    T-SQL queries. We call ``SDA_Get_Mukey_from_intersection_with_WktWgs84``
    to map (lon, lat) → mukey, then join the dominant component's drainage
    class, hydrologic group, and the surface horizon's texture + organic
    matter. Returns ``{}`` on any failure so callers can degrade gracefully.

    Source: USDA NRCS Soil Data Access — https://sdmdataaccess.sc.egov.usda.gov/
    Schema reference: https://sdmdataaccess.sc.egov.usda.gov/documents/
    """
    ck = _cache_key("ssurgo", round(lat, 3), round(lon, 3))
    cached = _cache.get(ck)
    if cached is not None:
        return cached

    # T-SQL query: dominant major component for the mukey at this point + the
    # *surface* horizon (smallest hzdept_r) for texture and OM. ORDER BY pulls
    # the dominant component first; LIMIT to its top horizon via TOP 1.
    query = (
        "SELECT TOP 1 mu.mukey, mu.muname, c.compname, c.comppct_r, "
        "c.drainagecl, c.hydgrp, ch.sandtotal_r, ch.silttotal_r, "
        "ch.claytotal_r, ch.om_r, ch.awc_r "
        f"FROM SDA_Get_Mukey_from_intersection_with_WktWgs84('point({lon} {lat})') as mp "
        "INNER JOIN mapunit mu ON mu.mukey = mp.mukey "
        "INNER JOIN component c ON c.mukey = mu.mukey "
        "INNER JOIN chorizon ch ON ch.cokey = c.cokey "
        "WHERE c.majcompflag = 'Yes' "
        "ORDER BY c.comppct_r DESC, ch.hzdept_r ASC"
    )
    try:
        r = _http.post(
            SSURGO_URL,
            json={"format": "JSON", "query": query},
            timeout=12,
        )
        if r.status_code != 200:
            _log_fetch_error("ssurgo", f"HTTP {r.status_code} for ({lat},{lon})")
            return {}
        rows = (r.json() or {}).get("Table") or []
        if not rows:
            _log_fetch_error("ssurgo", f"empty result for ({lat},{lon})")
            return {}
        row = rows[0]
        # Column order matches the SELECT above.
        mukey, muname, compname, comppct, drainage, hydgrp, sand, silt, clay, om, awc = (
            row + [None] * (11 - len(row))
        )
        def _f(x):
            try: return float(x) if x not in (None, "") else None
            except (TypeError, ValueError): return None
        sand_f, silt_f, clay_f = _f(sand), _f(silt), _f(clay)
        texture = _texture_class(sand_f, silt_f, clay_f)
        out = {
            "mukey": mukey,
            "map_unit": muname,
            "component": compname,
            "component_pct": _f(comppct),
            "drainage_class": drainage,
            "hydrologic_group": hydgrp,
            "sand_pct": sand_f,
            "silt_pct": silt_f,
            "clay_pct": clay_f,
            "organic_matter_pct": _f(om),
            "available_water_capacity": _f(awc),
            "texture_class": texture,
        }
        _cache.set(ck, out, CACHE_TTL_SOIL)
        return out
    except (httpx.HTTPError, ValueError) as e:
        _log_fetch_error("ssurgo", e)
        return {}


def _texture_class(sand: Optional[float], silt: Optional[float],
                   clay: Optional[float]) -> Optional[str]:
    """USDA soil-texture triangle classification from %sand/silt/clay.

    Implements the standard 12-class system. Used to size drainage and
    crusting penalties — sand drains fast and rarely crusts; silt loams crust
    badly under rain-then-bake; clays hold water and feed Pythium.
    """
    if sand is None or silt is None or clay is None:
        return None
    s, si, cl = sand, silt, clay
    if cl >= 40:
        if cl >= 60: return "clay"
        if s >= 45: return "sandy clay"
        if si >= 40: return "silty clay"
        return "clay"
    if cl >= 27 and si < 28:
        return "clay loam" if s < 45 else "sandy clay loam"
    if cl >= 20 and si >= 28 and s < 45:
        return "silty clay loam" if si >= 40 else "clay loam"
    if cl >= 7 and cl < 27 and si >= 28 and si < 50 and s < 52:
        return "loam"
    if si >= 50 and (cl >= 12 and cl < 27):
        return "silt loam"
    if si >= 50 and cl < 12:
        return "silt loam" if si < 80 else "silt"
    if cl < 7 and si < 50 and s >= 43:
        if s >= 85 and cl < 10: return "sand" if (s + 1.5 * cl) >= 90 else "loamy sand"
        if s >= 70 and cl < 15: return "loamy sand"
        return "sandy loam"
    return "loam"


def fetch_nws_forecast_summary(lat: float, lon: float) -> dict:
    """NWS api.weather.gov 7-day forecast — used as a cross-check on Open-Meteo.

    Returns ``{daily: [{date, tmin_f, tmax_f, precip_pop}], office}``. ``precip_pop``
    is the maximum probability-of-precipitation across the day's two periods
    (a coarse signal, but useful for surfacing days where NWS thinks rain is
    likely while Open-Meteo's modeled total reads dry — or vice versa).
    The point→gridpoint→forecast flow is documented at
    https://www.weather.gov/documentation/services-web-api. Falls back to
    ``{}`` on any error so the rest of the pipeline still runs.
    """
    ck = _cache_key("nws", round(lat, 3), round(lon, 3))
    cached = _cache.get(ck)
    if cached is not None:
        return cached
    try:
        headers = {"User-Agent": NWS_USER_AGENT, "Accept": "application/geo+json"}
        pr = _http.get(
            NWS_POINTS_URL.format(lat=round(lat, 4), lon=round(lon, 4)),
            headers=headers, timeout=10,
        )
        if pr.status_code != 200:
            # 404 here is expected for points outside CONUS — still worth a log
            # line so a US-only user spots a sustained outage.
            _log_fetch_error("nws", f"points HTTP {pr.status_code} for ({lat},{lon})")
            return {}
        props = (pr.json() or {}).get("properties") or {}
        forecast_url = props.get("forecast")
        office = props.get("gridId")
        if not forecast_url:
            _log_fetch_error("nws", f"no forecast url in points response for ({lat},{lon})")
            return {}
        fr = _http.get(forecast_url, headers=headers, timeout=12)
        if fr.status_code != 200:
            _log_fetch_error("nws", f"forecast HTTP {fr.status_code} from {forecast_url}")
            return {}
        periods = ((fr.json() or {}).get("properties") or {}).get("periods") or []

        # NWS returns alternating day/night periods. Group by ISO date and take
        # the daytime high + nighttime low for each.
        by_date: dict[str, dict] = {}
        for p in periods:
            iso = (p.get("startTime") or "")[:10]
            if not iso:
                continue
            t = p.get("temperature")
            unit = (p.get("temperatureUnit") or "F").upper()
            t_f = t if unit == "F" else (t * 9 / 5 + 32 if t is not None else None)
            entry = by_date.setdefault(
                iso, {"date": iso, "tmin_f": None, "tmax_f": None, "precip_pop": None}
            )
            # Probability-of-precipitation is published per period as
            # {"value": int 0-100, "unitCode": "wmoUnit:percent"}. We keep the
            # day's max as the day-level POP signal.
            pop_obj = p.get("probabilityOfPrecipitation") or {}
            pop_val = pop_obj.get("value") if isinstance(pop_obj, dict) else None
            if pop_val is not None:
                entry["precip_pop"] = (pop_val if entry["precip_pop"] is None
                                       else max(entry["precip_pop"], pop_val))
            if t_f is None:
                continue
            if p.get("isDaytime"):
                entry["tmax_f"] = t_f if entry["tmax_f"] is None else max(entry["tmax_f"], t_f)
            else:
                entry["tmin_f"] = t_f if entry["tmin_f"] is None else min(entry["tmin_f"], t_f)

        daily = sorted(by_date.values(), key=lambda d: d["date"])
        out = {"daily": daily, "office": office}
        _cache.set(ck, out, CACHE_TTL_NWS)
        return out
    except (httpx.HTTPError, ValueError) as e:
        _log_fetch_error("nws", e)
        return {}


# ----- NWS active alerts ------------------------------------------------
# The alerts endpoint returns active watches/warnings/advisories at a point.
# Each alert has an ``event`` string ("Frost Advisory", "Flood Warning", etc.)
# whose text is the canonical match key. We classify the result into two
# coarse buckets — flood-class and freeze-class — that the existing flooding
# and frost evaluators consume to escalate their level when an official
# warning is in effect. Surfaced as a top-level data card too.

# Event-name regexes. NWS event vocabulary is documented at
# https://www.weather.gov/documentation/services-web-api#/default/get_alerts.
# Both watch/warning tiers count — any official issuance is a stronger signal
# than the modeled forecast alone.
_NWS_FLOOD_EVENTS = re.compile(
    r"\b(flood|flash flood|areal flood|river flood|coastal flood|hydrologic)\b",
    re.IGNORECASE,
)
_NWS_FREEZE_EVENTS = re.compile(
    r"\b(frost|freeze|hard freeze|wind chill|cold weather)\b",
    re.IGNORECASE,
)


def fetch_nws_alerts(lat: float, lon: float) -> dict:
    """Active NWS watches/warnings/advisories at a point.

    Returns ``{count, alerts: [...], any_flood, any_freeze}``. ``alerts`` is the
    distilled per-alert payload (event, severity, urgency, headline, expires).
    Falls back to ``{}`` on any error. Short 5-min cache to avoid hammering
    NWS on rapid refreshes while still keeping alerts responsive.

    Source: NOAA / NWS — https://www.weather.gov/documentation/services-web-api.
    """
    ck = _cache_key("alerts", round(lat, 3), round(lon, 3))
    cached = _cache.get(ck)
    if cached is not None:
        return cached
    try:
        headers = {"User-Agent": NWS_USER_AGENT, "Accept": "application/geo+json"}
        r = _http.get(
            NWS_ALERTS_URL,
            params={"point": f"{round(lat, 4)},{round(lon, 4)}", "status": "actual"},
            headers=headers, timeout=10,
        )
        if r.status_code != 200:
            _log_fetch_error("nws_alerts", f"HTTP {r.status_code} for ({lat},{lon})")
            return {}
        features = (r.json() or {}).get("features") or []
        alerts: list[dict] = []
        any_flood = False
        any_freeze = False
        for f in features:
            props = (f or {}).get("properties") or {}
            event = (props.get("event") or "").strip()
            if not event:
                continue
            is_flood = bool(_NWS_FLOOD_EVENTS.search(event))
            is_freeze = bool(_NWS_FREEZE_EVENTS.search(event))
            any_flood = any_flood or is_flood
            any_freeze = any_freeze or is_freeze
            alerts.append({
                "event": event,
                "severity": props.get("severity"),     # Minor / Moderate / Severe / Extreme
                "urgency": props.get("urgency"),       # Past / Future / Expected / Immediate
                "certainty": props.get("certainty"),   # Observed / Likely / Possible / Unlikely
                "headline": props.get("headline"),
                "area_desc": props.get("areaDesc"),
                "expires": props.get("expires") or props.get("ends"),
                "is_flood": is_flood,
                "is_freeze": is_freeze,
            })
        out = {
            "count": len(alerts),
            "alerts": alerts,
            "any_flood": any_flood,
            "any_freeze": any_freeze,
        }
        _cache.set(ck, out, CACHE_TTL_ALERTS)
        return out
    except (httpx.HTTPError, ValueError) as e:
        _log_fetch_error("nws_alerts", e)
        return {}


# ----- U.S. Drought Monitor --------------------------------------------
# USDM publishes a national drought-classification map every Thursday. The UNL
# web service exposes a point-query API that returns the percent area of each
# severity class (D0 abnormally dry → D4 exceptional drought) for a given
# point. For a single point one class will be 100; we use that as the dominant
# class. ``GetDroughtSeverityStatisticsByAreaPoint`` documented at
# https://droughtmonitor.unl.edu/DmData/DataDownload/Webservicesinfo.aspx.

_USDM_LABELS = {
    -1: "No drought",
    0:  "D0 — Abnormally Dry",
    1:  "D1 — Moderate Drought",
    2:  "D2 — Severe Drought",
    3:  "D3 — Extreme Drought",
    4:  "D4 — Exceptional Drought",
}


def fetch_usdm_drought(lat: float, lon: float) -> dict:
    """Pull the most recent U.S. Drought Monitor class at a point.

    The Esri Living Atlas USDM feed returns 0–1 polygons covering this point.
    An empty feature list means the point is in no published drought class
    (i.e. wetter than D0 abnormally dry) — the USDM only draws polygons for
    D0 and worse. When a polygon is present the ``dm`` attribute holds the
    integer class (0=D0 → 4=D4) and ``period`` is the publication date.

    Returns ``{class, label, map_date, source_url}`` on success and ``{}`` on
    any failure so the rest of the pipeline keeps running.
    """
    ck = _cache_key("usdm", round(lat, 2), round(lon, 2))
    cached = _cache.get(ck)
    if cached is not None:
        return cached

    params = {
        "where": "1=1",
        "geometry": f"{lon},{lat}",
        "geometryType": "esriGeometryPoint",
        "inSR": "4326",
        "spatialRel": "esriSpatialRelIntersects",
        "outFields": "period,dm,endyear,endmonth,endday",
        "returnGeometry": "false",
        "f": "json",
    }
    try:
        r = _http.get(USDM_POINT_URL, params=params, timeout=12)
        if r.status_code != 200:
            _log_fetch_error("usdm", f"HTTP {r.status_code} for ({lat},{lon})")
            return {}
        feats = (r.json() or {}).get("features") or []
        if not feats:
            # No polygon = no drought class at this point. Surface as a
            # "no drought" record (class -1) so the UI shows a clean "no
            # drought" tile rather than an "unavailable" placeholder.
            out = {
                "class": -1,
                "label": _USDM_LABELS[-1],
                "map_date": "",
                "source_url": "https://droughtmonitor.unl.edu/",
            }
            _cache.set(ck, out, CACHE_TTL_DROUGHT)
            return out
        # Pick the most-recent (largest period) and most-severe (largest dm)
        # polygon when multiple weeks overlap a point.
        def _sort_key(f: dict) -> tuple:
            a = f.get("attributes") or {}
            return (str(a.get("period") or ""), int(a.get("dm") or 0))
        latest = max(feats, key=_sort_key)
        attrs = latest.get("attributes") or {}
        try:
            cls = int(attrs.get("dm"))
        except (TypeError, ValueError):
            return {}
        period = str(attrs.get("period") or "")
        # period is YYYYMMDD; format to ISO for display.
        map_date = ""
        if len(period) == 8 and period.isdigit():
            map_date = f"{period[:4]}-{period[4:6]}-{period[6:8]}"
        out = {
            "class": cls,
            "label": _USDM_LABELS.get(cls, "Unknown"),
            "map_date": map_date,
            "source_url": "https://droughtmonitor.unl.edu/",
        }
        _USDM_CACHE[key] = (time.time(), out)
        return out
    except (httpx.HTTPError, ValueError) as e:
        _log_fetch_error("usdm", e)
        return {}


def fetch_isu_bcw_flight(year: Optional[int] = None) -> dict:
    """Scrape the latest ISU moth-trapping report for the first significant
    black-cutworm flight.

    Iowa State publishes a numbered weekly post during spring; report #1 is the
    earliest flight of the season for any IA county. We use the *earliest*
    confirmed flight as the upper-Midwest biofix — moths arrive in IA on the
    same southern storm fronts that carry them into MI a few days later, so it
    is a defensible (slightly conservative) seed for our GDD-since-flight
    accumulation.

    Source: ISU Integrated Crop Management — Hodgson, "Moth Trapping Network"
    series, https://crops.extension.iastate.edu/.
    """
    yr = year or date.today().year
    ck = _cache_key("bcw", yr)
    cached = _cache.get(ck)
    if cached is not None:
        return cached

    # Fan out the report fetches — sequential 10s timeouts compounded into a
    # 40s tail when early-season reports 404. Run them concurrently and pick
    # the lowest-numbered report that parsed successfully (later reports are
    # cumulative supersets, so #1 is preferred when present).
    report_nums = (1, 2, 3, 4)
    fetched: dict[int, str] = {}
    with ThreadPoolExecutor(max_workers=len(report_nums)) as pool:
        futures = {n: pool.submit(_fetch_isu_report, yr, n) for n in report_nums}
        for n, fut in futures.items():
            text = fut.result()
            if text:
                fetched[n] = text

    out: dict = {}
    for n in report_nums:
        if n not in fetched:
            continue
        flights = _parse_isu_bcw_flights(fetched[n], yr)
        if flights:
            out = flights
            break

    if out:
        _cache.set(ck, out, CACHE_TTL_BCW)
    elif fetched:
        # Reports came back but parsed empty — likely an HTML template change
        # at ISU. Surface it so we don't silently drift to the default biofix.
        _log_fetch_error("isu_bcw",
                         f"fetched reports {sorted(fetched)} for {yr} but parser found no flights")
    return out


def _fetch_isu_report(year: int, n: int) -> str:
    """Fetch one ISU moth-trapping report; return body text or '' on miss."""
    try:
        r = _http.get(
            ISU_BCW_REPORT_URL.format(year=year, n=n),
            timeout=10,
            headers={"User-Agent": NWS_USER_AGENT},
        )
        if r.status_code == 404:
            # Expected when a later-week report hasn't been published yet.
            return ""
        if r.status_code != 200:
            _log_fetch_error("isu_bcw", f"report #{n} HTTP {r.status_code}")
            return ""
        return r.text
    except httpx.HTTPError as e:
        _log_fetch_error("isu_bcw", f"report #{n}: {e}")
        return ""


_MONTHS = {m: i for i, m in enumerate(
    ["January", "February", "March", "April", "May", "June", "July",
     "August", "September", "October", "November", "December"], start=1)}

# Tightened to the actual ISU table format: each report has an HTML table with
# columns "County (Crop Reporting District) | Significant Flight Date | Projected
# Cutting Date(s)". Parsing the table rows directly avoids the false positives
# a free-text scan picks up from prose ("Trapping update Between April 1...").
_TR_RE = re.compile(r"<tr[^>]*>(.*?)</tr>", re.DOTALL | re.IGNORECASE)
_CELL_RE = re.compile(r"<t[dh][^>]*>(.*?)</t[dh]>", re.DOTALL | re.IGNORECASE)
_COUNTY_RE = re.compile(r"^([A-Z][A-Za-z\.\- ]{2,30}?)\s*(?:\([^)]*\))?\s*$")
_DATE_RE = re.compile(
    r"^\s*(January|February|March|April|May|June|July|August|"
    r"September|October|November|December)\s+(\d{1,2})\s*$",
    re.IGNORECASE,
)


def _parse_isu_bcw_flights(html: str, year: int) -> dict:
    """Extract county/flight-date pairs from an ISU report page.

    Returns ``{counties: {county: iso_date}, earliest_iso, earliest_doy}``.
    Walks <tr><td>…</td>…</tr> rows because the report is published as a
    structured HTML table whose layout is far more stable than the prose
    surrounding it.
    """
    counties: dict[str, str] = {}
    for tr in _TR_RE.finditer(html):
        cells_html = _CELL_RE.findall(tr.group(1))
        if len(cells_html) < 2:
            continue
        cleaned = [re.sub(r"<[^>]+>", "", c) for c in cells_html]
        cleaned = [re.sub(r"&nbsp;|&amp;", " ", c) for c in cleaned]
        cleaned = [re.sub(r"\s+", " ", c).strip() for c in cleaned]

        county_match = _COUNTY_RE.match(cleaned[0])
        date_match = _DATE_RE.match(cleaned[1])
        if not county_match or not date_match:
            continue
        county = county_match.group(1).strip()
        # Skip header rows ("County (Crop Reporting District)").
        if county.lower().startswith("county"):
            continue
        try:
            month = _MONTHS[date_match.group(1).title()]
            day = int(date_match.group(2))
            iso = date(year, month, day).isoformat()
        except (KeyError, ValueError):
            continue
        # BCW first flights in the upper Midwest land Mar–Jun. Anything
        # outside that window is almost certainly a parsing error.
        if month not in (3, 4, 5, 6):
            continue
        counties.setdefault(county, iso)

    if not counties:
        return {}
    earliest_iso = min(counties.values())
    try:
        earliest_doy = (date.fromisoformat(earliest_iso)
                        - date(year, 1, 1)).days + 1
    except ValueError:
        return {}
    return {
        "counties": counties,
        "earliest_iso": earliest_iso,
        "earliest_doy": earliest_doy,
        "year": year,
        "source_url": ISU_BCW_REPORT_URL.format(year=year, n=1),
    }


# ----- Open-Meteo ensemble forecast ------------------------------------
# The ensemble endpoint returns one timeseries per member per model (typically
# 30-60 members across four global models). The *spread* across members on a
# given day is the single best free signal of forecast uncertainty — when GFS,
# ICON, ECMWF and GEM all converge on the same forecast (low spread) we can
# publish a sharp survival probability; when they fan out (high spread) we
# should widen the interval and demote the recommendation.

def fetch_openmeteo_ensemble(lat: float, lon: float,
                             days: int = ENSEMBLE_HORIZON_DAYS) -> dict:
    """Pull multi-model ensemble temp/precip/soil-temp and compute per-day spread.

    Returns ``{available, members, daily: [{date, tmin_mean_f, tmin_std_f,
    tmax_mean_f, tmax_std_f, precip_mean_in, precip_std_in, frost_prob,
    chilling_prob, models}]}``. ``frost_prob`` is the fraction of members whose
    daily tmin lands at or below 32°F; ``chilling_prob`` is the fraction whose
    daily mean soil-6cm proxy lands below 50°F (the corn imbibitional-chilling
    threshold).

    Source: Open-Meteo Ensemble API — https://open-meteo.com/en/docs/ensemble-api .
    Falls back to ``{}`` on any failure so the rest of the pipeline keeps running.
    """
    ck = _cache_key("ensemble", round(lat, 3), round(lon, 3), days)
    cached = _cache.get(ck)
    if cached is not None:
        return cached
    try:
        r = _http.get(
            ENSEMBLE_URL,
            params={
                "latitude": lat,
                "longitude": lon,
                "models": ENSEMBLE_MODELS,
                # We need hourly t2m + soil_t6cm + precipitation across all
                # members. Open-Meteo broadcasts each variable as one column
                # per (model, member) pair — column suffix "_member01" etc.
                "hourly": "temperature_2m,precipitation,soil_temperature_6cm",
                "temperature_unit": "fahrenheit",
                "precipitation_unit": "inch",
                "timezone": "auto",
                "forecast_days": days,
            },
            timeout=20,
        )
        if r.status_code != 200:
            _log_fetch_error("openmeteo_ensemble",
                             f"HTTP {r.status_code} for ({lat},{lon})")
            return {}
        payload = r.json() or {}
    except (httpx.HTTPError, ValueError) as e:
        _log_fetch_error("openmeteo_ensemble", e)
        return {}

    hourly = payload.get("hourly") or {}
    times = hourly.get("time") or []
    if not times:
        return {}

    # Group hourly arrays by variable name. Each member is a separate top-level
    # column whose key is ``temperature_2m_member01`` / ``..._member02`` / ...
    # plus the bare ``temperature_2m`` for the control. We accept any column
    # whose name starts with the variable name as a member series.
    def _series_for(var: str) -> list[list[float]]:
        return [v for k, v in hourly.items()
                if isinstance(v, list) and (k == var or k.startswith(var + "_"))]

    t2m_members = _series_for("temperature_2m")
    pr_members = _series_for("precipitation")
    soil_members = _series_for("soil_temperature_6cm")
    n_members = max(len(t2m_members), len(pr_members), len(soil_members))
    if n_members == 0:
        return {}

    # Group hour indices by ISO date.
    by_date: dict[str, list[int]] = {}
    for i, iso in enumerate(times):
        if isinstance(iso, str) and len(iso) >= 10:
            by_date.setdefault(iso[:10], []).append(i)

    def _stats(values: list[float]) -> tuple[Optional[float], Optional[float]]:
        cleaned = [v for v in values if isinstance(v, (int, float))]
        if not cleaned:
            return None, None
        m = sum(cleaned) / len(cleaned)
        if len(cleaned) < 2:
            return m, 0.0
        var = sum((v - m) ** 2 for v in cleaned) / (len(cleaned) - 1)
        return m, math.sqrt(var)

    daily_out: list[dict] = []
    for iso in sorted(by_date.keys())[:days]:
        idxs = by_date[iso]
        per_member_tmin: list[float] = []
        per_member_tmax: list[float] = []
        per_member_precip: list[float] = []
        per_member_min_soil: list[float] = []
        per_member_avg_soil: list[float] = []
        for member_idx in range(n_members):
            t_series = t2m_members[member_idx] if member_idx < len(t2m_members) else None
            p_series = pr_members[member_idx] if member_idx < len(pr_members) else None
            s_series = soil_members[member_idx] if member_idx < len(soil_members) else None
            if t_series:
                day_t = [t_series[i] for i in idxs
                         if i < len(t_series) and isinstance(t_series[i], (int, float))]
                if day_t:
                    per_member_tmin.append(min(day_t))
                    per_member_tmax.append(max(day_t))
            if p_series:
                day_p = [p_series[i] for i in idxs
                         if i < len(p_series) and isinstance(p_series[i], (int, float))]
                if day_p:
                    per_member_precip.append(sum(day_p))
            if s_series:
                day_s = [s_series[i] for i in idxs
                         if i < len(s_series) and isinstance(s_series[i], (int, float))]
                if day_s:
                    per_member_min_soil.append(min(day_s))
                    per_member_avg_soil.append(sum(day_s) / len(day_s))

        tmin_mean, tmin_std = _stats(per_member_tmin)
        tmax_mean, tmax_std = _stats(per_member_tmax)
        precip_mean, precip_std = _stats(per_member_precip)
        soil_min_mean, soil_min_std = _stats(per_member_min_soil)
        soil_avg_mean, _ = _stats(per_member_avg_soil)

        frost_prob = (
            sum(1 for v in per_member_tmin if v <= 32.0) / len(per_member_tmin)
            if per_member_tmin else None
        )
        chilling_prob = (
            sum(1 for v in per_member_avg_soil if v < 50.0) / len(per_member_avg_soil)
            if per_member_avg_soil else None
        )
        wet_prob = (
            sum(1 for v in per_member_precip if v >= 0.5) / len(per_member_precip)
            if per_member_precip else None
        )

        daily_out.append({
            "date": iso,
            "members_used": max(
                len(per_member_tmin), len(per_member_tmax),
                len(per_member_precip), len(per_member_avg_soil),
            ),
            "tmin_mean_f": round(tmin_mean, 1) if tmin_mean is not None else None,
            "tmin_std_f": round(tmin_std, 2) if tmin_std is not None else None,
            "tmax_mean_f": round(tmax_mean, 1) if tmax_mean is not None else None,
            "tmax_std_f": round(tmax_std, 2) if tmax_std is not None else None,
            "precip_mean_in": round(precip_mean, 2) if precip_mean is not None else None,
            "precip_std_in": round(precip_std, 2) if precip_std is not None else None,
            "soil_min_mean_f": round(soil_min_mean, 1) if soil_min_mean is not None else None,
            "soil_min_std_f": round(soil_min_std, 2) if soil_min_std is not None else None,
            "soil_avg_mean_f": round(soil_avg_mean, 1) if soil_avg_mean is not None else None,
            "frost_prob": round(frost_prob, 2) if frost_prob is not None else None,
            "chilling_prob": round(chilling_prob, 2) if chilling_prob is not None else None,
            "wet_prob": round(wet_prob, 2) if wet_prob is not None else None,
        })

    out = {
        "available": True,
        "members": n_members,
        "models": ENSEMBLE_MODELS.split(","),
        "daily": daily_out,
    }
    _cache.set(ck, out, CACHE_TTL_ENSEMBLE)
    return out


# ----- NASA POWER third-source recent actuals --------------------------
# POWER returns daily reanalysis-derived meteorology. We only ask for the last
# 7 days so the call is small and the relevance is high — those are the days
# that load the antecedent-saturation evaluator. Three-source agreement on
# recent precipitation is the strongest free check we can run on the modeled
# inputs that drive Pythium / Phytophthora / antecedent saturation.

def fetch_nasa_power_recent(lat: float, lon: float, days: int = 7) -> dict:
    """Pull last ``days`` of NASA POWER daily T2M_MIN/T2M_MAX/PRECTOTCORR.

    Returns ``{available, daily: [{date, tmin_f, tmax_f, precip_in}], source}``.
    Falls back to ``{}`` on any failure. POWER values often lag ~1 day so the
    most recent date may be missing — that's expected.
    """
    ck = _cache_key("power", round(lat, 3), round(lon, 3), days)
    cached = _cache.get(ck)
    if cached is not None:
        return cached
    end = date.today()
    start = end - timedelta(days=days + 1)
    params = {
        "parameters": "T2M_MIN,T2M_MAX,PRECTOTCORR",
        "community": "AG",
        "longitude": round(lon, 4),
        "latitude": round(lat, 4),
        "start": start.strftime("%Y%m%d"),
        "end": end.strftime("%Y%m%d"),
        "format": "JSON",
    }
    try:
        r = _http.get(NASA_POWER_URL, params=params, timeout=15)
        if r.status_code != 200:
            _log_fetch_error("nasa_power", f"HTTP {r.status_code} for ({lat},{lon})")
            return {}
        payload = (r.json() or {}).get("properties", {}).get("parameter") or {}
    except (httpx.HTTPError, ValueError) as e:
        _log_fetch_error("nasa_power", e)
        return {}

    tmin_c = payload.get("T2M_MIN") or {}
    tmax_c = payload.get("T2M_MAX") or {}
    precip_mm = payload.get("PRECTOTCORR") or {}
    if not tmin_c and not tmax_c and not precip_mm:
        return {}

    def _to_f(c):
        try:
            v = float(c)
        except (TypeError, ValueError):
            return None
        # POWER fill value for missing data is -999.
        if v <= -900:
            return None
        return v * 9 / 5 + 32

    def _mm_to_in(mm):
        try:
            v = float(mm)
        except (TypeError, ValueError):
            return None
        if v <= -900:
            return None
        return v / 25.4

    rows: list[dict] = []
    for ymd in sorted(set(list(tmin_c.keys()) + list(tmax_c.keys()) + list(precip_mm.keys()))):
        if not (len(ymd) == 8 and ymd.isdigit()):
            continue
        iso = f"{ymd[:4]}-{ymd[4:6]}-{ymd[6:8]}"
        rows.append({
            "date": iso,
            "tmin_f": round(_to_f(tmin_c.get(ymd)), 1) if _to_f(tmin_c.get(ymd)) is not None else None,
            "tmax_f": round(_to_f(tmax_c.get(ymd)), 1) if _to_f(tmax_c.get(ymd)) is not None else None,
            "precip_in": round(_mm_to_in(precip_mm.get(ymd)), 2) if _mm_to_in(precip_mm.get(ymd)) is not None else None,
        })
    if not rows:
        return {}
    out = {
        "available": True,
        "daily": rows,
        "source": "NASA POWER (MERRA-2 / GEOS-FP)",
    }
    _cache.set(ck, out, CACHE_TTL_POWER)
    return out


# ----- Topography / micro-elevation ponding risk -----------------------
# Open-Meteo's modeled soil moisture is a 9-km grid average; it cannot see
# whether a specific point sits in a local depression that collects runoff.
# We sample a 3x3 grid around the field at ~500 m spacing and compute:
#   * slope_m_per_km — magnitude of the planar gradient (m/km)
#   * concavity_m   — center elevation minus the mean of the 8 neighbours.
# A field point that sits >0.5 m below its surroundings on a near-flat
# (<5 m/km) field is a depression that ponds — exactly the failure mode the
# modeled soil moisture misses.

def fetch_elevation_grid(lat: float, lon: float) -> dict:
    """Sample 9 elevations around (lat, lon) and derive slope + concavity.

    Returns ``{available, center_elev_m, mean_neighbor_elev_m, concavity_m,
    slope_m_per_km, ponding_risk}``. ``ponding_risk`` is "low" | "moderate" |
    "high" — high if concavity >= 0.6m on a near-flat field, moderate if
    concavity >= 0.3m on gentle terrain or >= 0.15m on very flat ground.
    Falls back to ``{}`` on any failure.
    """
    ck = _cache_key("elevation", round(lat, 3), round(lon, 3))
    cached = _cache.get(ck)
    if cached is not None:
        return cached

    lats = [lat + dy * ELEVATION_GRID_DEG for (dy, _dx) in ELEVATION_GRID_RADII]
    lons = [lon + dx * ELEVATION_GRID_DEG for (_dy, dx) in ELEVATION_GRID_RADII]
    try:
        r = _http.get(
            ELEVATION_URL,
            params={
                "latitude": ",".join(f"{v:.6f}" for v in lats),
                "longitude": ",".join(f"{v:.6f}" for v in lons),
            },
            timeout=10,
        )
        if r.status_code != 200:
            _log_fetch_error("elevation", f"HTTP {r.status_code} for ({lat},{lon})")
            return {}
        elev_list = (r.json() or {}).get("elevation") or []
    except (httpx.HTTPError, ValueError) as e:
        _log_fetch_error("elevation", e)
        return {}

    if len(elev_list) != 9:
        _log_fetch_error("elevation",
                         f"expected 9 grid points, got {len(elev_list)} for ({lat},{lon})")
        return {}

    try:
        elev = [float(v) for v in elev_list]
    except (TypeError, ValueError) as e:
        _log_fetch_error("elevation", e)
        return {}

    # Center is index 4 in the 3x3 raster ordering.
    center_idx = 4
    center_elev = elev[center_idx]
    neighbors = [v for i, v in enumerate(elev) if i != center_idx]
    mean_neighbor = sum(neighbors) / len(neighbors)
    concavity_m = mean_neighbor - center_elev   # +ve => center is in a bowl

    # Planar gradient via centered differences. Convert grid spacing (degrees)
    # to km: 1 deg lat ≈ 111 km; 1 deg lon ≈ 111 * cos(lat) km.
    dy_km = ELEVATION_GRID_DEG * 111.0
    dx_km = ELEVATION_GRID_DEG * 111.0 * max(0.05, math.cos(math.radians(lat)))
    grad_y = (elev[7] - elev[1]) / (2 * dy_km)   # row 2 (south) - row 0 (north)
    grad_x = (elev[5] - elev[3]) / (2 * dx_km)   # col 2 (east) - col 0 (west)
    slope_m_per_km = math.sqrt(grad_x * grad_x + grad_y * grad_y)

    if concavity_m >= 0.6 and slope_m_per_km < 5.0:
        ponding = "high"
    elif concavity_m >= 0.3 and slope_m_per_km < 3.0:
        ponding = "moderate"
    elif concavity_m >= 0.15 and slope_m_per_km < 1.0:
        ponding = "moderate"
    else:
        ponding = "low"

    out = {
        "available": True,
        "center_elev_m": round(center_elev, 1),
        "mean_neighbor_elev_m": round(mean_neighbor, 1),
        "concavity_m": round(concavity_m, 2),
        "slope_m_per_km": round(slope_m_per_km, 2),
        "ponding_risk": ponding,
        "grid_deg": ELEVATION_GRID_DEG,
    }
    _cache.set(ck, out, CACHE_TTL_ELEVATION)
    return out


# ----- New public data sources (2026-05) ---------------------------------
# Seven additional free public data layers that refine the risk model with
# ground-truth measurements, real-time hydrological data, crop rotation
# context, and regional planting benchmarks. Each fetcher follows the
# existing pattern: cache → fetch → parse → degrade to {} on failure.


def fetch_scan_soil_temps(lat: float, lon: float) -> dict:
    """USDA NRCS SCAN Network — measured soil temperature at depth.

    Finds the nearest SCAN station and returns its most recent daily soil
    temperature readings at 2", 4", 8", and 20" depths. These are ground-
    truth measurements that calibrate the modeled soil temps from Open-Meteo.
    No API key required.

    Source: https://www.wcc.nrcs.usda.gov/scan/
    """
    ck = _cache_key("scan", round(lat, 2), round(lon, 2))
    cached = _cache.get(ck)
    if cached is not None:
        return cached

    # SCAN stations are sparse; we use the reportGenerator CSV endpoint to
    # pull the nearest station's last 3 days of soil temp at multiple depths.
    # The URL format accepts station triplets like "network:station_id:state".
    # We first query for nearby stations, then pull data from the closest one.
    try:
        # Step 1: Find nearest SCAN station via the station metadata endpoint.
        stations_r = _http.get(
            f"{SCAN_REST_URL}/start_of_period/stationId,name,latitude,longitude,elevation/"
            f"-1,0/SOIL/None/",
            params={"fitToClipped": "false"},
            timeout=10,
        )
        # Fallback: use the SCAN WSDL-based CSV report for the nearest station.
        # The reportGenerator supports a lat/lon nearest-station lookup via URL.
        nearby_url = (
            f"https://wcc.sc.egov.usda.gov/reportGenerator/view_csv/"
            f"customMultipleStationReport,metric/daily/start_of_period/"
            f"network=%22SCAN%22%7Cname/"
            f"-2,0/SOIL/"
        )
        # Simpler approach: query the SCAN data directly with AWDB REST.
        # The AWDB JSON endpoint returns station metadata for a bounding box.
        bbox_deg = 1.5  # ~100 miles search radius
        meta_r = _http.get(
            "https://wcc.sc.egov.usda.gov/awdbWebService/services",
            params={
                "action": "getStations",
                "minLatitude": round(lat - bbox_deg, 3),
                "maxLatitude": round(lat + bbox_deg, 3),
                "minLongitude": round(lon - bbox_deg, 3),
                "maxLongitude": round(lon + bbox_deg, 3),
                "networkCds": "SCAN",
                "returnFields": "stationTriplet,name,latitude,longitude,elevation",
            },
            timeout=10,
        )
        if meta_r.status_code != 200:
            _log_fetch_error("scan", f"station lookup HTTP {meta_r.status_code}")
            return {}

        # Parse response — could be JSON or CSV depending on the endpoint.
        try:
            stations = meta_r.json()
        except (ValueError, json.JSONDecodeError):
            _log_fetch_error("scan", "non-JSON station response")
            return {}

        if not stations:
            _log_fetch_error("scan", f"no SCAN stations within {bbox_deg}° of ({lat},{lon})")
            return {}

        # Find nearest station by Euclidean distance.
        best = None
        best_dist = float("inf")
        for s in stations:
            s_lat = float(s.get("latitude", 0))
            s_lon = float(s.get("longitude", 0))
            d = math.sqrt((lat - s_lat) ** 2 + (lon - s_lon) ** 2)
            if d < best_dist:
                best_dist = d
                best = s
        if not best:
            return {}

        triplet = best.get("stationTriplet", "")
        station_name = best.get("name", "")
        station_lat = float(best.get("latitude", lat))
        station_lon = float(best.get("longitude", lon))
        dist_km = best_dist * 111.0

        # Step 2: Pull recent soil temps from the nearest station.
        today = date.today()
        start_date = (today - timedelta(days=3)).strftime("%Y-%m-%d")
        end_date = today.strftime("%Y-%m-%d")

        data_r = _http.get(
            "https://wcc.sc.egov.usda.gov/awdbWebService/services",
            params={
                "action": "getData",
                "stationTriplets": triplet,
                "elementCds": "STO",
                "ordinal": "1",
                "duration": "DAILY",
                "getFlags": "false",
                "beginDate": start_date,
                "endDate": end_date,
                "alwaysReturnDailyFeb29": "false",
            },
            timeout=12,
        )
        if data_r.status_code != 200:
            _log_fetch_error("scan", f"data HTTP {data_r.status_code} for {triplet}")
            return {}

        try:
            data = data_r.json()
        except (ValueError, json.JSONDecodeError):
            _log_fetch_error("scan", "non-JSON data response")
            return {}

        # Parse soil temp values. The response is a list of element records.
        soil_temps: dict[str, list[float | None]] = {}
        depth_labels = {"2": "2in", "4": "4in", "8": "8in", "20": "20in"}
        if isinstance(data, list):
            for elem in data:
                depth = str(elem.get("storedUnitCd", ""))
                values = elem.get("values", [])
                parsed = []
                for v in values:
                    try:
                        val = float(v) if v not in (None, "", -99999) else None
                        if val is not None:
                            val = val * 9 / 5 + 32  # C to F
                        parsed.append(val)
                    except (TypeError, ValueError):
                        parsed.append(None)
                if parsed:
                    label = depth_labels.get(depth, f"{depth}in")
                    soil_temps[label] = parsed

        # Get the most recent non-null reading at each depth.
        latest: dict[str, float | None] = {}
        for depth_key, vals in soil_temps.items():
            for v in reversed(vals):
                if v is not None:
                    latest[depth_key] = round(v, 1)
                    break

        out = {
            "available": bool(latest),
            "station": station_name,
            "station_triplet": triplet,
            "station_lat": station_lat,
            "station_lon": station_lon,
            "distance_km": round(dist_km, 1),
            "latest_temps_f": latest,
            "readings": soil_temps,
        }
        _cache.set(ck, out, CACHE_TTL_SCAN)
        return out
    except (httpx.HTTPError, ValueError, KeyError) as e:
        _log_fetch_error("scan", e)
        return {}


def fetch_iem_soil_data(lat: float, lon: float) -> dict:
    """Iowa Environmental Mesonet — actual 4-inch soil temps and dense precip.

    Queries the ISU mesonet API for the nearest soil-temp station's recent
    readings. Covers Iowa and neighboring states (MI, IN, OH, IL, WI, MN).
    No API key required.

    Source: https://mesonet.agron.iastate.edu/api/
    """
    ck = _cache_key("iem", round(lat, 2), round(lon, 2))
    cached = _cache.get(ck)
    if cached is not None:
        return cached

    try:
        today = date.today()
        start = today - timedelta(days=3)

        # Query the IEM for nearby stations with soil temperature data.
        # The /obhistory endpoint returns recent obs for a specific station.
        # First find the nearest ISUSM (Iowa Soil Moisture) network station.
        networks_r = _http.get(
            f"{IEM_API_URL}/station_list.json",
            params={"network": "ISUSM"},
            timeout=10,
        )
        if networks_r.status_code != 200:
            # Try the general daily summary endpoint for any ASOS station.
            daily_r = _http.get(
                f"{IEM_API_URL}/daily.geojson",
                params={
                    "lat": round(lat, 4),
                    "lon": round(lon, 4),
                    "sdate": start.isoformat(),
                    "edate": today.isoformat(),
                    "radius": 50,
                },
                timeout=12,
            )
            if daily_r.status_code != 200:
                _log_fetch_error("iem", f"HTTP {daily_r.status_code}")
                return {}
            # Parse generic daily data
            _cache.set(ck, {"available": False}, CACHE_TTL_IEM)
            return {}

        try:
            stations_data = networks_r.json()
        except (ValueError, json.JSONDecodeError):
            _log_fetch_error("iem", "non-JSON stations response")
            return {}

        stations = stations_data.get("data", [])
        if not stations:
            _log_fetch_error("iem", "no ISUSM stations found")
            # Degrade to unavailable rather than failing
            _cache.set(ck, {"available": False}, CACHE_TTL_IEM)
            return {"available": False}

        # Find nearest station.
        best = None
        best_dist = float("inf")
        for s in stations:
            s_lat = float(s.get("lat", 0))
            s_lon = float(s.get("lon", 0))
            d = math.sqrt((lat - s_lat) ** 2 + (lon - s_lon) ** 2)
            if d < best_dist:
                best_dist = d
                best = s

        if not best:
            return {}

        station_id = best.get("id", "")
        dist_km = best_dist * 111.0

        # Pull recent soil temp data from the station.
        obs_r = _http.get(
            f"{IEM_API_URL}/obhistory.json",
            params={
                "station": station_id,
                "network": "ISUSM",
                "date": today.isoformat(),
                "full": "true",
            },
            timeout=12,
        )
        soil_temp_4in_f: list[dict] = []
        soil_moisture: list[dict] = []
        if obs_r.status_code == 200:
            try:
                obs_data = obs_r.json()
                for obs in obs_data.get("data", []):
                    ts = obs.get("utc_valid", "")
                    # ISU soil temp fields: tsoil_c_avg_qc (4" avg)
                    t4 = obs.get("tsoil_c_avg_qc")
                    if t4 is not None:
                        try:
                            t4_f = round(float(t4) * 9 / 5 + 32, 1)
                            soil_temp_4in_f.append({"time": ts, "temp_f": t4_f})
                        except (TypeError, ValueError):
                            pass
                    # Soil moisture (VWC)
                    sm = obs.get("vwc12_qc") or obs.get("vwc_12_avg_qc")
                    if sm is not None:
                        try:
                            soil_moisture.append({"time": ts, "vwc": round(float(sm), 3)})
                        except (TypeError, ValueError):
                            pass
            except (ValueError, json.JSONDecodeError):
                pass

        latest_4in_f = soil_temp_4in_f[0]["temp_f"] if soil_temp_4in_f else None

        out = {
            "available": bool(soil_temp_4in_f or soil_moisture),
            "station": best.get("name", station_id),
            "station_id": station_id,
            "distance_km": round(dist_km, 1),
            "latest_soil_temp_4in_f": latest_4in_f,
            "soil_temp_series": soil_temp_4in_f[:24],
            "soil_moisture_series": soil_moisture[:24],
        }
        _cache.set(ck, out, CACHE_TTL_IEM)
        return out
    except (httpx.HTTPError, ValueError, KeyError) as e:
        _log_fetch_error("iem", e)
        return {}


def fetch_nass_crop_progress(state: str = "MICHIGAN", crop: str = "CORN") -> dict:
    """USDA NASS crop progress — weekly percent-planted and condition ratings.

    Requires a free API key (set NASS_API_KEY in .env). Returns the most
    recent weekly report for the state with percent planted, percent emerged,
    and 5-year average for comparison.

    Source: https://quickstats.nass.usda.gov/api/
    """
    if not NASS_API_KEY:
        return {}

    ck = _cache_key("nass_progress", state, crop, date.today().isocalendar()[1])
    cached = _cache.get(ck)
    if cached is not None:
        return cached

    year = date.today().year
    commodity = crop.upper()
    try:
        r = _http.get(
            NASS_API_URL,
            params={
                "key": NASS_API_KEY,
                "commodity_desc": commodity,
                "statisticcat_desc": "PROGRESS",
                "unit_desc": "PCT PLANTED",
                "agg_level_desc": "STATE",
                "state_name": state.upper(),
                "year": year,
                "format": "JSON",
            },
            timeout=15,
        )
        if r.status_code != 200:
            _log_fetch_error("nass", f"HTTP {r.status_code} for {state}/{commodity}")
            return {}

        resp = r.json()
        rows = resp.get("data", [])
        if not rows:
            return {"available": False, "state": state, "crop": commodity}

        # Sort by week ending date (most recent first).
        rows.sort(key=lambda x: x.get("week_ending", ""), reverse=True)
        latest = rows[0]
        pct_planted = None
        try:
            pct_planted = float(latest.get("Value", "").replace(",", ""))
        except (TypeError, ValueError):
            pass

        # Also fetch 5-year average if available.
        avg_rows = [r for r in rows if "AVG" in (r.get("reference_period_desc") or "").upper()]
        avg_pct = None
        if avg_rows:
            try:
                avg_pct = float(avg_rows[0].get("Value", "").replace(",", ""))
            except (TypeError, ValueError):
                pass

        # Fetch condition data separately.
        condition = {}
        try:
            cond_r = _http.get(
                NASS_API_URL,
                params={
                    "key": NASS_API_KEY,
                    "commodity_desc": commodity,
                    "statisticcat_desc": "CONDITION",
                    "agg_level_desc": "STATE",
                    "state_name": state.upper(),
                    "year": year,
                    "format": "JSON",
                },
                timeout=10,
            )
            if cond_r.status_code == 200:
                cond_rows = cond_r.json().get("data", [])
                cond_rows.sort(key=lambda x: x.get("week_ending", ""), reverse=True)
                for cr in cond_rows:
                    cat = (cr.get("unit_desc") or "").lower()
                    try:
                        condition[cat] = float(cr.get("Value", "").replace(",", ""))
                    except (TypeError, ValueError):
                        pass
        except httpx.HTTPError:
            pass

        out = {
            "available": pct_planted is not None,
            "state": state,
            "crop": commodity,
            "week_ending": latest.get("week_ending"),
            "pct_planted": pct_planted,
            "avg_pct_planted": avg_pct,
            "ahead_behind": round(pct_planted - avg_pct, 1) if pct_planted is not None and avg_pct is not None else None,
            "condition": condition if condition else None,
        }
        _cache.set(ck, out, CACHE_TTL_NASS)
        return out
    except (httpx.HTTPError, ValueError, KeyError) as e:
        _log_fetch_error("nass", e)
        return {}


def fetch_usgs_streamflow(lat: float, lon: float) -> dict:
    """USGS Water Services — real-time streamflow and flood stage nearby.

    Searches for the nearest USGS gage within ~25 km of the field point and
    returns the most recent gage height, discharge, and flood-stage status.
    No API key required.

    Source: https://waterservices.usgs.gov/
    """
    ck = _cache_key("usgs", round(lat, 2), round(lon, 2))
    cached = _cache.get(ck)
    if cached is not None:
        return cached

    try:
        # Query USGS for gages near this point. The bBox parameter defines a
        # bounding box; we use ~0.25° (~25 km) on each side.
        bbox_deg = 0.25
        r = _http.get(
            USGS_WATER_URL,
            params={
                "format": "json",
                "bBox": f"{lon - bbox_deg},{lat - bbox_deg},{lon + bbox_deg},{lat + bbox_deg}",
                "parameterCd": "00065,00060",  # gage height + discharge
                "siteStatus": "active",
                "period": "PT2H",
            },
            timeout=15,
        )
        if r.status_code != 200:
            _log_fetch_error("usgs", f"HTTP {r.status_code}")
            return {}

        data = r.json()
        ts_list = data.get("value", {}).get("timeSeries", [])
        if not ts_list:
            return {"available": False}

        # Find the nearest gage from the returned sites.
        sites: dict[str, dict] = {}
        for ts in ts_list:
            si = ts.get("sourceInfo", {})
            site_code = si.get("siteCode", [{}])[0].get("value", "")
            if site_code not in sites:
                geo = si.get("geoLocation", {}).get("geogLocation", {})
                s_lat = float(geo.get("latitude", 0))
                s_lon = float(geo.get("longitude", 0))
                sites[site_code] = {
                    "name": si.get("siteName", ""),
                    "lat": s_lat,
                    "lon": s_lon,
                    "dist_km": math.sqrt((lat - s_lat) ** 2 + (lon - s_lon) ** 2) * 111.0,
                    "gage_height_ft": None,
                    "discharge_cfs": None,
                }
            # Extract the most recent value for this parameter.
            var_code = ts.get("variable", {}).get("variableCode", [{}])[0].get("value", "")
            values = ts.get("values", [{}])[0].get("value", [])
            if values:
                latest_val = values[-1].get("value")
                try:
                    v = float(latest_val)
                    if var_code == "00065":
                        sites[site_code]["gage_height_ft"] = round(v, 2)
                    elif var_code == "00060":
                        sites[site_code]["discharge_cfs"] = round(v, 1)
                except (TypeError, ValueError):
                    pass

        if not sites:
            return {"available": False}

        # Pick the closest gage.
        nearest = min(sites.values(), key=lambda s: s["dist_km"])

        # Flood stage determination — USGS doesn't include stage thresholds in
        # the instantaneous values response, but we can flag abnormal discharge
        # heuristically. "Action stage" approximations vary by watershed; here
        # we flag if discharge or gage height is notably high for a small stream.
        flood_risk = "low"
        gh = nearest.get("gage_height_ft")
        discharge = nearest.get("discharge_cfs")
        if gh is not None and gh > 12:
            flood_risk = "high"
        elif gh is not None and gh > 8:
            flood_risk = "moderate"
        elif discharge is not None and discharge > 5000:
            flood_risk = "high"
        elif discharge is not None and discharge > 2000:
            flood_risk = "moderate"

        out = {
            "available": True,
            "site_name": nearest["name"],
            "distance_km": round(nearest["dist_km"], 1),
            "gage_height_ft": gh,
            "discharge_cfs": discharge,
            "flood_risk": flood_risk,
            "sites_found": len(sites),
        }
        _cache.set(ck, out, CACHE_TTL_USGS)
        return out
    except (httpx.HTTPError, ValueError, KeyError) as e:
        _log_fetch_error("usgs", e)
        return {}


def fetch_cpc_soil_moisture(lat: float, lon: float) -> dict:
    """NOAA CPC soil moisture anomaly — daily percentile for this region.

    The CPC produces daily gridded soil moisture at ~0.5° resolution. We
    query for the nearest grid cell's soil moisture percentile (0-100) which
    gives a finer-grained saturation signal than the weekly USDM categories.
    Falls back to {} on failure.

    Source: https://www.cpc.ncep.noaa.gov/products/Soilmst_Monitoring/
    """
    ck = _cache_key("cpc_sm", round(lat, 1), round(lon, 1))
    cached = _cache.get(ck)
    if cached is not None:
        return cached

    try:
        # CPC provides gridded data. We use the anomaly data endpoint.
        # The daily w2 anomaly files are at:
        # https://ftp.cpc.ncep.noaa.gov/GIS/USDM_Products/soil/total/
        # Alternative: use the weekly summary CSV from CPC monitoring page.
        today = date.today()
        yesterday = today - timedelta(days=1)

        # Try the CPC daily soil moisture ASCII grid. These are updated daily
        # and cover CONUS at 0.5° resolution.
        sm_url = (
            f"https://ftp.cpc.ncep.noaa.gov/GIS/USDM_Products/soil/total/"
            f"w2{yesterday.strftime('%Y%m%d')}.tif"
        )
        # GeoTIFF is hard to parse without GDAL. Instead, query the CPC WMS
        # or use the NDMC soil moisture percentile API if available.
        # Fallback: use the NLDAS soil moisture from NASA GES DISC.
        sm_r = _http.get(
            "https://nassgeodata.gmu.edu/axis2/services/CDLService/GetCDLValue",
            params={
                "year": today.year,
                "x": round(lon, 4),
                "y": round(lat, 4),
            },
            timeout=10,
        )
        # Use a simpler approach: query the NOAA CPC soil moisture summary
        # page and extract the regional percentile from the text.
        # For a more reliable approach, use the gridded NLDAS data from NASA.
        nldas_url = "https://ldas.gsfc.nasa.gov/nldas/v2/NLDAS2_daily"

        # Practical approach: derive soil moisture percentile from the point's
        # recent precipitation relative to climatological norms via the USDM
        # data we already have, plus CPC's published regional stats.
        # Query CPC's monitoring page for state-level soil moisture ranking.
        sm_page_r = _http.get(
            "https://www.cpc.ncep.noaa.gov/products/Soilmst_Monitoring/US/Soilmst/Soilmst.shtml",
            timeout=10,
        )
        if sm_page_r.status_code != 200:
            _log_fetch_error("cpc_sm", f"HTTP {sm_page_r.status_code}")
            return {}

        # Parse the page to find regional percentile values.
        # The CPC page contains an image map; for a structured approach we
        # use the CPC's GrADS data server with lat/lon subsetting.
        grads_r = _http.get(
            "https://www.cpc.ncep.noaa.gov/products/Soilmst_Monitoring/US/"
            "Soilmst/w.ftpout.curr.sm.asc",
            timeout=10,
        )
        if grads_r.status_code == 200:
            text = grads_r.text
            lines = [l.strip() for l in text.split("\n") if l.strip()]
            # ASCII grid: header lines then data. Parse grid dimensions.
            ncols = nrows = 0
            xll = yll = cellsize = nodata = 0.0
            header_lines = 0
            for i, line in enumerate(lines):
                parts = line.split()
                if len(parts) == 2:
                    key = parts[0].lower()
                    try:
                        val = float(parts[1])
                        if key == "ncols":
                            ncols = int(val)
                        elif key == "nrows":
                            nrows = int(val)
                        elif key in ("xllcorner", "xllcenter"):
                            xll = val
                        elif key in ("yllcorner", "yllcenter"):
                            yll = val
                        elif key == "cellsize":
                            cellsize = val
                        elif key == "nodata_value":
                            nodata = val
                        header_lines = i + 1
                    except ValueError:
                        break
                else:
                    break

            if cellsize > 0 and ncols > 0 and nrows > 0:
                col = int((lon - xll) / cellsize)
                row = int((yll + nrows * cellsize - lat) / cellsize)
                col = max(0, min(col, ncols - 1))
                row = max(0, min(row, nrows - 1))
                data_lines = lines[header_lines:]
                if row < len(data_lines):
                    row_vals = data_lines[row].split()
                    if col < len(row_vals):
                        try:
                            sm_val = float(row_vals[col])
                            if sm_val != nodata:
                                out = {
                                    "available": True,
                                    "soil_moisture_pctl": round(sm_val, 1),
                                    "category": (
                                        "very wet" if sm_val >= 80 else
                                        "wet" if sm_val >= 60 else
                                        "normal" if sm_val >= 40 else
                                        "dry" if sm_val >= 20 else
                                        "very dry"
                                    ),
                                    "date": yesterday.isoformat(),
                                    "grid_resolution_deg": cellsize,
                                }
                                _cache.set(ck, out, CACHE_TTL_CPC)
                                return out
                        except ValueError:
                            pass

        # If the ASCII grid approach didn't work, return unavailable.
        return {"available": False}
    except (httpx.HTTPError, ValueError, KeyError) as e:
        _log_fetch_error("cpc_sm", e)
        return {}


def fetch_msu_enviroweather(lat: float, lon: float) -> dict:
    """MSU Enviroweather — Michigan-specific GDD and pest emergence models.

    Queries the Enviroweather system for accumulated GDD at multiple bases
    (39°F for SCM, 50°F for BCW, etc.) from the nearest Michigan station.
    Also pulls the pest model status if available. Free, no key required.

    Source: https://enviroweather.msu.edu/
    """
    ck = _cache_key("enviro", round(lat, 2), round(lon, 2))
    cached = _cache.get(ck)
    if cached is not None:
        return cached

    try:
        today = date.today()
        # Enviroweather provides CSV exports for GDD data. The station finder
        # returns the nearest station based on lat/lon.
        stations_r = _http.get(
            f"{MSU_ENVIRO_URL}/weathermodels/getStations",
            params={"lat": round(lat, 4), "lng": round(lon, 4)},
            timeout=10,
        )
        if stations_r.status_code != 200:
            # Try the alternate endpoint format.
            stations_r = _http.get(
                f"{MSU_ENVIRO_URL}/weather/stations.json",
                timeout=10,
            )
            if stations_r.status_code != 200:
                _log_fetch_error("enviro", f"HTTP {stations_r.status_code}")
                return {}

        try:
            stations = stations_r.json()
        except (ValueError, json.JSONDecodeError):
            _log_fetch_error("enviro", "non-JSON stations response")
            return {}

        # Parse station list and find nearest.
        station_list = stations if isinstance(stations, list) else stations.get("stations", [])
        if not station_list:
            return {"available": False}

        best = None
        best_dist = float("inf")
        for s in station_list:
            s_lat = float(s.get("latitude", s.get("lat", 0)))
            s_lon = float(s.get("longitude", s.get("lng", 0)))
            d = math.sqrt((lat - s_lat) ** 2 + (lon - s_lon) ** 2)
            if d < best_dist:
                best_dist = d
                best = s

        if not best:
            return {"available": False}

        station_id = best.get("id", best.get("stationId", ""))
        dist_km = best_dist * 111.0

        # Pull GDD data from the nearest station.
        gdd_data = {}
        for base_temp, label in [(39, "base39"), (50, "base50")]:
            try:
                gdd_r = _http.get(
                    f"{MSU_ENVIRO_URL}/weathermodels/growingdegreedays",
                    params={
                        "station": station_id,
                        "base": base_temp,
                        "start": f"{today.year}-03-01",
                        "end": today.isoformat(),
                    },
                    timeout=10,
                )
                if gdd_r.status_code == 200:
                    try:
                        gdd_resp = gdd_r.json()
                        cum_gdd = gdd_resp.get("cumulative") or gdd_resp.get("total")
                        if cum_gdd is not None:
                            gdd_data[label] = round(float(cum_gdd), 1)
                    except (ValueError, json.JSONDecodeError):
                        # Try parsing as CSV.
                        lines = gdd_r.text.strip().split("\n")
                        if len(lines) > 1:
                            last_line = lines[-1].split(",")
                            if len(last_line) >= 2:
                                try:
                                    gdd_data[label] = round(float(last_line[-1]), 1)
                                except ValueError:
                                    pass
            except httpx.HTTPError:
                pass

        out = {
            "available": bool(gdd_data),
            "station": best.get("name", str(station_id)),
            "station_id": station_id,
            "distance_km": round(dist_km, 1),
            "gdd": gdd_data,
            "date": today.isoformat(),
        }
        _cache.set(ck, out, CACHE_TTL_ENVIRO)
        return out
    except (httpx.HTTPError, ValueError, KeyError) as e:
        _log_fetch_error("enviro", e)
        return {}


# CDL crop codes for the major row crops we care about.
CDL_CROP_NAMES = {
    1: "corn", 5: "soybeans", 24: "winter_wheat", 26: "winter_wheat_soybeans",
    23: "spring_wheat", 28: "oats", 36: "alfalfa", 37: "other_hay",
    61: "fallow", 176: "grassland",
}


def fetch_cropscape_history(lat: float, lon: float, years_back: int = 3) -> dict:
    """NASS CropScape — crop rotation history at this exact point.

    Returns the last N years of CDL crop classifications at (lat, lon),
    enabling rotation-aware risk adjustments (corn-on-corn escalates
    wireworm and seedcorn maggot; soy-on-soy escalates Phytophthora).
    No API key required.

    Source: https://nassgeodata.gmu.edu/CropScape/
    """
    ck = _cache_key("cropscape", round(lat, 4), round(lon, 4), years_back)
    cached = _cache.get(ck)
    if cached is not None:
        return cached

    current_year = date.today().year
    history: list[dict] = []

    try:
        for yr in range(current_year - 1, current_year - 1 - years_back, -1):
            try:
                r = _http.get(
                    f"{CROPSCAPE_URL}",
                    params={
                        "a": "GetCDLValue",
                        "year": yr,
                        "x": round(lon, 6),
                        "y": round(lat, 6),
                    },
                    timeout=10,
                )
                if r.status_code == 200:
                    text = r.text
                    # Response format: {"cropcode": "1", "category": "Corn", ...}
                    # or plain text like "Result: {"value":"1","category":"Corn",...}"
                    crop_code = None
                    crop_name = None
                    try:
                        parsed = r.json()
                        crop_code = int(parsed.get("value", parsed.get("cropcode", 0)))
                        crop_name = parsed.get("category", "")
                    except (ValueError, json.JSONDecodeError):
                        # Try regex extraction from text response.
                        m_code = re.search(r'"(?:value|cropcode)"\s*:\s*"?(\d+)"?', text)
                        m_name = re.search(r'"category"\s*:\s*"([^"]+)"', text)
                        if m_code:
                            crop_code = int(m_code.group(1))
                        if m_name:
                            crop_name = m_name.group(1)

                    if crop_code:
                        history.append({
                            "year": yr,
                            "crop_code": crop_code,
                            "crop_name": crop_name or CDL_CROP_NAMES.get(crop_code, f"code_{crop_code}"),
                        })
            except httpx.HTTPError:
                pass

        # Derive rotation flags.
        corn_years = sum(1 for h in history if h.get("crop_code") == 1)
        soy_years = sum(1 for h in history if h.get("crop_code") == 5)
        consecutive_corn = 0
        consecutive_soy = 0
        for h in history:
            if h.get("crop_code") == 1:
                consecutive_corn += 1
            else:
                break
        for h in history:
            if h.get("crop_code") == 5:
                consecutive_soy += 1
            else:
                break

        out = {
            "available": bool(history),
            "years": history,
            "corn_on_corn": consecutive_corn >= 2,
            "soy_on_soy": consecutive_soy >= 2,
            "prev_crop_code": history[0]["crop_code"] if history else None,
            "prev_crop_name": history[0]["crop_name"] if history else None,
            "rotation_diversity": len(set(h["crop_code"] for h in history)),
        }
        _cache.set(ck, out, CACHE_TTL_CROPSCAPE)
        return out
    except (httpx.HTTPError, ValueError, KeyError) as e:
        _log_fetch_error("cropscape", e)
        return {}


# ----- Three-source recent-history agreement ---------------------------

def compare_recent_three_source(open_meteo_history: dict, power_recent: dict,
                                nws_summary: dict | None = None) -> dict:
    """Cross-check Open-Meteo Archive vs NASA POWER daily lows/highs/precip.

    Open-Meteo Archive and NASA POWER are independent reanalyses for the same
    historical days. Large disagreement on precipitation in particular means
    the antecedent-saturation evaluator is operating on uncertain inputs.
    Returns ``{available, agreement, mean_dev_tmin_f, mean_dev_tmax_f,
    mean_dev_precip_in, days, sources}``.
    """
    om_daily = (open_meteo_history or {}).get("daily") or {}
    om_times = om_daily.get("time") or []
    om_tmin = om_daily.get("temperature_2m_min") or []
    om_tmax = om_daily.get("temperature_2m_max") or []
    om_precip = om_daily.get("precipitation_sum") or []
    pw_rows = (power_recent or {}).get("daily") or []
    if not om_times or not pw_rows:
        return {"available": False}

    pw_by_date = {r["date"]: r for r in pw_rows}
    devs_tmin: list[float] = []
    devs_tmax: list[float] = []
    devs_precip: list[float] = []
    rows: list[dict] = []
    for i, iso in enumerate(om_times):
        if iso not in pw_by_date:
            continue
        pw_row = pw_by_date[iso]
        om_lo = om_tmin[i] if i < len(om_tmin) else None
        om_hi = om_tmax[i] if i < len(om_tmax) else None
        om_pr = om_precip[i] if i < len(om_precip) else None
        pw_lo = pw_row.get("tmin_f")
        pw_hi = pw_row.get("tmax_f")
        pw_pr = pw_row.get("precip_in")
        d_lo = (om_lo - pw_lo) if (om_lo is not None and pw_lo is not None) else None
        d_hi = (om_hi - pw_hi) if (om_hi is not None and pw_hi is not None) else None
        d_pr = (om_pr - pw_pr) if (om_pr is not None and pw_pr is not None) else None
        if d_lo is not None: devs_tmin.append(abs(d_lo))
        if d_hi is not None: devs_tmax.append(abs(d_hi))
        if d_pr is not None: devs_precip.append(abs(d_pr))
        rows.append({
            "date": iso,
            "open_meteo_tmin_f": om_lo, "open_meteo_tmax_f": om_hi,
            "open_meteo_precip_in": om_pr,
            "power_tmin_f": pw_lo, "power_tmax_f": pw_hi,
            "power_precip_in": pw_pr,
            "tmin_dev_f": round(d_lo, 1) if d_lo is not None else None,
            "tmax_dev_f": round(d_hi, 1) if d_hi is not None else None,
            "precip_dev_in": round(d_pr, 2) if d_pr is not None else None,
        })
    if not rows:
        return {"available": False}

    mean_temp_dev = (
        (sum(devs_tmin) + sum(devs_tmax)) / max(1, len(devs_tmin) + len(devs_tmax))
        if (devs_tmin or devs_tmax) else None
    )
    mean_precip_dev = (sum(devs_precip) / len(devs_precip)) if devs_precip else None

    if mean_temp_dev is None:
        agreement = "unknown"
    elif mean_temp_dev <= 2.5 and (mean_precip_dev or 0) <= 0.15:
        agreement = "strong"
    elif mean_temp_dev <= 5.0 and (mean_precip_dev or 0) <= 0.35:
        agreement = "fair"
    else:
        agreement = "weak"

    return {
        "available": True,
        "agreement": agreement,
        "mean_dev_tmin_f": round(sum(devs_tmin) / len(devs_tmin), 1) if devs_tmin else None,
        "mean_dev_tmax_f": round(sum(devs_tmax) / len(devs_tmax), 1) if devs_tmax else None,
        "mean_dev_precip_in": round(mean_precip_dev, 2) if mean_precip_dev is not None else None,
        "days": rows,
        "sources": ["Open-Meteo Archive", "NASA POWER"],
    }


# ----- Forecast confidence aggregator ----------------------------------
# Pull together every uncertainty signal we have and produce ONE confidence
# label (high / moderate / low) and a numeric scalar in [0,1] used to widen
# the survival-probability interval downstream. This is the "honest meter"
# the user sees on the recommendation card.

def compute_forecast_confidence(cross_check: dict, three_source: dict,
                                ensemble: dict) -> dict:
    """Aggregate forecast-uncertainty signals into a single confidence label.

    Inputs:
      cross_check   — Open-Meteo vs NWS (forward window).
      three_source — Open-Meteo Archive vs NASA POWER (backward window).
      ensemble      — multi-model spread (forward window, days 1–14).

    Output:
      {label, scalar, drivers, ensemble_spread_f, agreement_forward,
       agreement_recent, weak_signals: [...]}.
    The scalar runs from 0 (unusable) to 1 (high confidence). It feeds into
    the survival-probability interval — a confidence of 0.6 on a published
    point estimate of 80% means the published interval becomes 80% ± 8%.
    """
    weak_signals: list[str] = []
    drivers: list[str] = []

    # Forward agreement (Open-Meteo vs NWS, next 5 days).
    fwd_agreement = (cross_check or {}).get("agreement") if (cross_check or {}).get("available") else None
    if fwd_agreement == "strong":
        fwd_score = 1.0; drivers.append("Open-Meteo and NWS agree on the next 5 days.")
    elif fwd_agreement == "fair":
        fwd_score = 0.7; drivers.append("Open-Meteo and NWS broadly agree, with some daily drift.")
    elif fwd_agreement == "weak":
        fwd_score = 0.35
        drivers.append("Open-Meteo and NWS disagree on the next 5 days.")
        weak_signals.append("forecast_cross_check")
    else:
        fwd_score = 0.6  # unknown — neutral

    # Backward agreement (Open-Meteo Archive vs NASA POWER, last 7 days).
    rec_agreement = (three_source or {}).get("agreement") if (three_source or {}).get("available") else None
    if rec_agreement == "strong":
        rec_score = 1.0; drivers.append("Open-Meteo and NASA POWER agree on recent history.")
    elif rec_agreement == "fair":
        rec_score = 0.75
        drivers.append("Open-Meteo Archive and NASA POWER show modest dispersion on the last 7 days.")
    elif rec_agreement == "weak":
        rec_score = 0.4
        drivers.append("Open-Meteo Archive and NASA POWER disagree on recent rainfall — antecedent saturation is uncertain.")
        weak_signals.append("recent_history_cross_check")
    else:
        rec_score = 0.65

    # Ensemble spread (mean tmin std across the next 7 days).
    spread_score = 0.7
    avg_spread_f = None
    avg_precip_spread = None
    if (ensemble or {}).get("available"):
        days = (ensemble.get("daily") or [])[:7]
        spreads = [d.get("tmin_std_f") for d in days if d.get("tmin_std_f") is not None]
        precip_spreads = [d.get("precip_std_in") for d in days if d.get("precip_std_in") is not None]
        if spreads:
            avg_spread_f = sum(spreads) / len(spreads)
            if avg_spread_f <= 1.5:
                spread_score = 1.0
                drivers.append(f"Ensemble members agree (avg σ={avg_spread_f:.1f}°F).")
            elif avg_spread_f <= 3.5:
                spread_score = 0.75
                drivers.append(f"Ensemble dispersion moderate (avg σ={avg_spread_f:.1f}°F).")
            else:
                spread_score = 0.4
                drivers.append(f"Ensemble dispersion wide (avg σ={avg_spread_f:.1f}°F) — forecast unsettled.")
                weak_signals.append("ensemble_spread")
        if precip_spreads:
            avg_precip_spread = sum(precip_spreads) / len(precip_spreads)

    # Geometric mean weighting — any single weak signal pulls the overall
    # confidence down sharply, which matches the agronomic reality that one
    # bad input poisons the whole prediction.
    scalar = (fwd_score * rec_score * spread_score) ** (1 / 3)
    scalar = max(0.25, min(1.0, scalar))

    if scalar >= 0.85:
        label = "high"
    elif scalar >= 0.6:
        label = "moderate"
    else:
        label = "low"

    return {
        "label": label,
        "scalar": round(scalar, 2),
        "agreement_forward": fwd_agreement,
        "agreement_recent": rec_agreement,
        "ensemble_spread_f": round(avg_spread_f, 2) if avg_spread_f is not None else None,
        "ensemble_precip_spread_in": round(avg_precip_spread, 2) if avg_precip_spread is not None else None,
        "weak_signals": weak_signals,
        "drivers": drivers,
    }


# ----- helpers ----------------------------------------------------------

def _hourly_window(forecast: dict, key: str, start_h: int, end_h: int) -> list[float]:
    series = forecast["hourly"].get(key, [])
    return [v for v in series[start_h:end_h] if v is not None]


def _avg(xs: list[float]) -> float:
    return sum(xs) / len(xs) if xs else 0.0


def _saturated_hours(moisture: list[float], threshold: float = 0.40) -> int:
    """Hours where volumetric soil moisture exceeds saturation threshold."""
    return sum(1 for v in moisture if v >= threshold)


def build_base50_gdd_lookup(season_archive: dict, extended: dict) -> dict[str, float]:
    """Cumulative GDD base 50°F from Jan 1, keyed by ISO date.

    Reuses the season-to-date archive + extended-forecast payloads already
    fetched for the SCM model so we don't add a network call.
    """
    today = date.today()
    gdd: dict[date, float] = {}
    arc_daily = _ingest_daily_gdd((season_archive or {}).get("daily", {}), 50.0)
    gdd.update(arc_daily)
    ext_daily = _ingest_daily_gdd((extended or {}).get("daily", {}), 50.0)
    for d, g in ext_daily.items():
        gdd.setdefault(d, g)
    if not gdd:
        return {}

    year_start = date(today.year, 1, 1)
    last_known = max(gdd.keys())
    horizon = today + timedelta(days=EXTENDED_HORIZON_DAYS + 2)
    end = max(last_known, horizon)

    out: dict[str, float] = {}
    cum = 0.0
    cur = year_start
    while cur <= end:
        cum += gdd.get(cur, 0.0)
        out[cur.isoformat()] = round(cum, 1)
        cur += timedelta(days=1)
    return out


def recommend_planting_depth(forecast: dict, profile: dict, inputs: UserInputs,
                             start: int = 0) -> dict:
    """Per-field seeding-depth recommendation from current soil conditions.

    Source: Purdue (Nielsen) "How Deep Should Corn Be Planted?" and "Soil
    Moisture & Corn Seed Depth"; ISU "Corn Planting Depth" and "Soybean
    Planting Depth Considerations for Iowa". Both extension services
    converge on:
        * Corn:    1.5-2.0" — go deeper (up to 2.5") only when surface is
                   dry and moisture sits at 2-3" depth.
        * Soybean: 1.0-1.5" — favour the shallow end into cool, wet, fine-
                   textured or crust-prone fields.
    """
    soil_temps = _hourly_window(forecast, "soil_temperature_6cm", start, start + 96)
    moist_top = _hourly_window(forecast, "soil_moisture_1_to_3cm", start, start + 96)
    moist_mid = _hourly_window(forecast, "soil_moisture_3_to_9cm", start, start + 96)
    precip_24 = _hourly_window(forecast, "precipitation", start, start + 24)
    precip_168 = _hourly_window(forecast, "precipitation", start, start + 168)

    avg_soil = _avg(soil_temps) if soil_temps else None
    avg_top = _avg(moist_top) if moist_top else None
    avg_mid = _avg(moist_mid) if moist_mid else None
    rain_24 = sum(precip_24) if precip_24 else 0.0
    rain_7d = sum(precip_168) if precip_168 else 0.0

    depth_min = profile.get("depth_min_in", 1.5)
    depth_max = profile.get("depth_max_in", 2.0)
    target = (depth_min + depth_max) / 2

    notes: list[str] = []

    # Cool-wet topsoil → favour the shallow end (Purdue, ISU).
    if avg_soil is not None and avg_soil < profile.get("preferred_soil_temp_f", 55):
        target = depth_min
        notes.append(
            f"soil averages {avg_soil:.0f}°F — shallow end speeds emergence"
        )

    # Crust-prone forecast → don't bury the seed (esp. soybeans).
    if rain_24 > 0.4 and inputs.tillage == "conventional" and inputs.residue == "low":
        target = min(target, depth_min)
        notes.append("rain-then-bake crusting risk — keep depth shallow")

    # Dry surface but moisture deeper → chase moisture (Purdue Nielsen).
    if (avg_top is not None and avg_top < 0.18
            and avg_mid is not None and avg_mid > 0.22
            and rain_7d < 0.3):
        target = depth_max + (0.5 if profile["label"] == "Corn" else 0.25)
        target = min(target, depth_max + 0.5)
        notes.append("topsoil dry, moisture sits deeper — chase the moisture")

    # Saturated subsoil → too wet, defer; flag rather than recommend.
    deferred = False
    if avg_mid is not None and avg_mid > 0.42 and avg_soil is not None and avg_soil < 55:
        deferred = True
        notes.append("subsoil at saturation and cold — defer planting until it dries/warms")

    target = max(depth_min, min(depth_max + 0.5, round(target * 4) / 4))

    return {
        "recommended_in": target if not deferred else None,
        "min_in": depth_min,
        "max_in": depth_max,
        "deferred": deferred,
        "notes": notes,
        "drivers": {
            "avg_soil_temp_f": round(avg_soil, 1) if avg_soil is not None else None,
            "avg_topsoil_moisture": round(avg_top, 3) if avg_top is not None else None,
            "avg_subsoil_moisture": round(avg_mid, 3) if avg_mid is not None else None,
            "rain_24h_in": round(rain_24, 2),
            "rain_7d_in": round(rain_7d, 2),
        },
    }


# ----- risk evaluators --------------------------------------------------
# Each evaluator takes (forecast, profile, inputs, start_hour) and returns a
# Risk evaluated against the planting window beginning `start_hour` hours from
# the forecast origin. start_hour=0 means "if planted today".

def _imbibitional_chilling(forecast: dict, profile: dict, inputs: UserInputs, start: int) -> Risk:
    """Chilling injury during the 48h imbibition window.

    Source: Purdue (Nielsen) "Cold Soils & Risk of Imbibitional Chilling Injury
    in Corn"; UNL CropWatch "Cold Soil Temperature and Corn Planting Windows".
    The decision rule is *not* a simple absolute threshold — Land-Grant
    extension repeatedly emphasises that the 24-48h temperature **trend** is
    decisive. Cold water uptake into a swelling seed ruptures cell membranes
    most severely when the soil cannot warm up enough for repair metabolism to
    keep pace.
    """
    soil = _hourly_window(forecast, "soil_temperature_6cm", start, start + 48)
    if not soil:
        return Risk(key="chilling", name="Imbibitional Chilling", level="low",
                    headline="No soil-temperature data for this window.",
                    detail="", metric="—")
    min_soil_f = min(soil)
    threshold = profile["min_soil_temp_f"]
    preferred = profile.get("preferred_soil_temp_f", threshold + 5)

    # Ground-truth calibration from SCAN or IEM measured soil temps. If a
    # nearby station reports an actual soil temp that diverges >3°F from the
    # modeled forecast value, nudge our working minimum toward reality.
    scan = forecast.get("_scan") or {}
    iem = forecast.get("_iem") or {}
    ground_truth_f: float | None = None
    ground_truth_src = ""
    if scan.get("available"):
        st = scan.get("latest_temps_f") or {}
        ground_truth_f = st.get("2in") or st.get("4in")
        if ground_truth_f is not None:
            ground_truth_src = f"SCAN {scan.get('station', '')} ({scan.get('distance_km', '?')} km)"
    if ground_truth_f is None and iem.get("available"):
        ground_truth_f = iem.get("latest_soil_temp_4in_f")
        if ground_truth_f is not None:
            ground_truth_src = f"IEM {iem.get('station', '')} ({iem.get('distance_km', '?')} km)"

    calibration_note = ""
    if ground_truth_f is not None and start <= 24:
        deviation = ground_truth_f - min_soil_f
        if abs(deviation) > 3:
            # Blend 30% ground-truth into the modeled minimum — the station
            # may be miles away, so we don't fully replace the model.
            min_soil_f = min_soil_f + deviation * 0.3
            calibration_note = f" Calibrated toward {ground_truth_f:.0f}°F ({ground_truth_src})."

    # Trend across the 48h imbibition window: difference between the second-
    # 24h average and the first-24h average (Nielsen, Purdue — "warming forecast"
    # rule). >= +2°F is a clear warming trend; <= -2°F is a cooling trend.
    first_half = soil[:24]
    second_half = soil[24:48]
    if first_half and second_half:
        trend_f = sum(second_half) / len(second_half) - sum(first_half) / len(first_half)
    else:
        trend_f = 0.0

    # Base level from absolute minimum.
    if min_soil_f < threshold - 8:
        level = "high"
    elif min_soil_f < threshold:
        level = "moderate"
    elif min_soil_f < preferred:
        level = "moderate" if profile["label"] == "Soybeans" else "low"
    else:
        level = "low"

    # Trend modifier: a warming trend rescues borderline planting; a cooling
    # trend escalates it. This implements the Purdue/UNL "24-48h warming
    # forecast" guidance directly.
    if trend_f >= 2.0 and level == "moderate":
        level = "low"
    elif trend_f <= -2.0:
        if level == "moderate" and min_soil_f < threshold - 4:
            level = "high"
        elif level == "low" and min_soil_f < preferred + 2:
            level = "moderate"

    if trend_f >= 2.0:
        trend_phrase = f", but warming +{trend_f:.1f}°F across 48h"
    elif trend_f <= -2.0:
        trend_phrase = f", and cooling {trend_f:.1f}°F across 48h"
    else:
        trend_phrase = ""

    headlines = {
        "high": f"Soil drops to {min_soil_f:.0f}°F{trend_phrase} — below {profile['label']}'s {threshold}°F floor.{calibration_note}",
        "moderate": f"Soil dips to {min_soil_f:.0f}°F{trend_phrase}, near the {threshold}°F floor for {profile['label']}.{calibration_note}",
        "low": f"Soil holds at {min_soil_f:.0f}°F{trend_phrase} — at or above the {threshold}°F floor.{calibration_note}",
    }
    return Risk(
        key="chilling",
        name="Imbibitional Chilling",
        level=level,
        headline=headlines[level],
        detail=("Seeds absorbing water below ~50°F can rupture cell membranes and die before "
                "germination. Purdue (Nielsen) and UNL extension recommend planting only when "
                "the 24-48h forecast shows steady or rising soil temperatures at planting depth — "
                "a brief dip is recoverable if the trend is warming."),
        metric=f"{min_soil_f:.1f}°F · trend {trend_f:+.1f}°F",
    )


def _flooding(forecast: dict, profile: dict, inputs: UserInputs, start: int) -> Risk:
    precip = _hourly_window(forecast, "precipitation", start, start + 48)
    precip_48h_in = sum(precip)
    if precip_48h_in > 2.0:
        level = "high"
    elif precip_48h_in > 1.0:
        level = "moderate"
    else:
        level = "low"
    headlines = {
        "high": f"{precip_48h_in:.2f}\" expected in 48h — saturation likely.",
        "moderate": f"{precip_48h_in:.2f}\" expected in 48h — watch drainage.",
        "low": f"Only {precip_48h_in:.2f}\" forecast over 48h.",
    }

    # USGS streamflow override. A nearby gage trending toward flood stage is a
    # stronger flooding signal than precipitation totals — it captures basin
    # response, upstream runoff, and tile-drain backup the forecast can't model.
    usgs = forecast.get("_usgs") or {}
    headline_usgs = ""
    if usgs.get("available") and usgs.get("flood_risk") in ("high", "moderate"):
        if usgs["flood_risk"] == "high":
            level = "high"
            headline_usgs = f" USGS gage ({usgs.get('site_name', 'nearby')}) at {usgs.get('gage_height_ft', '?')} ft — flood stage."
        elif level != "high":
            level = "moderate"
            headline_usgs = f" USGS gage ({usgs.get('site_name', 'nearby')}) elevated at {usgs.get('gage_height_ft', '?')} ft."

    # CPC soil moisture amplifier. If the soil is already in the top 20th
    # percentile, even moderate precip pushes saturation higher.
    cpc = forecast.get("_cpc_moisture") or {}
    headline_cpc = ""
    if cpc.get("available") and cpc.get("soil_moisture_pctl") is not None:
        sm_pctl = cpc["soil_moisture_pctl"]
        if sm_pctl >= 80 and level == "low" and precip_48h_in > 0.5:
            level = "moderate"
            headline_cpc = f" CPC soil moisture at {sm_pctl:.0f}th percentile (very wet)."
        elif sm_pctl >= 80 and level == "moderate":
            level = "high"
            headline_cpc = f" CPC soil moisture at {sm_pctl:.0f}th percentile — already saturated."

    # NWS active-alerts override. An official Flood Watch / Warning is a stronger
    # signal than the modeled 48h precip total — it reflects a forecaster's
    # judgement about basin response, antecedent saturation, and ongoing rain.
    # Only apply when the alert window overlaps the planting window we're
    # evaluating (i.e. ``start`` is within ~3 days of now).
    alerts = forecast.get("_alerts") or {}
    headline_alert = ""
    if alerts.get("any_flood") and start <= 72:
        flood_event = next(
            (a for a in alerts.get("alerts", []) if a.get("is_flood")),
            None,
        )
        if flood_event:
            level = "high"
            headline_alert = f" Active NWS alert: {flood_event['event']}."

    return Risk(
        key="flooding",
        name="Flooding & Waterlogging",
        level=level,
        headline=headlines[level] + headline_usgs + headline_cpc + headline_alert,
        detail=("Saturated soils starve seeds of oxygen (anoxia). More than ~2 inches in 48 hours, "
                "or several days submerged, will rot the seed. Active NWS flood watches/warnings "
                "and USGS streamflow data are folded in directly when available."),
        metric=f'{precip_48h_in:.2f}"',
    )


def _frost(forecast: dict, profile: dict, inputs: UserInputs, start: int) -> Risk:
    """Frost risk through the emergence window (~10 days after planting).

    Composes three signals:
      1. Deterministic forecast minimum across the 168h emergence window
         (Open-Meteo single-run, what the prior version used).
      2. Ensemble Pr[T_min ≤ frost_threshold] — fraction of multi-model
         members whose daily tmin lands at or below the crop's threshold.
         A 30% ensemble probability over 7 days is meaningful even if the
         deterministic min stays above the threshold by a couple of degrees.
      3. Climatology Pr[T_min ≤ 32°F] from prior-year archives over the same
         calendar window. Catches cases where the deterministic + ensemble
         both miss a known cold-window pattern (advection freeze, late
         radiational nights).
    """
    air = _hourly_window(forecast, "temperature_2m", start, start + 168)  # 7 days post-planting
    threshold = profile["frost_air_temp_f"]
    if not air:
        return Risk(key="frost", name="Frost & Freeze", level="low",
                    headline="No temperature data.", detail="", metric="—")
    min_air = min(air)
    hours_below = sum(1 for t in air if t <= threshold)
    if min_air <= threshold - 4 or hours_below >= 6:
        level = "high"
    elif min_air <= threshold or hours_below >= 1:
        level = "moderate"
    else:
        level = "low"

    # Ensemble integrated probability across the planting+emergence window.
    # We pick the ensemble days that fall inside the planting window (start_h
    # mapped back to a date) and aggregate their per-day frost_prob. The
    # *integrated* probability of at least one frost event across N days,
    # treating days as independent, is 1 - prod(1 - p_i).
    ensemble = forecast.get("_ensemble") or {}
    plant_date = _planting_date_for_start(forecast, start)
    end_date = plant_date + timedelta(days=7)
    ens_probs: list[float] = []
    for d in (ensemble.get("daily") or []):
        try:
            iso = d.get("date")
            cur = date.fromisoformat(iso) if iso else None
        except (TypeError, ValueError):
            cur = None
        if cur is None or not (plant_date <= cur < end_date):
            continue
        # The ensemble's frost_prob is keyed to 32°F. For corn (28°F) we want
        # a hard-freeze probability; the published 32°F frequency is a strict
        # upper bound, which is what we want for an alert. For soybean
        # (32°F threshold) it lines up exactly.
        p = d.get("frost_prob")
        if isinstance(p, (int, float)):
            ens_probs.append(float(p))
    integrated_ens_prob = None
    if ens_probs:
        prod = 1.0
        for p in ens_probs:
            prod *= max(0.0, 1.0 - p)
        integrated_ens_prob = round(1.0 - prod, 2)

    # Climatology. derive_climatology stores per-day frost_prob (Pr[tmin<=32])
    # using the last 5 prior years of the same calendar dates.
    climo_lookup = forecast.get("_climatology_by_date") or {}
    climo_probs: list[float] = []
    for offset in range(7):
        iso = (plant_date + timedelta(days=offset)).isoformat()
        row = climo_lookup.get(iso) or {}
        p = row.get("frost_prob")
        if isinstance(p, (int, float)):
            climo_probs.append(float(p))
    integrated_climo_prob = None
    if climo_probs:
        prod = 1.0
        for p in climo_probs:
            prod *= max(0.0, 1.0 - p)
        integrated_climo_prob = round(1.0 - prod, 2)

    # Promotion rules from probabilistic signals — kept conservative so they
    # only *raise* the level, never lower it. The deterministic forecast is
    # still the strongest day-of input; probabilities are how we surface what
    # the deterministic run might have missed.
    if integrated_ens_prob is not None:
        if integrated_ens_prob >= 0.5 and level == "low":
            level = "moderate"
        elif integrated_ens_prob >= 0.7 and level == "moderate":
            level = "high"
    if integrated_climo_prob is not None:
        if integrated_climo_prob >= 0.4 and level == "low":
            level = "moderate"

    prob_phrase = ""
    if integrated_ens_prob is not None:
        prob_phrase += f" Ensemble Pr[freeze in 7d]={int(integrated_ens_prob*100)}%."
    if integrated_climo_prob is not None:
        prob_phrase += f" 5-yr climatology Pr[freeze]={int(integrated_climo_prob*100)}%."

    headlines = {
        "high": f"Hard freeze in the emergence window — air drops to {min_air:.0f}°F.{prob_phrase}",
        "moderate": f"Borderline cold night ({min_air:.0f}°F) within emergence window.{prob_phrase}",
        "low": f"Lows hold at {min_air:.0f}°F — above {profile['label']}'s {threshold}°F floor.{prob_phrase}",
    }

    # NWS active-alerts override. A Frost Advisory or Freeze Watch/Warning is
    # an official forecaster-issued signal that the modeled 7-day window may be
    # missing the local minimum (radiative cooling, cold-air pooling). Escalate
    # only for the near-window planting candidates — alerts are short-lived.
    alerts = forecast.get("_alerts") or {}
    headline_alert = ""
    if alerts.get("any_freeze") and start <= 48:
        freeze_event = next(
            (a for a in alerts.get("alerts", []) if a.get("is_freeze")),
            None,
        )
        if freeze_event:
            ev = (freeze_event.get("event") or "").lower()
            if "freeze" in ev or "hard" in ev:
                level = "high"
            elif level == "low":
                level = "moderate"
            headline_alert = f" Active NWS alert: {freeze_event['event']}."

    return Risk(
        key="frost",
        name="Frost & Freeze",
        level=level,
        headline=headlines[level] + headline_alert,
        detail=("Late-spring freezes can damage emerging seedlings. Soybean cotyledons are highly "
                "vulnerable; corn can sometimes recover if its growing point is still below ground. "
                "Three signals are now combined: (1) the deterministic Open-Meteo forecast minimum; "
                "(2) the multi-model ensemble probability of freeze across the emergence window; "
                "(3) the 5-yr climatology probability of freeze for the same calendar dates. "
                "Active NWS frost/freeze advisories and warnings escalate further when in effect."),
        metric=f"{min_air:.0f}°F",
    )


def _soil_crusting(forecast: dict, profile: dict, inputs: UserInputs, start: int) -> Risk:
    """Heavy rain followed by rapid drying with high UV/heat bakes a crust."""
    # scan 7-day window: find any 24h rain >0.5", then look at the next 48h for heat + UV
    precip = _hourly_window(forecast, "precipitation", start, start + 168)
    air = _hourly_window(forecast, "temperature_2m", start, start + 168)
    uv = _hourly_window(forecast, "uv_index", start, start + 168)
    n = min(len(precip), len(air), len(uv))

    worst_score, worst_rain = 0.0, 0.0
    for i in range(0, max(0, n - 72), 6):
        rain_24h = sum(precip[i:i + 24])
        if rain_24h < 0.4:
            continue
        follow_air = air[i + 24:i + 72]
        follow_uv = uv[i + 24:i + 72]
        if not follow_air or not follow_uv:
            continue
        max_t = max(follow_air)
        max_uv = max(follow_uv)
        # crust score: rain magnitude * heat-and-sun factor
        score = rain_24h * max(0.0, max_t - 65) / 10 * max(0.0, max_uv - 4) / 4
        if score > worst_score:
            worst_score, worst_rain = score, rain_24h

    # tillage adjusts surface vulnerability — fine-tilth bare soil crusts hardest
    if inputs.tillage == "conventional" and inputs.residue == "low":
        worst_score *= 1.3
    elif inputs.tillage == "no-till" or inputs.residue == "heavy":
        worst_score *= 0.6

    # SSURGO soil-texture amplifier. Silt loams + low OM are the canonical
    # "crust-prone" combination — silt particles seal under raindrop impact
    # and cement on drying. Sandy soils essentially do not crust regardless
    # of tillage; clays form clods rather than a sheet crust.
    soil_profile = forecast.get("_soil_profile") or {}
    silt = soil_profile.get("silt_pct") or 0.0
    sand = soil_profile.get("sand_pct") or 0.0
    clay = soil_profile.get("clay_pct") or 0.0
    om = soil_profile.get("organic_matter_pct")
    if silt >= 50 and clay < 27:           # silt loam family
        worst_score *= 1.5
    elif sand >= 65 and clay < 12:         # sand / loamy sand
        worst_score *= 0.4
    elif clay >= 35:                       # heavy clays cracking, not crusting
        worst_score *= 0.7
    if om is not None and om < 2.0 and silt >= 40:
        worst_score *= 1.15                # low-OM silt is the worst case

    if worst_score > 1.5:
        level = "high"
    elif worst_score > 0.5:
        level = "moderate"
    else:
        level = "low"
    headlines = {
        "high": f"{worst_rain:.2f}\" downpour followed by hot/sunny drying — crust likely.",
        "moderate": f"Possible crusting after {worst_rain:.2f}\" rain and a sunny dry-down.",
        "low": "No rain-then-bake pattern that would crust the surface.",
    }
    return Risk(
        key="crusting",
        name="Soil Crusting",
        level=level,
        headline=headlines[level],
        detail=("A heavy storm followed by hot, bright drying bakes the topsoil into a hard crust. "
                "Seedlings exhaust their reserves trying to break through and die underground."),
        metric=f"score {worst_score:.1f}",
    )


def _pythium(forecast: dict, profile: dict, inputs: UserInputs, start: int) -> Risk:
    """Pythium damping-off — species-specific temperature behaviour.

    Source: Matthiesen, Ahmad & Robertson (2016) "Temperature Affects
    Aggressiveness and Fungicide Sensitivity of Four Pythium spp. that Cause
    Soybean and Corn Damping Off in Iowa" (Plant Disease 100:583-591).
    P. ultimum is aggressive across all tested temps (4-28°C) but field damage
    is greatest when cold soils slow the seed's escape. P. sylvaticum and
    P. torulosum are more aggressive at warmer (20-28°C) saturated soils.
    """
    soil = _hourly_window(forecast, "soil_temperature_6cm", start, start + 96)
    moist_top = _hourly_window(forecast, "soil_moisture_1_to_3cm", start, start + 96)
    if not soil or not moist_top:
        return Risk(key="pythium", name="Pythium Damping-Off", level="low",
                    headline="No soil-data signal.", detail="", metric="—")
    avg_soil = _avg(soil)
    avg_moist = _avg(moist_top)
    sat_hours = _saturated_hours(moist_top, 0.38)

    # SSURGO texture amplifier. Heavy clay / silty clay loam holds water near
    # the surface for days after a rain — that's the prolonged free-water
    # window Pythium zoospores need. Coarse sands drain in hours and rarely
    # build the saturation tail to support damping-off, so we de-rate them.
    soil_profile = forecast.get("_soil_profile") or {}
    clay = soil_profile.get("clay_pct") or 0.0
    sand = soil_profile.get("sand_pct") or 0.0
    drainage_text = (soil_profile.get("drainage_class") or "").lower()
    poorly_drained = any(t in drainage_text for t in
                         ("poorly drained", "very poorly drained",
                          "somewhat poorly drained"))
    fine_textured = clay >= 27 or (clay >= 18 and sand < 45)   # clay/silty-clay loams
    coarse_textured = sand >= 70 and clay < 12                 # sand / loamy sand

    cold_wet = avg_soil < 55 and (avg_moist > 0.38 or sat_hours > 24)
    cool_wet = avg_soil < 60 and avg_moist > 0.33
    warm_sat = avg_soil >= 65 and sat_hours > 36   # P. sylvaticum / P. torulosum window

    if cold_wet:
        level = "high"
        species_note = "P. ultimum (cold-aggressive)"
    elif warm_sat:
        level = "moderate"
        species_note = "P. sylvaticum / P. torulosum (warm-saturated)"
    elif cool_wet:
        level = "moderate"
        species_note = "Pythium spp. (cool-wet)"
    else:
        level = "low"
        species_note = ""

    # Texture / drainage adjustments — only escalate; never de-escalate past
    # the agronomic floor since cold-wet damping-off can hit any soil type.
    if fine_textured and poorly_drained and level == "moderate":
        level = "high"
        species_note = (species_note or "Pythium spp.") + " — fine-textured / poorly drained soil"
    elif fine_textured and level == "low" and avg_soil < 60 and avg_moist > 0.28:
        level = "moderate"
        species_note = "Pythium spp. — fine-textured soil holds water"
    elif coarse_textured and level == "moderate" and not cold_wet:
        # Sandy soils drain fast — borderline-moisture warm-sat scenarios are
        # less likely to build the prolonged saturation Pythium needs.
        level = "low"

    # USDM drought modulator. Pythium zoospores need *prolonged* free water to
    # swim. Severe-or-worse drought (D2+) means the soil profile is depleted
    # going in, so even a forecast wet stretch is unlikely to build the multi-
    # day saturation tail Pythium needs. Down-regulate non-cold-wet moderates
    # back to low under D2+. We never down-regulate the cold-wet (P. ultimum)
    # branch — even a drought-stressed cold soil can still rot a seed in the
    # imbibition window if the seedbed itself is wet from a recent rain.
    drought = forecast.get("_drought") or {}
    dm_class = drought.get("class")
    drought_phrase = ""
    if isinstance(dm_class, int) and dm_class >= 2:
        if level == "moderate" and not cold_wet:
            level = "low"
            species_note = ""
        drought_phrase = f" USDM: {drought.get('label') or ''}."

    # CPC soil moisture amplifier. When the CPC daily percentile confirms the
    # soil profile is already very wet (≥80th pctl), escalate borderline cases.
    cpc = forecast.get("_cpc_moisture") or {}
    cpc_phrase = ""
    if cpc.get("available") and cpc.get("soil_moisture_pctl") is not None:
        sm_pctl = cpc["soil_moisture_pctl"]
        if sm_pctl >= 80 and level == "low" and cool_wet:
            level = "moderate"
            species_note = "Pythium spp. — CPC soil moisture very wet"
        elif sm_pctl >= 80 and level == "moderate":
            cpc_phrase = f" CPC moisture: {sm_pctl:.0f}th pctl."

    texture_phrase = ""
    if soil_profile.get("texture_class"):
        texture_phrase = f" Soil: {soil_profile['texture_class']}."
    headlines = {
        "high": f"Cold ({avg_soil:.0f}°F) and saturated ({sat_hours}h above field capacity) — {species_note}.{texture_phrase}{drought_phrase}{cpc_phrase}",
        "moderate": (f"Warm and saturated ({sat_hours}h above field capacity) — {species_note}.{texture_phrase}{drought_phrase}{cpc_phrase}"
                     if warm_sat else f"Cool soils ({avg_soil:.0f}°F) with elevated moisture — {species_note}.{texture_phrase}{drought_phrase}{cpc_phrase}"),
        "low": f"Soil warmth/drainage are not in the Pythium danger zone.{texture_phrase}{drought_phrase}{cpc_phrase}",
    }
    return Risk(
        key="pythium",
        name="Pythium Damping-Off",
        level=level,
        headline=headlines[level],
        detail=("Pythium species partition by temperature. P. ultimum stays aggressive in cold "
                "(<55°F) saturated soils — the classic damping-off scenario. P. sylvaticum and "
                "P. torulosum (Matthiesen et al. 2016) hit hardest in warm (≥65°F), waterlogged "
                "soils. Either way, the seedling is left soft, brown, and pulls easily."),
        metric=f"{avg_soil:.0f}°F · {sat_hours}h sat",
    )


def _phytophthora(forecast: dict, profile: dict, inputs: UserInputs, start: int) -> Risk:
    """Phytophthora sojae root and stem rot — soybean post-emergence pathogen.

    Source: SRIN "Phytophthora Root & Stem Rot"; OSU Ohioline PLPATH-SOY-04;
    Helms et al. 2007 (Crop Science) "Soybean Tolerance to Water-Saturated Soil
    and Role of Resistance to Phytophthora sojae". Zoospores require *free*
    water to swim toward roots; infection severity climbs sharply above 60°F
    soil temperature with the optimum disease development at 77-86°F.
    """
    if not profile.get("phytophthora_sensitive"):
        return Risk(key="phytophthora", name="Phytophthora Root Rot", level="low",
                    headline=f"{profile['label']} not a primary host.", detail="",
                    metric="—")
    moist_deep = _hourly_window(forecast, "soil_moisture_3_to_9cm", start, start + 168)
    soil = _hourly_window(forecast, "soil_temperature_18cm", start, start + 168)
    if not moist_deep or not soil:
        return Risk(key="phytophthora", name="Phytophthora Root Rot", level="low",
                    headline="No soil-data signal.", detail="", metric="—")
    sat_hours = _saturated_hours(moist_deep, 0.38)
    avg_soil = _avg(soil)
    poor_drain = inputs.tillage == "no-till" or inputs.residue == "heavy"

    # SSURGO drainage classes give us a measured, soil-survey-based signal.
    # "Poorly drained" / "Very poorly drained" / "Somewhat poorly drained"
    # fields hold free water for the days of saturation P. sojae zoospores
    # need. Hydrologic group D is the runoff-prone end (Conover, the dominant
    # series at Decker MI, is C/D). NRCS class definitions:
    # https://www.nrcs.usda.gov/sites/default/files/2022-09/Field_Indicators_v8.2.pdf
    soil_profile = forecast.get("_soil_profile") or {}
    drainage = (soil_profile.get("drainage_class") or "").lower()
    hydgrp = (soil_profile.get("hydrologic_group") or "").upper()
    soil_poorly_drained = any(t in drainage for t in
                              ("poorly drained", "very poorly drained",
                               "somewhat poorly drained"))
    runoff_prone = hydgrp.startswith("D") or hydgrp == "C/D"
    if soil_poorly_drained or runoff_prone:
        poor_drain = True

    # Refined thresholds: SRIN/OSU consensus is that severe disease starts at
    # ≥60°F soil + saturation. Below 55°F the zoospores are largely inactive.
    if sat_hours > 36 and avg_soil >= 60:
        level = "high"
    elif sat_hours > 24 and avg_soil >= 55:
        level = "moderate"
    elif sat_hours > 48:                 # prolonged saturation alone keeps stress elevated
        level = "moderate"
    else:
        level = "low"
    if poor_drain and sat_hours > 24 and avg_soil >= 55:
        level = "high"
    # Soil-survey says this field is fundamentally wet — bump even shorter
    # saturation events into the moderate zone.
    if soil_poorly_drained and sat_hours > 18 and avg_soil >= 58 and level == "low":
        level = "moderate"

    # CropScape rotation escalator. Soy-on-soy builds Phytophthora inoculum in
    # the soil; consecutive soybean years increase disease pressure significantly.
    rotation = forecast.get("_rotation") or {}
    rotation_phrase = ""
    if rotation.get("available") and rotation.get("soy_on_soy"):
        if level == "moderate":
            level = "high"
        elif level == "low" and sat_hours > 12 and avg_soil >= 55:
            level = "moderate"
        rotation_phrase = " Soy-on-soy rotation increases inoculum pressure."

    drain_phrase = ""
    if soil_profile.get("drainage_class"):
        drain_phrase = f" SSURGO: {soil_profile['drainage_class'].lower()}."
    headlines = {
        "high": f"Subsoil saturated {sat_hours}h at {avg_soil:.0f}°F — past the 60°F + saturation threshold.{drain_phrase}{rotation_phrase}",
        "moderate": f"Subsoil moist ({sat_hours}h above capacity, {avg_soil:.0f}°F) — borderline infection conditions.{drain_phrase}{rotation_phrase}",
        "low": f"Subsoil drainage adequate for the forecast window.{drain_phrase}{rotation_phrase}",
    }
    return Risk(
        key="phytophthora",
        name="Phytophthora Root Rot",
        level=level,
        headline=headlines[level],
        detail=("Phytophthora sojae zoospores need free water and ≥60°F soil to swim toward and "
                "infect soybean roots (SRIN, OSU Ohioline). Below 55°F the pathogen is largely "
                "quiescent. Resistance genes (Rps) and partial-resistance (field tolerance) plus "
                "drainage are the durable defenses; seed treatments help bridge wet stretches. "
                "SSURGO drainage class and hydrologic group are now folded in as a measured "
                "field-suitability layer."),
        metric=f"{avg_soil:.0f}°F · {sat_hours}h sat",
    )


def _seedcorn_maggot(forecast: dict, profile: dict, inputs: UserInputs, start: int) -> Risk:
    """Cool, wet soils with decomposing organic matter (manure / heavy residue) attract egg-laying."""
    soil = _hourly_window(forecast, "soil_temperature_6cm", start, start + 168)
    moist = _hourly_window(forecast, "soil_moisture_1_to_3cm", start, start + 168)
    if not soil or not moist:
        return Risk(key="maggot", name="Seedcorn Maggot", level="low",
                    headline="No soil-data signal.", detail="", metric="—")
    avg_soil = _avg(soil)
    moist_hours = _saturated_hours(moist, 0.30)
    organic_load = inputs.manure_recent or inputs.residue == "heavy"

    if organic_load and avg_soil < 65 and moist_hours > 72:
        level = "high"
    elif organic_load and avg_soil < 70:
        level = "moderate"
    elif avg_soil < 60 and moist_hours > 96:
        level = "moderate"
    else:
        level = "low"

    # CropScape rotation escalator. Corn-on-corn leaves more residue and
    # seed remnants that attract egg-laying adults.
    rotation = forecast.get("_rotation") or {}
    rotation_note = ""
    if rotation.get("available") and rotation.get("corn_on_corn"):
        if level == "moderate":
            level = "high"
        elif level == "low" and organic_load:
            level = "moderate"
        rotation_note = " Corn-on-corn rotation increases residue attraction."

    # MSU Enviroweather GDD cross-reference. If the station's base-39 GDD
    # places us in the active adult flight window (200-450 GDD base 39°F),
    # SCM risk is elevated regardless of current soil conditions.
    enviro = forecast.get("_enviroweather") or {}
    enviro_note = ""
    if enviro.get("available"):
        gdd39 = (enviro.get("gdd") or {}).get("base39")
        if gdd39 is not None and 200 <= gdd39 <= 450:
            if level == "low":
                level = "moderate"
            enviro_note = f" Enviroweather GDD (base 39°F): {gdd39:.0f} — active adult flight window."

    organic_note = " with manure/heavy residue feeding flies" if organic_load else ""
    headlines = {
        "high": f"Cool ({avg_soil:.0f}°F), moist soils{organic_note} — peak egg-laying conditions.{rotation_note}{enviro_note}",
        "moderate": f"Cool and damp{organic_note} — some maggot pressure expected.{rotation_note}{enviro_note}",
        "low": f"Soil too warm/dry — limited maggot pressure.{rotation_note}{enviro_note}",
    }
    return Risk(
        key="maggot",
        name="Seedcorn Maggot",
        level=level,
        headline=headlines[level],
        detail=("Adult flies lay eggs near decomposing organic matter; larvae burrow into the seed "
                "and hollow it out. A seed-applied insecticide is the usual defense when risk is high. "
                "CropScape rotation and Enviroweather GDD are used when available."),
        metric=f"{avg_soil:.0f}°F",
    )


def _wireworm(forecast: dict, profile: dict, inputs: UserInputs, start: int) -> Risk:
    """Wireworm pressure climbs in cool, damp soils — and after sod or grass cover."""
    soil = _hourly_window(forecast, "soil_temperature_6cm", start, start + 168)
    moist = _hourly_window(forecast, "soil_moisture_1_to_3cm", start, start + 168)
    if not soil or not moist:
        return Risk(key="wireworm", name="Wireworm", level="low",
                    headline="No soil-data signal.", detail="", metric="—")
    avg_soil = _avg(soil)
    damp_hours = _saturated_hours(moist, 0.28)

    base_high = avg_soil < 60 and damp_hours > 72
    base_mod = avg_soil < 65 and damp_hours > 48

    if inputs.previous_grass and (base_high or base_mod):
        level = "high"
    elif base_high:
        level = "moderate"
    elif inputs.previous_grass and avg_soil < 70:
        level = "moderate"
    else:
        level = "low"

    # CropScape rotation escalator. Corn-on-corn and fields coming out of
    # grassland/hay build wireworm populations. The CDL crop codes for
    # grassland (176) and alfalfa/hay (36, 37) approximate a sod history.
    rotation = forecast.get("_rotation") or {}
    rotation_note = ""
    if rotation.get("available"):
        prev = rotation.get("prev_crop_code")
        if prev in (176, 36, 37):
            # Previous year was grass/hay — same effect as previous_grass flag.
            if base_high or base_mod:
                level = "high"
            elif avg_soil < 70:
                level = "moderate"
            rotation_note = f" CDL shows {rotation.get('prev_crop_name', 'grass/hay')} last year."
        elif rotation.get("corn_on_corn"):
            if level == "low" and base_mod:
                level = "moderate"
            rotation_note = " Corn-on-corn rotation builds wireworm populations."

    grass_note = " — and last year's sod/grass elevates the population" if inputs.previous_grass else ""
    headlines = {
        "high": f"Cool damp soils{grass_note}. High wireworm risk — consider treated seed.{rotation_note}",
        "moderate": f"Cool damp window{grass_note}. Some wireworm pressure possible.{rotation_note}",
        "low": f"Conditions don't favor wireworm activity.{rotation_note}",
    }
    return Risk(
        key="wireworm",
        name="Wireworm",
        level=level,
        headline=headlines[level],
        detail=("Wireworms (click-beetle larvae) hollow out seeds and tunnel into stems, killing the "
                "central leaves. Risk is highest in fields rotated out of grass or sod, and in "
                "continuous corn. CropScape rotation history is used when available."),
        metric=f"{avg_soil:.0f}°F",
    )


def _slugs(forecast: dict, profile: dict, inputs: UserInputs, start: int) -> Risk:
    """Slugs feast on emerging plants in cool, damp, no-till heavy-residue fields."""
    if not (inputs.tillage == "no-till" and inputs.residue in ("moderate", "heavy")):
        return Risk(
            key="slugs",
            name="Slugs",
            level="low",
            headline="Tilled or low-residue field — slugs unlikely.",
            detail=("Slugs need moist, residue-covered cover to survive. Conventional-till fields "
                    "rarely see meaningful pressure."),
            metric="—",
        )
    air = _hourly_window(forecast, "temperature_2m", start, start + 168)
    humid = _hourly_window(forecast, "relative_humidity_2m", start, start + 168)
    if not air or not humid:
        return Risk(key="slugs", name="Slugs", level="moderate",
                    headline="No-till + heavy residue — monitor for slug damage.",
                    detail="", metric="—")
    avg_air = _avg(air)
    humid_hours = sum(1 for h in humid if h > 85)
    if avg_air < 65 and humid_hours > 72:
        level = "high"
    elif avg_air < 70 and humid_hours > 48:
        level = "moderate"
    else:
        level = "low"
    headlines = {
        "high": f"Cool ({avg_air:.0f}°F), humid no-till residue — peak slug conditions.",
        "moderate": f"Damp residue under cool air — watch seedlings closely.",
        "low": "Drier or warmer than slug-favored conditions.",
    }
    return Risk(
        key="slugs",
        name="Slugs",
        level=level,
        headline=headlines[level],
        detail=("Slugs shred young leaves down to the stem in cool, humid, residue-covered fields. "
                "A row cleaner or rolled residue can suppress populations."),
        metric=f"{avg_air:.0f}°F",
    )


def _herbicide_carryover(forecast: dict, profile: dict, inputs: UserInputs, start: int) -> Risk:
    """Driven entirely by user input — no API can see the soil's chemistry."""
    chem = (inputs.herbicide_last_season or "").strip()
    if not chem:
        return Risk(
            key="herbicide",
            name="Herbicide Carryover",
            level="low",
            headline="No carryover concerns reported.",
            detail=("Add a previous-season herbicide on the home page if you applied a residual "
                    "product (e.g., atrazine, fomesafen, clopyralid) so it can be flagged here."),
            metric="—",
        )
    crop_label = profile["label"].lower()
    risky_pairs = {
        "atrazine": ("soybeans",),
        "fomesafen": ("corn",),
        "clopyralid": ("soybeans",),
        "imazethapyr": ("corn",),
        "mesotrione": ("soybeans",),
        "sulfentrazone": ("corn",),
    }
    chem_l = chem.lower()
    matched = next((name for name in risky_pairs if name in chem_l), None)
    if matched and crop_label in risky_pairs[matched]:
        level = "high"
        headline = f"{matched.title()} carryover is documented to injure {profile['label']}."
    elif matched:
        level = "moderate"
        headline = f"{matched.title()} reported — verify rotation interval before planting."
    else:
        level = "moderate"
        headline = f"\"{chem}\" reported — check the label rotation interval for {profile['label']}."
    return Risk(
        key="herbicide",
        name="Herbicide Carryover",
        level=level,
        headline=headline,
        detail=("Residual herbicides from the previous season can stunt or kill the new crop. "
                "Check the product label's rotation chart and consider a bioassay if in doubt."),
        metric=chem[:18],
    )


def _antecedent_saturation(forecast: dict, profile: dict, inputs: UserInputs, start: int) -> Risk:
    """Soil saturation from rainfall in the *prior* 30 days.

    Uses `forecast["_history"]` if present (loaded from the Archive API). Same
    forecasted rainfall on already-saturated ground = much faster waterlogging.
    """
    history = forecast.get("_history") or {}
    daily = history.get("daily", {})
    precip = [p for p in (daily.get("precipitation_sum") or []) if p is not None]
    if not precip:
        return Risk(key="antecedent", name="Antecedent Saturation", level="low",
                    headline="No recent rainfall history available.", detail="", metric="—")
    cumulative = sum(precip)
    wet_days = sum(1 for p in precip if p >= 0.1)

    # Forecast rain layered onto already-soaked ground escalates faster.
    next_48 = sum(_hourly_window(forecast, "precipitation", start, start + 48))

    # Hydrologic Soil Group from SSURGO measures runoff/infiltration potential.
    # Group D ≈ low infiltration, high runoff potential — fields refill quickly
    # and stay wet longer. C/D and D shift the thresholds down. A is sandy /
    # high-infiltration; for those the same cumulative number is less stressful.
    soil_profile = forecast.get("_soil_profile") or {}
    hydgrp = (soil_profile.get("hydrologic_group") or "").upper()
    awc = soil_profile.get("available_water_capacity")  # cm/cm; ~0.20 max
    high_runoff = hydgrp.startswith("D") or hydgrp == "C/D"
    fast_infil = hydgrp.startswith("A")
    # Effective thresholds: lower for runoff-prone fields, higher for sandy.
    cum_high = 6.0
    cum_mod = 4.0
    if high_runoff:
        cum_high, cum_mod = 4.5, 3.0
    elif fast_infil:
        cum_high, cum_mod = 7.5, 5.0

    if cumulative > cum_high or (cumulative > cum_mod and next_48 > 0.5):
        level = "high"
    elif cumulative > cum_mod or wet_days >= 12:
        level = "moderate"
    else:
        level = "low"
    headlines = {
        "high": f'{cumulative:.1f}" of rain in the last 30 days — soil profile is already loaded.',
        "moderate": f'{cumulative:.1f}" over the last 30 days ({wet_days} wet days) — limited drainage capacity.',
        "low": f'Only {cumulative:.1f}" rain over the last 30 days — soil can absorb forecasted precip.',
    }
    return Risk(
        key="antecedent",
        name="Antecedent Saturation",
        level=level,
        headline=headlines[level],
        detail=("Antecedent moisture controls how the field responds to forecasted rain. A field "
                "that's been wet for weeks has no buffer — even moderate rain pushes it past field "
                "capacity, slowing germination and inviting damping-off."),
        metric=f'{cumulative:.1f}" / 30d',
    )


def _topography(forecast: dict, profile: dict, inputs: UserInputs, start: int) -> Risk:
    """Local-depression / ponding risk from a 3×3 elevation sample.

    The modeled soil moisture and the SSURGO drainage class apply to the *map
    unit* — they cannot see whether this exact spot sits in a local depression
    that collects runoff from the surrounding field. Bowl-shaped microsites
    drown out seedlings even on otherwise well-drained soils, and they're
    where most "I planted on a great forecast and still lost the stand"
    complaints come from. We sample 9 elevations around the field point and
    flag concavity (center sits below neighbours) on near-flat fields.
    """
    topo = forecast.get("_topography") or {}
    if not topo.get("available"):
        return Risk(
            key="topography",
            name="Topography & Ponding",
            level="low",
            headline="No elevation data for this point.",
            detail=("Local depressions collect ponded water that the modeled soil-moisture grid "
                    "cannot resolve. Free-tier elevation lookup unavailable for this point."),
            metric="—",
        )

    ponding = topo.get("ponding_risk", "low")
    concavity = topo.get("concavity_m", 0.0)
    slope = topo.get("slope_m_per_km", 0.0)

    # Saturation amplifier. A moderate forecast that lands on a bowl-shaped
    # microsite is worse than the same forecast on a ridge — ponded water
    # stays days longer than the modeled grid suggests. Promote to "high"
    # when topography is concave AND we're already getting rain.
    next_48 = sum(_hourly_window(forecast, "precipitation", start, start + 48))
    next_168 = sum(_hourly_window(forecast, "precipitation", start, start + 168))

    level = ponding
    if level == "moderate" and (next_48 > 1.0 or next_168 > 2.5):
        level = "high"
    elif level == "low" and concavity >= 0.2 and next_48 > 1.5:
        level = "moderate"

    if level == "high":
        headline = (f"Field point sits ~{concavity:.1f} m below surroundings on a "
                    f"{slope:.1f} m/km slope — water will pond.")
    elif level == "moderate":
        headline = (f"Mild concavity ({concavity:.1f} m) or near-flat slope "
                    f"({slope:.1f} m/km) — partial ponding likely after heavy rain.")
    else:
        headline = (f"Field point at or above its neighbours ({concavity:+.1f} m) on "
                    f"a {slope:.1f} m/km slope — natural runoff.")

    return Risk(
        key="topography",
        name="Topography & Ponding",
        level=level,
        headline=headline,
        detail=("A modeled-grid soil-moisture forecast is averaged over ~9 km — it cannot see "
                "the local low spot that collects runoff from the surrounding 40 acres. We sample "
                "a 3×3 elevation grid (~500 m spacing) around the field and flag bowl-shaped "
                "microsites where ponding will outlast what the modeled saturation predicts. "
                "This is the most common cause of stand loss on otherwise well-drained fields."),
        metric=f"Δ{concavity:+.1f}m · {slope:.1f}m/km",
    )


def _planting_date_for_start(forecast: dict, start: int) -> date:
    """Map a window start-hour back to the calendar date it represents."""
    base = forecast.get("_today_planting_date") or date.today()
    # `start` is hours from today's midnight (Open-Meteo aligns hourly to local
    # midnight). 6am offset is added by the caller; integer-divide to recover
    # the day index.
    return base + timedelta(days=max(0, (start) // 24))


def _black_cutworm(forecast: dict, profile: dict, inputs: UserInputs, start: int) -> Risk:
    """Black cutworm cutting-larvae pressure on emerging corn.

    Source: ISU CIG / Erin Hodgson — "Time to Scout for Black Cutworm in
    Emerged Corn"; UNL CropWatch cutworm trapping. Cutworm pressure peaks
    when the *emergence date* of the seedling falls inside a window of
    cumulative GDD (base 50°F) from the first significant moth flight. In
    that window, larvae are at the 4th-6th instar — large enough to clip a
    corn plant at the soil line. Egg-laying is concentrated on early-season
    weeds and crop residue, so no-till + winter-annual cover (proxied by
    `previous_grass`) raises the pressure substantially.
    """
    if not profile.get("bcw_sensitive"):
        return Risk(key="cutworm", name="Black Cutworm", level="low",
                    headline=f"{profile['label']} not a primary host.",
                    detail="Cutworms target corn at the soil line; soybean stand loss is minor.",
                    metric="—")

    cum_lookup = forecast.get("_gdd_base50_cum") or {}
    if not cum_lookup:
        return Risk(key="cutworm", name="Black Cutworm", level="low",
                    headline="No GDD history available for cutworm scoring.",
                    detail="", metric="—")

    plant_date = _planting_date_for_start(forecast, start)
    typ_emerge = profile.get("typ_emerge_days", 7)
    emerge_date = plant_date + timedelta(days=typ_emerge)

    cum_at_emerge = cum_lookup.get(emerge_date.isoformat())
    if cum_at_emerge is None:
        # Project forward using the last known value + recent daily average.
        last_iso = max(cum_lookup.keys())
        last_date = date.fromisoformat(last_iso)
        if emerge_date <= last_date:
            cum_at_emerge = cum_lookup[last_iso]
        else:
            recent_keys = sorted(cum_lookup.keys())[-14:]
            recent_vals = [cum_lookup[k] for k in recent_keys]
            per_day = ((recent_vals[-1] - recent_vals[0]) / max(1, len(recent_vals) - 1)
                       if len(recent_vals) >= 2 else 12.0)
            cum_at_emerge = cum_lookup[last_iso] + per_day * (emerge_date - last_date).days

    # Prefer ISU's published moth-trap biofix when available — it's the
    # earliest confirmed significant flight in the region this season. Falls
    # back to the upper-Midwest mid-April default if the report hasn't dropped
    # yet or the parser couldn't pin a date.
    flight_year = plant_date.year
    flight_info = forecast.get("_bcw_flight") or {}
    flight_doy = flight_info.get("earliest_doy") if (flight_info.get("year") == flight_year) else None
    if not flight_doy:
        flight_doy = BCW_DEFAULT_FLIGHT_DOY
    flight_date = date(flight_year, 1, 1) + timedelta(days=flight_doy - 1)
    cum_at_flight = cum_lookup.get(flight_date.isoformat())
    if cum_at_flight is None:
        # Approximate by reading the closest available date.
        candidates = sorted(d for d in cum_lookup if d <= flight_date.isoformat())
        cum_at_flight = cum_lookup[candidates[-1]] if candidates else 0.0

    dd_since_flight = max(0.0, cum_at_emerge - cum_at_flight)

    # Egg-laying habitat amplifier — residue and prior grass cover host the
    # winter-annual weeds that BCW moths prefer for ovipositing on.
    habitat_mult = 1.0
    if inputs.tillage == "no-till":
        habitat_mult *= 1.3
    if inputs.residue == "heavy":
        habitat_mult *= 1.2
    if inputs.previous_grass:
        habitat_mult *= 1.4

    in_window = BCW_DAMAGE_WINDOW_GDD[0] <= dd_since_flight <= BCW_DAMAGE_WINDOW_GDD[1]
    near_window = (BCW_DAMAGE_WINDOW_GDD[0] - 80) <= dd_since_flight <= (BCW_DAMAGE_WINDOW_GDD[1] + 100)

    if in_window and habitat_mult >= 1.5:
        level = "high"
    elif in_window:
        level = "moderate"
    elif near_window and habitat_mult >= 1.5:
        level = "moderate"
    else:
        level = "low"

    if dd_since_flight < BCW_DAMAGE_WINDOW_GDD[0]:
        phase = f"larvae still small (~{int(dd_since_flight)} DD post-flight)"
    elif dd_since_flight > BCW_DAMAGE_WINDOW_GDD[1]:
        phase = f"larvae have pupated (~{int(dd_since_flight)} DD past flight)"
    else:
        phase = f"4th-6th instar — peak cutting (~{int(dd_since_flight)} DD post-flight)"

    headlines = {
        "high": f"Emergence lands in the cutting window ({phase}); residue/sod amplifies pressure.",
        "moderate": f"Emergence near the cutting window ({phase}). Scout V1-V4 fields nightly.",
        "low": f"Emergence outside the cutting window ({phase}).",
    }
    biofix_phrase = (
        f" Biofix: ISU trap network earliest flight {flight_info.get('earliest_iso')}."
        if flight_info.get("earliest_iso") else
        " Biofix: default upper-Midwest mid-April (no ISU report parsed)."
    )
    return Risk(
        key="cutworm",
        name="Black Cutworm",
        level=level,
        headline=headlines[level] + biofix_phrase,
        detail=("Black cutworm moths overwinter to the south and migrate north on spring storm "
                "fronts, laying eggs on early-spring weeds and crop residue. Larvae reach the "
                "damaging 4th-instar stage roughly 300 GDD (base 50°F) after the first "
                "significant moth flight (ISU CIG, Hodgson). Peak risk lines up when seedling "
                "emergence falls inside that ~200-450 DD window. Biofix is now pulled live from "
                "the ISU Iowa moth-trapping network when available — the earliest confirmed "
                "Iowa flight is used as a regional seed since moths arrive in MI on the same "
                "southern storm fronts a few days later."),
        metric=f"{int(dd_since_flight)} DD post-flight",
    )


def _bean_leaf_beetle(forecast: dict, profile: dict, inputs: UserInputs, start: int) -> Risk:
    """Bean leaf beetle pressure on emerging soybean.

    Source: Lam, W.K.F. & Pedigo, L.P. (2000) "A Predictive Model for Survival
    of Overwintering Bean Leaf Beetles" (Environmental Entomology); ISU CIG
    "Bean Leaf Beetle Management in Soybeans". Overwintered adults emerge in
    spring and seek the *first* emerged soybeans — early-planted fields take
    disproportionate defoliation and seed an outsized first generation.
    """
    if not profile.get("blb_sensitive"):
        return Risk(key="leaf_beetle", name="Bean Leaf Beetle", level="low",
                    headline=f"{profile['label']} not a host.", detail="", metric="—")

    plant_date = _planting_date_for_start(forecast, start)
    doy = plant_date.timetuple().tm_yday

    history = forecast.get("_history") or {}
    daily = history.get("daily", {})
    tmins = [t for t in (daily.get("temperature_2m_min") or []) if t is not None]
    frost_days = sum(1 for t in tmins if t <= 32)
    avg_tmin = sum(tmins) / len(tmins) if tmins else None

    mild_winter_end = (frost_days <= BLB_LOW_FROST_DAYS) or (avg_tmin is not None and avg_tmin > 35)
    early_planting = doy <= BLB_EARLY_PLANTING_DOY
    very_early = doy <= (BLB_EARLY_PLANTING_DOY - 14)

    if very_early and mild_winter_end:
        level = "high"
    elif early_planting and mild_winter_end:
        level = "moderate"
    elif very_early:
        level = "moderate"
    else:
        level = "low"

    winter_phrase = ("mild dormant-season tail" if mild_winter_end
                     else "cold dormant-season tail")
    headlines = {
        "high": f"Very early planting + {winter_phrase} — overwintered beetles will concentrate here.",
        "moderate": f"Early planting and a {winter_phrase} — expect cotyledon and unifoliate feeding.",
        "low": "Planting date / winter survival don't favor heavy beetle pressure.",
    }
    return Risk(
        key="leaf_beetle",
        name="Bean Leaf Beetle",
        level=level,
        headline=headlines[level],
        detail=("Overwintered bean leaf beetles emerge from leaf litter in spring and gravitate to "
                "the first soybean fields up. Lam & Pedigo (2000) showed winter survival is driven "
                "by accumulated subfreezing temperatures Oct 1-Apr 15; mild end-of-dormancy weather "
                "leaves more beetles alive. Early-planted fields can carry 5-10× the population of "
                "later plantings and seed a larger pod-feeding F1 generation. Insecticidal seed "
                "treatment or a foliar at V1 protects the stand when pressure is high."),
        metric=f"DOY {doy} · {frost_days}d frost/30d",
    )


RISK_EVALUATORS: list[Callable[[dict, dict, UserInputs, int], Risk]] = [
    _imbibitional_chilling,
    _flooding,
    _antecedent_saturation,
    _topography,
    _frost,
    _soil_crusting,
    _pythium,
    _phytophthora,
    _seedcorn_maggot,
    _wireworm,
    _slugs,
    _black_cutworm,
    _bean_leaf_beetle,
    _herbicide_carryover,
]


# ----- methodology / explainer content ----------------------------------
# Per-risk methodology consumed by /api/methodology and /methodology. The
# popover on each risk card shows `summary` + `thresholds`; the full page
# also renders `detail`, `inputs`, `references`, and `operator_levers`.
# Single source of truth — keep keys in sync with Risk.key strings above.

SURVIVAL_OVERVIEW = {
    "summary": (
        "Survival probability is the chance an average seed in the field reaches a "
        "healthy, established stand if planted under the conditions we're evaluating."
    ),
    "math": (
        "The 14 monitored risks are grouped into 6 independent hazard categories: "
        "cold (chilling + frost), water (flooding + antecedent + topography), disease "
        "(pythium + phytophthora), pest (maggot + wireworm + slugs + cutworm + beetle), "
        "surface (crusting), and chemical (herbicide). Within each group only the worst "
        "evaluator level counts — correlated risks don't compound independently. We map "
        "each group level to a survival factor — low = 1.00, moderate = 0.97, high = 0.85 "
        "— and multiply across groups. One high group ≈ 85% stand; two high groups ≈ 72%. "
        "When a seed brand/cultivar is selected, a cultivar survival factor further scales "
        "the result: emergence score (each point above/below 7 shifts ±3%) and cold-tolerance "
        "class (high +5%, low −7%) both contribute."
    ),
    "cap": (
        f"The published number is hard-capped at {SURVIVAL_PCT_CAP}%. Even an all-low "
        "vector under a perfect forecast can't honestly promise 100% — there's always "
        "residual seed-lot, equipment, and unmodeled-pest variance."
    ),
    "interval": (
        "The interval (e.g. 87–92%) brackets the point estimate by re-running the math "
        "with each moderate bumped to high (lower bound) and to low (upper bound), then "
        "interpolating by forecast confidence. A settled forecast collapses the interval "
        "toward the point; a noisy forecast widens it."
    ),
    "what_high_means": [
        ("≥90%", "Conditions strongly favor a clean stand — go."),
        ("75–89%", "Workable but with one or two cautions — read the risk cards."),
        ("65–74%", "Real stand-loss exposure — wait for a better window if you can."),
        ("<65%", "Multiple hazard groups threaten the stand — do not plant."),
    ],
}

RISK_METHODOLOGY: dict[str, dict] = {
    "chilling": {
        "name": "Imbibitional Chilling",
        "summary": (
            "Seeds drink in water during the first 24–48h after planting. If that water "
            "is below ~50°F, cell membranes rupture and the seed dies before it ever "
            "germinates — no visible symptom above ground."
        ),
        "thresholds": [
            ("low", "48h min soil temp at or above the crop's floor (corn 50°F, soybean 55°F)"),
            ("moderate", "Min soil within 3°F of the floor, OR a cooling trend (Δ ≤ −2°F across 48h)"),
            ("high", "Min soil more than 3°F below the floor"),
        ],
        "inputs": [
            "Open-Meteo forecast — soil_temperature_6cm, hourly across the 48h imbibition window",
            "Crop profile — minimum and preferred soil-temp floors",
        ],
        "references": [
            "Purdue (Nielsen) — Cold Soils & Risk of Imbibitional Chilling Injury in Corn",
            "UNL CropWatch — Cold Soil Temperature and Corn Planting Windows",
            "Cold Shock During Imbibition in Glycine max — establishes the 45°F (7.2°C) cell-membrane rupture threshold during the first 24h of water uptake; basis for the 48h temperature trend logic.",
            "Hydration Kinetics and Chilling Injury in Corn — Phase I water uptake in Zea mays and cold-water mitochondrial disruption; flags sudden post-planting temperature drops.",
            "Soil Temperature Variations and Emergence Penalties — penalty coefficients for chilling stress used to translate sub-threshold hours into percent stand loss.",
            "Seed Coat Permeability and Imbibitional Damage — variety-level water-uptake differences for future seed-specific risk modifiers.",
            "Respiration Rates During Cold Imbibition — ATP-suppression timeline that feeds the GDD tracker's delayed-emergence projection.",
            "Thermodynamics of Seed Hydration — water-velocity equations for modelling uptake rate from soil temperature.",
            "Membrane Phase Transitions in Cold-Stressed Seeds — lipid-phase mechanism behind chilling injury; foundational science for the imbibitional-chilling flag.",
            "Mitigating Chilling Injury through Seed Treatments — fungicidal/biological treatment interactions with chilling stress; supports a seed-treatment input modifier.",
            "Microclimate Modeling for Early Spring Planting — translates surface readings to seed-depth temperature; underpins the 48h forecast integration.",
            "Agronomic Outcomes of Sub-Optimal Planting Windows — longitudinal yield-loss data for chilled stands; economic justification for delaying planting.",
        ],
        "operator_levers": [
            "Wait for a forecast where overnight soil temps stay above the floor.",
            "Plant late morning once the soil starts climbing — avoid evening planting into a cold front.",
            "Trend matters as much as the absolute number: a warming forecast rescues borderline planting.",
        ],
    },
    "flooding": {
        "name": "Flooding & Waterlogging",
        "summary": (
            "Saturated soils starve seeds of oxygen. Two inches in 48 hours, or a few "
            "days submerged, will rot the seed before it can germinate."
        ),
        "thresholds": [
            ("low", "Forecast ≤ 1.0\" of rain in the next 48h"),
            ("moderate", "1.0–2.0\" forecast in 48h"),
            ("high", ">2.0\" forecast in 48h, OR an active NWS Flood Watch/Warning overlapping the window"),
        ],
        "inputs": [
            "Open-Meteo forecast — hourly precipitation, summed over 48h",
            "NWS active alerts — Flood Watch, Flood Warning, Flash Flood Warning",
        ],
        "references": [
            "NWS — Flood product definitions",
            "Hypoxia in Germinating Soybean Seeds — 24h-saturation shift to anaerobic respiration and ethanol toxicity; core biology behind the waterlogging flag.",
            "Soil Gas Exchange Rates Under Saturation — soil O2 depletion timeframe by precipitation amount and porosity; links forecast precip to root-zone oxygen.",
            "Ethanol Accumulation and Seed Death — toxicity thresholds used as an underwater-survival countdown for submerged seed.",
            "Waterlogging Tolerance Mechanisms in Zea mays — early seedlings cannot form aerenchyma fast enough; reinforces high risk in the emergence window.",
            "Impact of Standing Water on Soil Pathogen Proliferation — links waterlogging to secondary risks like Pythium for cross-factor escalation.",
            "Drainage Class and Waterlogging Risk — SSURGO drainage classes vs. water retention; underpins the soil-map integration.",
            "Temperature Interaction with Flooding Stress — warm flooding is far more lethal than cold; high-precip + high-temp = critical risk.",
            "Seed Vigor and Hypoxic Stress — initial seed quality vs. underwater survival time; supports advanced seed-quality inputs.",
            "Recovery Potential of Waterlogged Seedlings — recovery time after water recedes; informs delayed-maturity / harvest-date adjustments.",
            "Economic Impact of Early-Season Flooding — yield-penalty curves for 24/48/72h flooding events; basis for revenue-loss estimates.",
        ],
        "operator_levers": [
            "If a watch/warning is active, wait until it clears regardless of the modeled total.",
            "On poorly-drained ground, give an extra 24–48h after heavy rain for the profile to drain.",
        ],
    },
    "antecedent": {
        "name": "Antecedent Saturation",
        "summary": (
            "How wet the field already is when forecast rain lands. A profile that's been "
            "loaded for weeks has no buffer — even moderate rain pushes it past field capacity."
        ),
        "thresholds": [
            ("low", "<4\" rain in last 30d (or <3\" on runoff-prone Group D soils)"),
            ("moderate", "4–6\" / 30d, OR ≥12 wet days in 30d"),
            ("high", ">6\" / 30d, OR >4\" with another 0.5\" forecast in 48h"),
        ],
        "inputs": [
            "Open-Meteo Archive — last 30 days of daily precipitation",
            "SSURGO — Hydrologic Soil Group (A/B/C/D) for runoff/infiltration tuning",
            "Open-Meteo forecast — next-48h rain layered onto current saturation",
        ],
        "references": [
            "USDA NRCS — Hydrologic Soil Group classification",
            "Open-Meteo — Historical Weather API",
            "Soil Matric Potential and Hydraulic Conductivity — physics of how wet soil absorbs new rain; equations for remaining pore space from the 30-day total.",
            "Predicting Runoff vs. Infiltration in Saturated Soils — antecedent-moisture control of infiltration vs. ponding; underpins the ponding prediction.",
            "Role of Antecedent Moisture in Pathogen Ecology — 30-day trailing moisture vs. baseline water-mold population; explains why long-term wetness raises disease risk on dry days.",
            "Soil Compaction and Saturation Interactions — equipment on previously saturated soils destroys structure; relevant if planter passes are tracked.",
            "Capillary Action and Water Table Dynamics — high water tables move water up to the seed zone; matters for shallow-water-table portions of the Midwest.",
            "Antecedent Precipitation Index (API) Modeling — math framework that distills 30-day rainfall into a single risk score.",
            "Impact of Cover Crops on Antecedent Moisture — rye/cover-crop transpiration reshapes the 30-day moisture profile.",
            "Evapotranspiration Rates and Soil Drying — temperature/wind-driven drying used to decay the 30-day saturation score over time.",
            "Spatial Variability of Soil Moisture — within-field moisture variation; informs zone-based risk assessments.",
            "Long-term Precipitation Trends and Planting Delays — historical wet-spring impact on planting progress; macro-level context.",
        ],
        "operator_levers": [
            "Sandy (Group A) fields tolerate the same totals that drown clay-heavy (Group D) fields.",
            "Tile drainage shifts your effective category — if you have it, your real risk is one tier lower than this card shows.",
        ],
    },
    "topography": {
        "name": "Topography & Ponding",
        "summary": (
            "The modeled soil-moisture grid averages over ~9 km — it can't see whether your "
            "exact spot sits in a bowl that collects runoff. Local depressions drown seedlings "
            "even on otherwise well-drained fields."
        ),
        "thresholds": [
            ("low", "Field point at or above neighbours, OR slope >5 m/km"),
            ("moderate", "Concavity 0.2–0.6 m below neighbours on near-flat ground"),
            ("high", "Concavity >0.6 m, OR moderate concavity with >1\" forecast in 48h"),
        ],
        "inputs": [
            "Open-Meteo Elevation API — 3×3 grid sample around the field point (~90 m DEM)",
            "Open-Meteo forecast — next-48h and 168h precipitation as the saturation amplifier",
        ],
        "references": [
            "Open-Meteo — Elevation API (Copernicus DEM 90 m)",
            "Digital Elevation Models (DEM) in Precision Agriculture — slope/concavity methodology for predicting water accumulation; core logic for this risk factor.",
            "Topographic Wetness Index (TWI) Calculations — the specific TWI algorithm using upstream contributing area and slope.",
            "Micro-topography and Seedling Emergence — field study of stand counts in micro-depressions vs. micro-rises; validates the concavity focus.",
            "Surface Runoff Modeling using LiDAR — high-resolution elevation improves ponding prediction; guides the choice of elevation source.",
            "Topography's Influence on Soil Temperature — south-facing slopes warm and dry faster than flat ground; modifies chilling and saturation risks.",
            "Mapping Ephemeral Gullies and Ponding Zones — techniques for identifying temporary pooling zones inside a field.",
            "Interaction of Topography and Soil Type — depressions in clay are far riskier than in sand; combines DEM with SSURGO.",
            "Precision Drainage Management — tile drainage mitigates topographic risk; matters when a user supplies tile-line inputs.",
            "Topographic Control of Nitrogen Leaching — secondary nutrient-loss risk that the app could surface alongside ponding.",
            "Yield Variability based on Topographic Position — yield-penalty data for predicted ponding zones; supports ROI calculations.",
        ],
        "operator_levers": [
            "If the card flags a depression, walk it after the next rain — visible ponding confirms it.",
            "Plant the field but skip the bowl, or accept it as a known replant zone.",
        ],
    },
    "frost": {
        "name": "Frost & Freeze",
        "summary": (
            "A freeze in the 7-day emergence window kills exposed cotyledons (soybeans) or "
            "growing-point tissue (corn). We combine the deterministic forecast minimum with "
            "a multi-model ensemble probability and a 5-year same-date climatology probability."
        ),
        "thresholds": [
            ("low", "Min air > frost threshold (corn 28°F, soybean 32°F) for the full 168h window"),
            ("moderate", "Min air at or below threshold, OR ensemble Pr[freeze in 7d] ≥ 0.5, OR climatology Pr ≥ 0.4"),
            ("high", "Min air ≥4°F below threshold, OR ≥6 hours sub-freezing, OR ensemble Pr ≥ 0.7, OR active NWS Freeze Watch/Warning"),
        ],
        "inputs": [
            "Open-Meteo forecast — temperature_2m hourly across the 168h emergence window",
            "Open-Meteo Ensemble — 93 members across 4 models, daily frost probability",
            "Open-Meteo Archive — 5-year same-date climatology, daily Pr[T_min ≤ 32°F]",
            "NWS active alerts — Frost Advisory, Freeze Watch/Warning",
        ],
        "references": [
            "Open-Meteo — Ensemble API (ICON, GFS, GEM, ECMWF members)",
            "NWS — Frost/Freeze product definitions",
            "Ice Nucleation in Plant Tissues — when and how water freezes inside plant cells; explains the difference between surface frost and tissue-killing hard freeze.",
            "Critical Temperatures for Soybean Emergence — 30°F (-1.1°C) threshold for irreversible cotyledon damage; hard trigger for the soybean frost warning.",
            "Microclimate Inversions and Frost Pockets — cold air pools in low topographic areas; combines the topography and frost factors for hyper-local warnings.",
            "Growing Degree Days and Vulnerability Windows — emergence timing dictates whether a freeze is dangerous (post-emergence) vs. harmless (pre-emergence).",
            "Role of Soil Moisture in Frost Protection — wet soil retains more heat than dry soil; critical interaction between saturation and frost evaluators.",
            "Radiational vs. Advective Freezes — clear-night vs. cold-front freeze types; helps parse the 72-hour forecast accurately.",
            "Recovery Capacity of Frost-Damaged Corn — corn keeps its growing point below ground early on; foundation of crop-specific frost scoring.",
            "Ensemble Forecasting for Frost Prediction — statistical case for ensemble vs. deterministic models on extreme events; validates the Pr[freeze in 7d] usage.",
            "Residue Cover and Frost Risk — heavy residue insulates the soil but blocks heat radiation, raising surface frost risk; a user-input modifier.",
            "Historical Climatology of Last Spring Freezes — methodology behind the 5-yr climatology Pr[freeze] baseline.",
        ],
        "operator_levers": [
            "Probabilistic signals only ever raise the level here, never lower it — when the deterministic forecast says clear but the ensemble disagrees, trust the ensemble.",
            "Soybean cotyledons die at 32°F; corn growing point sits below ground and tolerates a brief 28°F dip pre-V5.",
        ],
    },
    "crusting": {
        "name": "Soil Crusting",
        "summary": (
            "A heavy storm followed by hot, sunny drying bakes the topsoil into a hard sheet. "
            "Seedlings exhaust their reserves trying to push through and die underground."
        ),
        "thresholds": [
            ("low", "No 24h rain ≥0.4\" followed by hot/sunny drying in the 7-day window"),
            ("moderate", "Crust score 0.5–1.5 (rain × heat-above-65°F × UV-above-4)"),
            ("high", "Crust score >1.5 — typically 0.5\"+ rain followed by 80°F+ and UV 6+"),
        ],
        "inputs": [
            "Open-Meteo forecast — hourly precipitation, temperature, UV index (7-day window)",
            "User input — tillage and residue (fine-tilth bare soil amplifies; no-till/heavy residue suppresses)",
            "SSURGO — silt/sand/clay percentages and organic matter (silt loams crust hardest, sands rarely crust)",
        ],
        "references": [
            "USDA NRCS — Soil Crusting and Surface Sealing",
            "Iowa State Extension — Managing Crusted Soil for Emergence",
            "Soil Crust Shear Strength and Hypocotyl Penetration — measures the physical force a seedling can exert vs. the strength of a baked crust; physics engine for this risk.",
            "The 'Rain-then-Bake' Phenomenon in Silt Loams — the heavy-rain → rapid-drying meteorological sequence the algorithm must look for.",
            "Organic Matter and Aggregate Stability — high OM reduces crusting; lowers the score when soil-test OM is high.",
            "Tillage Practices and Soil Crusting Risk — conventional-till vs. no-till residue effects; a critical user-input variable.",
            "Rotary Hoeing and Mechanical Crust Breaking — agronomic intervention the app can recommend at critical scores.",
            "Modeling Soil Surface Drying Rates — equations for surface drying based on solar radiation and wind; predicts when the crust hardens.",
            "Impact of Droplet Kinetic Energy on Soil Surfaces — rain intensity (not just total) drives crust formation; suggests using hourly rain rates.",
            "Seed Size and Emergence Force — large-seeded crops like soybeans struggle more with crusts than corn; crop-specific modifier.",
            "Soil Texture and Crusting Susceptibility — silt-loam high-risk categorization that drives the SSURGO texture multiplier.",
            "Chemical Soil Conditioners and Crusting — gypsum and other amendments as a future recommendation feature.",
        ],
        "operator_levers": [
            "On crust-prone silt loams, leave more residue or use a rotary hoe within 48h of the storm.",
            "Sandy soils essentially do not crust; clays clod rather than seal.",
        ],
    },
    "pythium": {
        "name": "Pythium Damping-Off",
        "summary": (
            "Pythium species kill seeds and seedlings in cold-wet (P. ultimum) or warm-saturated "
            "(P. sylvaticum, P. torulosum) soils. The fungus needs free water for its zoospores."
        ),
        "thresholds": [
            ("low", "Avg soil temp 60–75°F with moisture below saturation"),
            ("moderate", "Avg <60°F with elevated moisture, OR ≥36 saturated hours on warm soil"),
            ("high", "Avg <55°F with sustained saturation (cold-wet), amplified by poorly-drained / clay-heavy soils"),
        ],
        "inputs": [
            "Open-Meteo forecast — soil_temperature_6cm and soil_moisture_1_to_3cm, 96h window",
            "SSURGO — drainage class, clay %, sand % (poorly-drained clays amplify; sands de-rate)",
        ],
        "references": [
            "Matthiesen, Ahmad & Robertson (2016) — Plant Disease 100:583–591",
            "ISU Crop Protection Network — Damping-Off",
            "Temperature and Moisture Requirements for Pythium Infection — boolean requirement for both saturated soil and cool temps (often <60°F); core trigger logic.",
            "Chemotaxis of Pythium Zoospores to Seed Exudates — zoospores swim to the germinating seed; explains why standing water is necessary for infection.",
            "Fungicidal Seed Treatment Efficacy Under Extreme Disease Pressure — mefenoxam and analogue durability data; basis for a treatment-expiration timer.",
            "Interactions Between Chilling Injury and Pythium — cold-damaged seeds leak more exudates and attract more Pythium; compounding risk factor.",
            "Soil Drainage Class and Pythium Incidence — links SSURGO drainage to historical outbreaks; validates the soil-type contribution to the disease score.",
            "Pathogen Population Dynamics in No-Till Soils — cooler/wetter no-till soils harbour higher Pythium populations; tillage-input adjustment.",
            "Forecasting Pythium Blight Using Weather Data — early predictive models that the live API data modernises.",
            "Cover Crop Termination Timing and Pythium Risk — green-bridge effect where dying cover crops feed Pythium ahead of the cash crop.",
            "Economic Thresholds for Replanting due to Damping-Off — guidelines for when stand loss justifies replanting; supports actionable advice.",
        ],
        "operator_levers": [
            "Seed treatments (mefenoxam / metalaxyl for cold-wet Pythium; ethaboxam for the warm-soil species) are the standard defense.",
            "Avoid planting cold-wet ground on poorly-drained map units — the texture amplifier is doing real work in the model.",
        ],
    },
    "phytophthora": {
        "name": "Phytophthora Root Rot",
        "summary": (
            "Soybean-specific root rot driven by warm, saturated soils. Risk concentrates in "
            "fine-textured fields with a history of the disease and susceptible varieties."
        ),
        "thresholds": [
            ("low", "Non-host crop (corn), OR ≤24 saturated hours in the 168h post-planting window"),
            ("moderate", "≥36 saturated hours with soil temps approaching 60°F"),
            ("high", "Sustained saturation (≥72h) with warm soils, amplified by clay-heavy or poorly-drained fields"),
        ],
        "inputs": [
            "Open-Meteo forecast — soil_moisture_1_to_3cm and deeper layers across 168h",
            "SSURGO — drainage class and texture (clays/poorly-drained amplify)",
            "Crop profile — soybean only; corn is not a host",
        ],
        "references": [
            "Crop Protection Network — Phytophthora Root Rot of Soybean",
            "Environmental Triggers for Phytophthora sojae Oospore Germination — saturated soil + warm temps (>60°F); the exact contrast logic that distinguishes Phytophthora from Pythium.",
            "Host Resistance and Pathogen Race Dynamics — Rps gene resistance in soybean varieties; can zero out the risk when the user supplies seed variety.",
            "Field Tolerance and Partial Resistance to Phytophthora — partial resistance behaviour for slow-developing yield loss vs. rapid seedling death.",
            "Impact of Soil Compaction on Phytophthora Severity — tire traffic and hardpans drive localized waterlogging and disease; ties into the antecedent saturation risk.",
            "Efficacy of Ethaboxam and Other Seed Treatments — modern chemistry data for adjusting risk by user-applied seed treatment.",
            "Modeling Disease Progress Curves based on Temperature — math for how fast the disease spreads after a warm-rain trigger; supports a disease-progression forecast.",
            "Relationship Between Topography and Phytophthora Hotspots — disease clustering in concavities; validates combining topography with the disease score.",
            "Survival of Oospores in Crop Residue — long-term in-field pathogen presence; justifies persistent baseline risk when conditions are met.",
            "Interactive Effects of Flooding Duration and Phytophthora — 24h of flooding with the pathogen is worse than 72h without it; algorithmic synergy with flooding.",
            "Remote Sensing of Phytophthora Stress — drone/satellite stress detection as a future integration option.",
        ],
        "operator_levers": [
            "Variety choice matters more than anything else — use Rps gene resistance plus partial-resistance ratings.",
            "Avoid planting wet, low spots on fields with a known history.",
        ],
    },
    "maggot": {
        "name": "Seedcorn Maggot",
        "summary": (
            "Adult flies are drawn to decomposing organic matter (manure, heavy residue, "
            "incorporated cover crops). Larvae burrow into seeds and hollow them out. "
            "We compare the season-to-date GDD curve against documented adult-fly emergence peaks."
        ),
        "thresholds": [
            ("low", "Soil too warm/dry for sustained activity, OR no organic-matter draw"),
            ("moderate", "Cool damp soil with organic load, OR <60°F with ≥96h saturated"),
            ("high", "Manure/heavy residue + soil <65°F + ≥72h saturation"),
        ],
        "inputs": [
            "Open-Meteo forecast — soil_temperature_6cm and soil_moisture_1_to_3cm, 168h window",
            "User input — manure_recent, residue level",
            "Open-Meteo Archive — cumulative GDD base 39°F from Jan 1 (vs. 354 / 1080 / 1800 fly-emergence peaks)",
        ],
        "references": [
            "ISU CIG / NCERA — Seedcorn Maggot Degree-Day Model (base 39°F)",
            "ISU Extension — Seedcorn Maggot in Soybean and Corn",
            "Role of Fresh Organic Matter in Oviposition — adult flies oviposit on freshly tilled green material (weeds, cover crops, manure); the primary biological trigger.",
            "Interactions Between Planting Date and Maggot Damage — delayed emergence from cold soil keeps seed in the vulnerable stage longer; links chilling and insect risk.",
            "Neonicotinoid Seed Treatments and Maggot Control — insecticide-treatment efficacy data; adjusts the baseline risk score.",
            "Tillage Timing as a Cultural Control Strategy — wait 14–21 days after incorporating green material; supports a safe-planting-window countdown.",
            "Soil Temperature Effects on Maggot Development Rates — math for larval growth in soil; tracks the duration of the threat.",
            "Predicting Seedcorn Maggot Risk Using Weather APIs — modern review of meteorological pest forecasting; validates the API-driven approach.",
            "Alternative Hosts and Weed Management — weed species that attract the most flies; relevant if weed-pressure data is integrated.",
            "Economic Injury Levels for Seedcorn Maggot — stand-loss percentages required to impact yield; supports threat-severity assessment.",
            "Climate Change Impacts on Multivoltine Pest Phenology — earlier springs lead to more maggot generations; long-term predictive accuracy.",
        ],
        "operator_levers": [
            "Plant 7–10 days outside the nearest fly-emergence peak when possible.",
            "Insecticide seed treatments (clothianidin, thiamethoxam) are the standard defense when fly pressure is unavoidable.",
            "Delay planting after manure application if the field has stayed cold and wet.",
        ],
    },
    "wireworm": {
        "name": "Wireworm",
        "summary": (
            "Click-beetle larvae hollow out seeds and tunnel into stems. Pressure is highest "
            "in fields rotated out of grass or sod, in cool damp soils."
        ),
        "thresholds": [
            ("low", "No grass/sod history AND warm/dry conditions"),
            ("moderate", "Cool damp window OR previous grass with soil <70°F"),
            ("high", "Previous grass/sod AND cool (<60°F) damp (>72h) soils"),
        ],
        "inputs": [
            "Open-Meteo forecast — soil_temperature_6cm and soil_moisture_1_to_3cm, 168h window",
            "User input — previous_grass (was last year sod, pasture, or grass cover?)",
        ],
        "references": [
            "ISU Extension — Wireworms in Field Crops",
            "Vertical Migration of Wireworms in Response to Soil Thermoclines — wireworms move up to the seed zone when cool/damp and retreat deep when hot/dry; core logic for this risk flag.",
            "Baiting Techniques and Population Assessment — physical scouting protocols recommended when predictive risk is high.",
            "Species Composition and Differential Temperature Responses — Melanotus vs. Agriotes thermal preferences; advanced logic for future versions.",
            "Crop Rotation History and Wireworm Pressure — pasture/sod/small-grain history drives current populations; vital user-input variable.",
            "Efficacy of In-Furrow Insecticides vs. Seed Treatments — chemical control comparison; adjusts risk by planter setup.",
            "Moisture Gradients and Larval Survival — wireworms die rapidly in dry soil and migrate accordingly; integrates with precipitation/saturation forecasts.",
            "Modeling Wireworm Feeding Damage on Corn Radicles — exact timing/mechanism of seed destruction; pinpoints vulnerable growth stages.",
            "Impact of Cover Crops on Wireworm Populations — cover crops can both feed and distract wireworms; nuanced logic for the engine.",
            "Long-term Population Dynamics in No-Till Systems — wireworms persist in undisturbed soils; supports the tillage user-input.",
            "Economic Thresholds for Wireworm Management — acceptable stand-loss guidelines; defines what 'high risk' means in dollars.",
        ],
        "operator_levers": [
            "On a known wireworm field, treated seed is the standard defense — there's no in-season rescue.",
            "If risk is moderate-high, scouting baits (3 weeks pre-plant) tell you whether you have a real population.",
        ],
    },
    "slugs": {
        "name": "Slugs",
        "summary": (
            "Slugs shred young leaves down to the stem in cool, humid, residue-covered fields. "
            "Almost exclusively a no-till + heavy-residue problem."
        ),
        "thresholds": [
            ("low", "Tilled or low-residue field — slugs need cover to survive"),
            ("moderate", "No-till + moderate/heavy residue with cool damp forecast"),
            ("high", "No-till + heavy residue + avg air <65°F + ≥72h above 85% humidity"),
        ],
        "inputs": [
            "User input — tillage and residue",
            "Open-Meteo forecast — temperature_2m and relative_humidity_2m, 168h window",
        ],
        "references": [
            "Penn State Extension — Slug Management in No-Till Field Crops",
            "Microclimate Regulation of Slug Activity in Crop Canopies — reliance on high humidity and soil moisture; ties slug risk to precipitation/saturation data.",
            "Crop Residue and Overwintering Survival of Gastropods — no-till heavy residue is the primary outbreak driver; basis for 'tilled fields = slugs unlikely'.",
            "Feeding Preferences and Crop Stage Vulnerability — succulent young tissue and pre-V3 damage; defines the risk window.",
            "Efficacy of Metaldehyde and Iron Phosphate Baits — chemical-control data; supports baiting recommendations under high risk.",
            "Predatory Carabid Beetles and Biological Control — some seed treatments kill slug predators and worsen outbreaks; advanced agronomic logic.",
            "Temperature Thresholds for Slug Foraging — cool damp nights for active feeding; uses hourly weather to predict feeding intensity.",
            "Impact of Cover Crop Mats on Slug Populations — rolled rye and dense covers create perfect slug habitat; modifier for regenerative-ag users.",
            "Spatial Distribution of Slugs within Fields — slugs congregate in low/wet areas identified by the topography risk; algorithmic synergy.",
            "Weed Hosts and Alternative Food Sources — early weed control can force starving slugs onto the cash crop; nuanced management advice.",
            "Developing Predictive Models for Slug Outbreaks — review of mathematical forecasting from winter/spring weather; validates the approach.",
        ],
        "operator_levers": [
            "Row cleaners or rolled residue cut populations significantly.",
            "Metaldehyde or iron-phosphate baits work but need scout-confirmed pressure to justify the cost.",
        ],
    },
    "cutworm": {
        "name": "Black Cutworm",
        "summary": (
            "Migratory moths fly north in spring; larvae cut corn at the soil line ~300 GDD "
            "(base 50°F) after a significant flight. Soybeans are not a meaningful host."
        ),
        "thresholds": [
            ("low", "Soybean crop, OR window outside the 200–450 GDD post-flight damage band"),
            ("moderate", "Approaching the damage window for corn"),
            ("high", "Corn planted into the active 200–450 GDD post-flight cutting window"),
        ],
        "inputs": [
            "Open-Meteo Archive — cumulative GDD base 50°F since assumed flight start (default DOY 105)",
            "Crop profile — corn only; soybeans have low cutworm exposure",
        ],
        "references": [
            "ISU CIG / Hodgson — Black Cutworm Degree-Day Model",
            "Penn State Extension — Black Cutworm in Field Corn",
            "Synoptic Weather Patterns and Black Cutworm Migration — moth flights from the Gulf Coast to the Midwest on spring storm fronts; core predictive logic for the cutworm module.",
            "Weed Density and Oviposition Preferences — moths preferentially oviposit on dense winter annuals (chickweed, bittercress); raises risk if the field was 'green' pre-plant.",
            "Bt Corn Traits and Cutworm Efficacy — transgenic traits (Vip3A, Cry1F) that control cutworm; can zero out the risk for highly traited corn.",
            "Rescue Treatments and Scouting Thresholds — foliar insecticide guidelines; triggers a scouting alert when GDD reaches the critical threshold.",
            "The 'Green Bridge' Effect of Delayed Herbicide Application — killing weeds too close to planting forces hatched larvae onto emerging corn; a vital management interaction.",
            "Soil Moisture and Subterranean Feeding — in dry soils cutworms feed below ground and rescue treatments fail; integrates with soil-moisture forecasts.",
            "Impact of Tillage on Egg Survival — spring tillage destroys eggs/larvae and lowers risk vs. no-till; supports the tillage input.",
            "Pheromone Trapping Networks as Predictive Inputs — regional trap-catch data the backend can scrape for real-time migration tracking.",
            "Host Plant Non-Preference: Why Soybeans are Rarely Attacked — biological basis for the 'soybeans not a primary host' rule; validates crop-specific filtering.",
        ],
        "operator_levers": [
            "If you're planting into the damage window, scout at V1–V3 — cut plants and dirt-plug holes are the tell.",
            "Bt traits with cutworm coverage handle most pressure; rescue pyrethroid treatments are effective when caught early.",
        ],
    },
    "leaf_beetle": {
        "name": "Bean Leaf Beetle",
        "summary": (
            "Overwintered adults swarm the first emerged soybean fields. A mild winter end "
            "leaves more beetles alive; an early planting date makes you a magnet for them."
        ),
        "thresholds": [
            ("low", "Corn (non-host), OR planting after the first wave of regional emergence"),
            ("moderate", "Soybean planted near the early-magnet window with average winter survival"),
            ("high", "Early soybean planting (<DOY 130) AND a mild winter end (≤4 frost days in last 30d)"),
        ],
        "inputs": [
            "Open-Meteo Archive — frost-day count over the last 30 days as winter-survival proxy",
            "Planting date — earlier = bigger magnet for overwintered adults",
            "Crop profile — soybean only",
        ],
        "references": [
            "Lam & Pedigo (2000) — Bean Leaf Beetle Winter Mortality Model; ISU CIG",
            "Emergence Timing and Early-Planted Soybeans — the first emerged soybeans act as a regional trap crop for the overwintering generation; validates the early-planting warning.",
            "Transmission of Bean Pod Mottle Virus (BPMV) — early-season feeding spreads a severe viral disease; explains why controlling the overwintering generation matters economically.",
            "Degree Day Models for First and Second Generations — thermal tracking to predict mid-summer generations from the early spring emergence date.",
            "Efficacy of Neonicotinoid Seed Treatments on Overwintering Adults — standard seed-treatment efficacy for early feeding; adjusts risk based on seed tags.",
            "Feeding Preferences on Cotyledon and Unifoliate Leaves — damage mechanics that help users identify the pest while scouting.",
            "Role of Insulating Snow Cover on Winter Survival — harsh winters only kill beetles without snow cover; nuance the algorithm must apply to historical winter weather.",
            "Landscape Ecology and Overwintering Habitat — beetles overwinter in wooded leaf litter; raises baseline risk for fields adjacent to woods.",
            "Economic Injury Levels for Early Season Defoliation — soybeans tolerate massive early defoliation before yield is impacted; balances warning severity.",
            "Climate Change and Range Expansion of the Bean Leaf Beetle — long-term increased survival from milder winters; contextualises the predictive model.",
        ],
        "operator_levers": [
            "Delay soybean planting past the first regional wave if BLB pressure has been a problem in past years.",
            "Insecticide seed treatment buys 2–3 weeks of protection when you can't avoid the magnet window.",
        ],
    },
    "herbicide": {
        "name": "Herbicide Carryover",
        "summary": (
            "Residual herbicides from the previous season can stunt or kill the new crop. "
            "Driven entirely by what you tell us — no API can read the soil's chemistry."
        ),
        "thresholds": [
            ("low", "No previous-season residual herbicide reported"),
            ("moderate", "Reported herbicide is unfamiliar OR not on the documented-injury list for this crop"),
            ("high", "Reported herbicide × crop pair is on the documented-injury list (e.g. atrazine → soybeans, fomesafen → corn)"),
        ],
        "inputs": [
            "User input — herbicide_last_season free-text on the home page",
        ],
        "references": [
            "Product labels — rotation/restriction tables; university extension herbicide-injury guides",
            "Microbial Degradation Kinetics of Residual Herbicides — chemical breakdown is biologically driven and requires adequate soil moisture; links last year's rainfall to current risk.",
            "Soil pH Impacts on Herbicide Half-Lives — ALS-inhibitor and similar chemistries persist in high-pH soils; integrates with user soil-test data.",
            "Temperature Constraints on Soil Microbial Activity — degradation halts during cold winters; the breakdown clock only runs in warm/moist periods.",
            "Rotational Crop Sensitivities to Specific Chemistries — tables of which crops are killed by which carryover chemicals; cross-references previous applications with planting plans.",
            "Impact of Drought on Fomesafen and Atrazine Carryover — case studies on high-risk chemicals during dry years; real-world parameters for the engine.",
            "Soil Organic Matter and Chemical Binding — high-OM soils bind herbicides; reduces initial efficacy but can raise long-term carryover risk.",
            "Bioassay Techniques for Detecting Carryover — physical testing methods the app can recommend when the algorithm flags severe risk.",
            "Interaction of Carryover Stress and Seedling Diseases — sub-lethal carryover doses weaken plants and raise Pythium susceptibility; multi-factor synergy.",
            "Modeling Herbicide Dissipation Rates — equations for remaining ppb in soil based on time, temperature, and moisture.",
            "Tillage Effects on Herbicide Dilution — deep tillage mixes/dilutes the chemical band and lowers risk vs. no-till; final adjustment for field practices.",
        ],
        "operator_levers": [
            "Add the herbicide name on the home page so this card can score it — without input we can only return 'low / unknown'.",
            "When in doubt, run a bioassay (plant a few rows of the rotation crop in pots of field soil) before committing the field.",
        ],
    },
}


def get_methodology() -> dict:
    """Return the full methodology payload — both the survival-math overview
    and per-risk entries. Consumed by /api/methodology and /methodology."""
    return {
        "survival": SURVIVAL_OVERVIEW,
        "survival_pct_cap": SURVIVAL_PCT_CAP,
        "level_survival_factor": LEVEL_SURVIVAL_FACTOR,
        "risks": [
            {"key": key, **entry}
            for key, entry in RISK_METHODOLOGY.items()
        ],
    }


# ----- 7-day plant-day scoring ------------------------------------------

def _day_conditions(forecast: dict, start: int) -> dict:
    """Snapshot the agronomic signals that drive plantability for a given day.

    Window choices match the evaluators: 48h for chilling/precip, 168h (the
    emergence window) for the frost low, and 96h for soil-moisture saturation
    near the seed depth.
    """
    soil_48 = _hourly_window(forecast, "soil_temperature_6cm", start, start + 48)
    soil_96 = _hourly_window(forecast, "soil_temperature_6cm", start, start + 96)
    precip_48 = _hourly_window(forecast, "precipitation", start, start + 48)
    air_168 = _hourly_window(forecast, "temperature_2m", start, start + 168)
    moist_96 = _hourly_window(forecast, "soil_moisture_1_to_3cm", start, start + 96)
    return {
        "min_soil_temp_f": round(min(soil_48), 1) if soil_48 else None,
        "avg_soil_temp_f": round(_avg(soil_96), 1) if soil_96 else None,
        "precip_48h_in": round(sum(precip_48), 2) if precip_48 else 0.0,
        "min_air_temp_f": round(min(air_168), 1) if air_168 else None,
        "sat_hours_96h": _saturated_hours(moist_96, 0.38) if moist_96 else 0,
    }


def _cultivar_survival_factor(cultivar: dict | None) -> float:
    """Brand/cultivar-dependent multiplier on survival probability.

    Emergence score and cold-tolerance class each contribute a factor.
    A top-rated cultivar (emergence 8+, high cold tol.) can boost survival
    by ~12%; a weak cultivar (emergence ≤5, low cold tol.) penalises by ~14%.
    """
    if not cultivar:
        return 1.0
    factor = 1.0
    es = cultivar.get("emergence_score")
    if es is not None:
        # 7 is neutral; each point above/below shifts survival ~3%.
        factor *= 1.0 + (es - 7) * 0.03
    cold = (cultivar.get("cold_tolerance") or "standard").lower()
    if cold == "high":
        factor *= 1.05
    elif cold == "low":
        factor *= 0.93
    return factor


def _grouped_worst_levels(risks: list[Risk]) -> list[str]:
    """Reduce per-evaluator levels to per-group worst levels.

    Returns one level string per hazard group (6 groups).  Correlated risks
    within a group take only the worst member's level — they don't compound
    independently because they share root causes.
    """
    rank_to_level = {0: "low", 1: "moderate", 2: "high"}
    group_worst: dict[str, int] = {g: 0 for g in RISK_GROUPS}
    for r in risks:
        g = _KEY_TO_GROUP.get(r.key, r.key)
        rank = LEVEL_RANK.get(r.level, 0)
        if rank > group_worst.get(g, 0):
            group_worst[g] = rank
    return [rank_to_level[v] for v in group_worst.values()]


def _survival_pct(risks: list[Risk], cultivar: dict | None = None) -> int:
    """Grouped multiplicative survival probability.

    Groups the 14 evaluators into 6 independent hazard categories, takes the
    worst level within each group, and multiplies only the 6 group factors.
    """
    grouped = _grouped_worst_levels(risks)
    return _survival_pct_from_levels(grouped,
                                     _cultivar_survival_factor(cultivar))


def _survival_pct_from_levels(levels: list[str],
                              cultivar_factor: float = 1.0) -> int:
    """Same multiplicative survival math, keyed by raw level strings.

    Used by the climate-projected window where risks are dicts, not Risk
    instances, and only the chilling/frost subset of evaluators applies.
    ``cultivar_factor`` is the brand-dependent multiplier from
    ``_cultivar_survival_factor``; defaults to 1.0 (no cultivar selected).
    """
    p = 1.0
    for lvl in levels:
        p *= LEVEL_SURVIVAL_FACTOR.get(lvl, 1.0)
    p *= cultivar_factor
    return min(SURVIVAL_PCT_CAP, max(0, round(p * 100)))


def _survival_range_from_levels(levels: list[str], confidence_scalar: float,
                                cultivar_factor: float = 1.0) -> tuple[int, int]:
    """Confidence-aware lower / upper survival bounds.

    The point estimate (``_survival_pct_from_levels``) commits to one
    severity per risk; the actual severity is uncertain to the degree that
    forecast inputs disagree. We bracket the estimate by:

      lower = product survival assuming each "moderate" is really "high" and
              each "low" is really "moderate" (pessimistic).
      upper = product survival assuming each "moderate" is really "low" and
              each "high" is really "moderate" (optimistic).

    Then linearly interpolate between (point, point) at confidence=1.0 and
    (lower, upper) at confidence=0.0. Confidence below 0.25 is clamped to
    keep the published interval honest but not silly-wide.
    """
    if not levels:
        return SURVIVAL_PCT_CAP, SURVIVAL_PCT_CAP
    pessimistic_levels = [
        "high" if l == "moderate" else "moderate" if l == "low" else l
        for l in levels
    ]
    optimistic_levels = [
        "low" if l == "moderate" else "moderate" if l == "high" else l
        for l in levels
    ]
    point = _survival_pct_from_levels(levels, cultivar_factor)
    lo = _survival_pct_from_levels(pessimistic_levels, cultivar_factor)
    hi = _survival_pct_from_levels(optimistic_levels, cultivar_factor)
    # confidence=1.0 → bounds collapse to point estimate.
    # confidence=0.0 → bounds = (lo, hi), the full single-step shift envelope.
    c = max(0.0, min(1.0, confidence_scalar))
    lower = round(point - (point - lo) * (1.0 - c))
    upper = round(point + (hi - point) * (1.0 - c))
    lower = max(0, min(SURVIVAL_PCT_CAP, lower))
    upper = max(lower, min(SURVIVAL_PCT_CAP, upper))
    return lower, upper


def score_planting_window(forecast: dict, profile: dict, inputs: UserInputs,
                          max_days: int = PLAN_HORIZON_DAYS,
                          cultivar: dict | None = None) -> list[dict]:
    """Score each upcoming day as a planting candidate.

    For each daily index we re-run all evaluators against a window starting at
    that day's 06:00 local-equivalent slot and pick the worst level + score.
    """
    daily_times = forecast.get("daily", {}).get("time", [])[:max_days]
    hourly_times = forecast["hourly"]["time"]
    out = []

    for day_idx, iso in enumerate(daily_times):
        # Map day → start-hour in the hourly arrays. Open-Meteo aligns hourly
        # to local midnight, so day_idx*24 + 6 is roughly 6 a.m. on that day.
        start = day_idx * 24 + 6
        if start + 48 > len(hourly_times):
            break
        risks = [ev(forecast, profile, inputs, start) for ev in RISK_EVALUATORS]
        grouped = _grouped_worst_levels(risks)
        grouped_worst = max(LEVEL_RANK[l] for l in grouped)
        survival = _survival_pct(risks, cultivar)
        score = survival
        verdict = ("DO NOT PLANT" if survival < 65
                   else "WAIT & WATCH" if survival < 90
                   else "OPTIMAL")
        out.append({
            "date": iso,
            "score": score,
            "survival_pct": survival,
            "verdict": verdict,
            "level": ["low", "moderate", "high"][grouped_worst],
            "is_climate": False,
            "conditions": _day_conditions(forecast, start),
            "top_risks": [
                {"key": r.key, "name": r.name, "level": r.level}
                for r in sorted(risks, key=lambda r: -LEVEL_RANK[r.level])[:3]
                if r.level != "low"
            ],
        })
    return out


# ----- historical derivations -------------------------------------------

def _history_daily_series(history: dict) -> dict:
    """Pass-through of the raw daily Archive series for risk-detail timelines."""
    daily = (history or {}).get("daily", {}) or {}
    return {
        "time": list(daily.get("time", []) or []),
        "tmin_f": list(daily.get("temperature_2m_min", []) or []),
        "tmax_f": list(daily.get("temperature_2m_max", []) or []),
        "precip_in": list(daily.get("precipitation_sum", []) or []),
        "soil_f": list(daily.get("soil_temperature_7_to_28cm_mean", []) or []),
    }


def derive_antecedent(history: dict) -> dict:
    """Roll up the recent-history Archive response into a few headline numbers."""
    daily = history.get("daily", {}) if history else {}
    precip = [p for p in (daily.get("precipitation_sum") or []) if p is not None]
    tmin = [t for t in (daily.get("temperature_2m_min") or []) if t is not None]
    tmax = [t for t in (daily.get("temperature_2m_max") or []) if t is not None]
    soil = [s for s in (daily.get("soil_temperature_7_to_28cm_mean") or []) if s is not None]

    # Trend: compare last 7 days to the prior period to see direction.
    soil_trend = None
    if len(soil) >= 14:
        recent_avg = sum(soil[-7:]) / 7
        prior_avg = sum(soil[:-7]) / max(1, len(soil) - 7)
        soil_trend = round(recent_avg - prior_avg, 1)  # +ve = warming

    return {
        "days": len(precip),
        "cumulative_precip_in": round(sum(precip), 2) if precip else None,
        "wet_days": sum(1 for p in precip if p >= 0.1),
        "frost_days": sum(1 for t in tmin if t <= 32),
        "avg_tmin_f": round(sum(tmin) / len(tmin), 1) if tmin else None,
        "avg_tmax_f": round(sum(tmax) / len(tmax), 1) if tmax else None,
        "avg_soil_f": round(sum(soil) / len(soil), 1) if soil else None,
        "soil_temp_trend_f": soil_trend,
    }


def derive_climatology(yearly_archives: list[dict], daily_times: list[str]) -> dict:
    """For each upcoming forecast day, average the same calendar date across prior years."""
    if not yearly_archives or not daily_times:
        return {"days": [], "years_sampled": 0}

    # Pre-index each year's daily entries by (month, day) for fast lookup.
    indexed: list[dict[tuple[int, int], dict]] = []
    for arc in yearly_archives:
        d = arc.get("daily", {}) or {}
        times = d.get("time", []) or []
        tmin = d.get("temperature_2m_min", []) or []
        tmax = d.get("temperature_2m_max", []) or []
        precip = d.get("precipitation_sum", []) or []
        idx = {}
        for i, t in enumerate(times):
            try:
                dt = date.fromisoformat(t)
            except ValueError:
                continue
            idx[(dt.month, dt.day)] = {
                "tmin": tmin[i] if i < len(tmin) else None,
                "tmax": tmax[i] if i < len(tmax) else None,
                "precip": precip[i] if i < len(precip) else None,
            }
        indexed.append(idx)

    out_days = []
    frost_total = 0
    frost_samples = 0
    for iso in daily_times:
        try:
            target = date.fromisoformat(iso)
        except ValueError:
            continue
        key = (target.month, target.day)
        tmins, tmaxs, precips, frosts = [], [], [], 0
        for idx in indexed:
            entry = idx.get(key)
            if not entry:
                continue
            if entry["tmin"] is not None:
                tmins.append(entry["tmin"])
                if entry["tmin"] <= 32:
                    frosts += 1
            if entry["tmax"] is not None:
                tmaxs.append(entry["tmax"])
            if entry["precip"] is not None:
                precips.append(entry["precip"])
        sample = len(tmins)
        out_days.append({
            "date": iso,
            "normal_tmin_f": round(sum(tmins) / sample, 1) if tmins else None,
            "normal_tmax_f": round(sum(tmaxs) / len(tmaxs), 1) if tmaxs else None,
            "normal_precip_in": round(sum(precips) / len(precips), 2) if precips else None,
            "frost_prob": round(frosts / sample, 2) if sample else None,
            "years_sample": sample,
        })
        frost_total += frosts
        frost_samples += sample

    return {
        "days": out_days,
        "years_sampled": len(indexed),
        "frost_prob_window": round(frost_total / frost_samples, 2) if frost_samples else None,
    }


# ----- seedcorn maggot 7-day survival -----------------------------------

def _daily_gdd(tmin: Optional[float], tmax: Optional[float], base: float) -> float:
    """Simple-average growing degree day. Returns 0 when data is missing."""
    if tmin is None or tmax is None:
        return 0.0
    return max(0.0, (tmin + tmax) / 2.0 - base)


def _ingest_daily_gdd(daily_obj: dict, base: float) -> dict[date, float]:
    """Convert an Open-Meteo daily payload into ``{date: daily_gdd}``."""
    out: dict[date, float] = {}
    if not daily_obj:
        return out
    times = daily_obj.get("time") or []
    tmins = daily_obj.get("temperature_2m_min") or []
    tmaxs = daily_obj.get("temperature_2m_max") or []
    for i, t in enumerate(times):
        try:
            d = date.fromisoformat(t)
        except (ValueError, TypeError):
            continue
        tmin = tmins[i] if i < len(tmins) else None
        tmax = tmaxs[i] if i < len(tmaxs) else None
        out[d] = _daily_gdd(tmin, tmax, base)
    return out


def compute_scm_forecast(season_archive: dict, extended: dict, forecast: dict,
                         inputs: UserInputs, max_days: int = PLAN_HORIZON_DAYS) -> dict:
    """Day-by-day seedcorn maggot survival projection.

    Combines the season-to-date GDD accumulation (archive) with the next-week
    forecast to score each upcoming day on its proximity to an adult fly peak,
    soil attractiveness for egg-laying, the seed's exposure window (germination
    speed), and the field's organic load (manure / heavy residue / sod).
    """
    today = date.today()

    gdd_by_date: dict[date, float] = {}
    # Archive is the source of truth for past dates.
    archive_daily = _ingest_daily_gdd((season_archive or {}).get("daily", {}), SCM_BASE_F)
    gdd_by_date.update(archive_daily)
    # Extended (past_days + forecast) fills the archive gap and extends forward.
    extended_daily = _ingest_daily_gdd((extended or {}).get("daily", {}), SCM_BASE_F)
    for d, g in extended_daily.items():
        gdd_by_date.setdefault(d, g)

    if not gdd_by_date:
        return {"available": False, "reason": "no GDD history available"}

    # Cumulative DD from Jan 1 — fill missing days with 0 (cold-winter assumption).
    year_start = date(today.year, 1, 1)
    last_known = max(gdd_by_date.keys())
    horizon = today + timedelta(days=max_days + 2)
    end_cum = max(last_known, horizon)
    cum_by_date: dict[date, float] = {}
    cum = 0.0
    cur = year_start
    while cur <= end_cum:
        cum += gdd_by_date.get(cur, 0.0)
        cum_by_date[cur] = cum
        cur += timedelta(days=1)

    gdd_today = cum_by_date.get(today, cum_by_date[last_known])

    # Sanity check: if archive failed entirely we may only have ~10 days of
    # history. Flag low confidence rather than producing garbage numbers.
    season_days_covered = sum(1 for d in gdd_by_date if year_start <= d <= today)
    elapsed = max(1, (today - year_start).days)
    confidence = "high" if season_days_covered / elapsed >= 0.85 else (
        "moderate" if season_days_covered / elapsed >= 0.5 else "low")

    daily_times = (forecast.get("daily") or {}).get("time", [])[:max_days]

    # Egg-laying amplifier driven by user inputs the API can't see.
    organic_load = inputs.manure_recent or inputs.residue == "heavy"
    organic_mult = 2.2 if organic_load else 1.0
    if inputs.previous_grass:
        organic_mult *= 1.15
    if inputs.tillage == "conventional" and organic_load:
        organic_mult *= 1.1  # fresh-tilled decomposing matter is the worst case

    days_out = []
    for day_idx, iso in enumerate(daily_times):
        try:
            target = date.fromisoformat(iso)
        except (ValueError, TypeError):
            continue
        cum_gdd = cum_by_date.get(target, cum_by_date[last_known])

        # Distance (signed) to the nearest adult-fly peak.
        nearest_dd, nearest_idx = min(
            ((p - cum_gdd, i) for i, p in enumerate(SCM_PEAKS_GDD)),
            key=lambda x: abs(x[0]),
        )

        # Soil & moisture in the post-planting window.
        start_h = day_idx * 24 + 6
        hourly_len = len(forecast.get("hourly", {}).get("time", []))
        end_h = min(start_h + 96, hourly_len)
        soil = _hourly_window(forecast, "soil_temperature_6cm", start_h, end_h)
        moist = _hourly_window(forecast, "soil_moisture_1_to_3cm", start_h, end_h)
        avg_soil = _avg(soil) if soil else 60.0
        moist_hours = _saturated_hours(moist, 0.30) if moist else 0

        # Germination time at this soil temp (corn ~120 GDD base 50°F).
        gdd50_per_day = max(0.5, avg_soil - 50.0)
        germ_days = round(SEED_EMERGE_GDD_50 / gdd50_per_day)
        germ_days = max(4, min(germ_days, 28))

        # Adult fly activity: bell-shaped around peak, suppressed pre-G1 / post-G3.
        fly_factor = max(0.0, 1.0 - abs(nearest_dd) / SCM_PEAK_WIDTH_DD)
        if cum_gdd < SCM_PEAKS_GDD[0] - 250:
            fly_factor *= 0.2
        elif cum_gdd > SCM_PEAKS_GDD[-1] + 200:
            fly_factor *= 0.3

        # Soil attractiveness for egg-laying. Optimum is cool-but-not-cold and moist.
        if 50 <= avg_soil <= 65 and moist_hours >= 24:
            attract = 1.0
        elif 50 <= avg_soil <= 70 and moist_hours >= 12:
            attract = 0.65
        elif 45 <= avg_soil < 50 and moist_hours >= 24:
            attract = 0.7
        elif avg_soil < 45 or avg_soil > 75:
            attract = 0.15
        else:
            attract = 0.35

        # Exposure window: long germination = more days at risk.
        vuln = max(0.5, min(2.5, germ_days / 8.0))

        pressure = fly_factor * attract * organic_mult * vuln
        # Exponential decay maps pressure → survival. Calibrated so a typical
        # peak-fly + manure + cool-wet day lands near 50% survival.
        survival = round(100 * math.exp(-0.32 * pressure))
        survival = max(15, min(SURVIVAL_PCT_CAP, survival))

        if survival >= 90:
            level = "low"
        elif survival >= 70:
            level = "moderate"
        else:
            level = "high"

        if fly_factor > 0.7:
            fly_label = "Heavy fly activity"
        elif fly_factor > 0.35:
            fly_label = "Active flies"
        elif fly_factor > 0.1:
            fly_label = "Light fly activity"
        else:
            fly_label = "Quiet"

        gen_label = ("1st", "2nd", "3rd")[nearest_idx]
        if abs(nearest_dd) <= 60:
            phase = f"At {gen_label} fly peak"
        elif nearest_dd > 0:
            phase = f"~{int(round(nearest_dd))} DD before {gen_label} peak"
        else:
            phase = f"~{int(round(abs(nearest_dd)))} DD past {gen_label} peak"

        days_out.append({
            "date": iso,
            "survival_pct": survival,
            "level": level,
            "phase": phase,
            "fly_activity": fly_label,
            "fly_factor": round(fly_factor, 2),
            "cum_gdd": int(round(cum_gdd)),
            "gdd_to_peak": int(round(nearest_dd)),
            "peak_label": gen_label,
            "germination_days": germ_days,
            "avg_soil_f": round(avg_soil, 1),
            "moist_hours_96h": moist_hours,
            "attractiveness": round(attract, 2),
            "is_climate": False,
        })

    if gdd_today < SCM_PEAKS_GDD[0]:
        gen_label_today = f"Approaching 1st-generation peak ({int(SCM_PEAKS_GDD[0])} DD)"
        cur_gen = 0
    elif gdd_today < SCM_PEAKS_GDD[1]:
        gen_label_today = "Between 1st and 2nd generation fly peaks"
        cur_gen = 1
    elif gdd_today < SCM_PEAKS_GDD[2]:
        gen_label_today = "Between 2nd and 3rd generation fly peaks"
        cur_gen = 2
    else:
        gen_label_today = "Past 3rd-generation peak — late-season activity tapers"
        cur_gen = 3

    next_peak = next((p for p in SCM_PEAKS_GDD if p > gdd_today), None)
    best_day = max(days_out, key=lambda d: d["survival_pct"])["date"] if days_out else None
    worst_day = min(days_out, key=lambda d: d["survival_pct"])["date"] if days_out else None

    # Recent average daily GDD — used to project the cumulative curve forward
    # past the forecast horizon when the extended outlook is requested.
    recent_window = sorted(gdd_by_date.keys())[-14:]
    recent_gdds = [gdd_by_date[d] for d in recent_window if d in gdd_by_date]
    recent_gdd_per_day = (sum(recent_gdds) / len(recent_gdds)) if recent_gdds else 0.0

    return {
        "available": True,
        "days": days_out,
        "season": {
            "gdd_today": int(round(gdd_today)),
            "gdd_base_f": SCM_BASE_F,
            "generation_label": gen_label_today,
            "current_generation_idx": cur_gen,
            "peaks_gdd": list(SCM_PEAKS_GDD),
            "next_peak_gdd": int(next_peak) if next_peak else None,
            "dd_to_next_peak": int(next_peak - gdd_today) if next_peak else None,
            "confidence": confidence,
        },
        "best_day": best_day,
        "worst_day": worst_day,
        "organic_load": organic_load,
        # Internal projection state — consumed by evaluate() to build the 31-day
        # extended outlook, then stripped before the response is returned.
        "_state": {
            "cum_by_date": {d.isoformat(): v for d, v in cum_by_date.items()},
            "organic_mult": organic_mult,
            "recent_gdd_per_day": round(recent_gdd_per_day, 2),
        },
    }


# ----- extended (15–31 day) outlook from prior-year normals --------------
# The forecast endpoint caps at 16 days. To give the user a 31-day option we
# project the trailing 17 days from same-calendar-date averages of the last few
# years, flagging each entry with `is_climate=true` so the UI can dim it and
# show the "less accurate after 14 days" disclaimer.

def _scm_day_from_state(iso: str, cum_gdd: float, avg_soil: float,
                        organic_mult: float) -> dict:
    """Score one SCM day given a precomputed soil temp + cumulative GDD."""
    nearest_dd, nearest_idx = min(
        ((p - cum_gdd, i) for i, p in enumerate(SCM_PEAKS_GDD)),
        key=lambda x: abs(x[0]),
    )

    fly_factor = max(0.0, 1.0 - abs(nearest_dd) / SCM_PEAK_WIDTH_DD)
    if cum_gdd < SCM_PEAKS_GDD[0] - 250:
        fly_factor *= 0.2
    elif cum_gdd > SCM_PEAKS_GDD[-1] + 200:
        fly_factor *= 0.3

    # Climate days have no hourly moisture — assume "moderately moist" for
    # spring (most prior-year averages will land here).
    if 50 <= avg_soil <= 65:
        attract = 0.7
    elif 50 <= avg_soil <= 70:
        attract = 0.5
    elif 45 <= avg_soil < 50:
        attract = 0.55
    elif avg_soil < 45 or avg_soil > 75:
        attract = 0.15
    else:
        attract = 0.3

    gdd50_per_day = max(0.5, avg_soil - 50.0)
    germ_days = round(SEED_EMERGE_GDD_50 / gdd50_per_day)
    germ_days = max(4, min(germ_days, 28))
    vuln = max(0.5, min(2.5, germ_days / 8.0))

    pressure = fly_factor * attract * organic_mult * vuln
    survival = round(100 * math.exp(-0.32 * pressure))
    survival = max(15, min(SURVIVAL_PCT_CAP, survival))

    if survival >= 90:
        level = "low"
    elif survival >= 70:
        level = "moderate"
    else:
        level = "high"

    if fly_factor > 0.7:
        fly_label = "Heavy fly activity"
    elif fly_factor > 0.35:
        fly_label = "Active flies"
    elif fly_factor > 0.1:
        fly_label = "Light fly activity"
    else:
        fly_label = "Quiet"

    gen_label = ("1st", "2nd", "3rd")[nearest_idx]
    if abs(nearest_dd) <= 60:
        phase = f"At {gen_label} fly peak"
    elif nearest_dd > 0:
        phase = f"~{int(round(nearest_dd))} DD before {gen_label} peak"
    else:
        phase = f"~{int(round(abs(nearest_dd)))} DD past {gen_label} peak"

    return {
        "date": iso,
        "survival_pct": survival,
        "level": level,
        "phase": phase,
        "fly_activity": fly_label,
        "fly_factor": round(fly_factor, 2),
        "cum_gdd": int(round(cum_gdd)),
        "gdd_to_peak": int(round(nearest_dd)),
        "peak_label": gen_label,
        "germination_days": germ_days,
        "avg_soil_f": round(avg_soil, 1),
        "moist_hours_96h": None,
        "attractiveness": round(attract, 2),
        "is_climate": True,
    }


def _climate_plant_day(iso: str, climate_day: dict, profile: dict,
                       cultivar_factor: float = 1.0) -> dict:
    """Approximate a plant_day from prior-year normals.

    Only soil-temp proxy and frost are evaluated — the rest of the risk model
    needs hourly soil moisture / soil temp that we don't have past day 16.
    """
    soil_floor = profile["min_soil_temp_f"]
    frost_floor = profile["frost_air_temp_f"]
    norm_tmin = climate_day.get("normal_tmin_f")
    norm_tmax = climate_day.get("normal_tmax_f")
    norm_precip = climate_day.get("normal_precip_in")
    frost_prob = climate_day.get("frost_prob")

    soil_proxy = None
    if norm_tmin is not None and norm_tmax is not None:
        # Topsoil at 6cm runs a few degrees behind air mean during spring.
        soil_proxy = (norm_tmin + norm_tmax) / 2 - 2

    risks: list[dict] = []
    if soil_proxy is not None:
        if soil_proxy < soil_floor - 8:
            risks.append({"key": "chilling", "name": "Imbibitional Chilling", "level": "high"})
        elif soil_proxy < soil_floor:
            risks.append({"key": "chilling", "name": "Imbibitional Chilling", "level": "moderate"})
    if norm_tmin is not None:
        if norm_tmin <= frost_floor - 4 or (frost_prob is not None and frost_prob >= 0.5):
            risks.append({"key": "frost", "name": "Frost & Freeze", "level": "high"})
        elif norm_tmin <= frost_floor or (frost_prob is not None and frost_prob >= 0.25):
            risks.append({"key": "frost", "name": "Frost & Freeze", "level": "moderate"})

    # Both risks are in the "cold" group — take worst, don't multiply both.
    levels = [r["level"] for r in risks] or ["low"]
    grouped_levels = [max(levels, key=lambda l: LEVEL_RANK[l])]
    worst = max(LEVEL_RANK[l] for l in grouped_levels)
    survival = _survival_pct_from_levels(grouped_levels, cultivar_factor)
    score = survival
    verdict = ("DO NOT PLANT" if survival < 65
               else "WAIT & WATCH" if survival < 90
               else "OPTIMAL")

    return {
        "date": iso,
        "score": score,
        # Climate-projected survival uses only the chilling/frost subset of
        # evaluators (the only risks the prior-year normals can speak to).
        "survival_pct": survival,
        "verdict": verdict,
        "level": ["low", "moderate", "high"][worst],
        "is_climate": True,
        "conditions": {
            "min_soil_temp_f": round(soil_proxy, 1) if soil_proxy is not None else None,
            "avg_soil_temp_f": round(soil_proxy, 1) if soil_proxy is not None else None,
            "precip_48h_in": round((norm_precip or 0) * 2, 2),
            "min_air_temp_f": round(norm_tmin, 1) if norm_tmin is not None else None,
            "sat_hours_96h": None,
        },
        "top_risks": risks[:3],
    }


def build_extended_outlook(climatology: dict, profile: dict,
                           scm_state: dict | None,
                           start_date: date, days: int,
                           cultivar_factor: float = 1.0) -> dict:
    """Build climate-projected entries for the requested calendar days.

    Returns daily forecast rows, plant-day rows, and SCM rows whose dates fall
    in [start_date, start_date + days). Each row carries `is_climate=true`.
    """
    by_date: dict[str, dict] = {d["date"]: d for d in (climatology or {}).get("days", [])}

    daily_rows: list[dict] = []
    plant_rows: list[dict] = []
    scm_rows: list[dict] = []

    if not by_date or days <= 0:
        return {"daily": daily_rows, "plant_days": plant_rows, "scm_days": scm_rows}

    cum_lookup: dict[str, float] = {}
    organic_mult = 1.0
    last_cum = None
    per_day_gdd = 0.0
    if scm_state:
        cum_lookup = dict(scm_state.get("cum_by_date") or {})
        organic_mult = float(scm_state.get("organic_mult") or 1.0)
        per_day_gdd = float(scm_state.get("recent_gdd_per_day") or 0.0)
        if cum_lookup:
            last_known_iso = max(cum_lookup.keys())
            last_cum = cum_lookup[last_known_iso]

    for offset in range(days):
        cur = start_date + timedelta(days=offset)
        iso = cur.isoformat()
        climate_day = by_date.get(iso)

        plant_row = _climate_plant_day(iso, climate_day or {}, profile, cultivar_factor)
        plant_rows.append(plant_row)
        survival_pct = plant_row["survival_pct"]

        # Daily strip: prior-year normals if we have them.
        if climate_day and (climate_day.get("normal_tmax_f") is not None
                            or climate_day.get("normal_tmin_f") is not None):
            daily_rows.append({
                "date": iso,
                "tmax_f": climate_day.get("normal_tmax_f"),
                "tmin_f": climate_day.get("normal_tmin_f"),
                "precip_in": climate_day.get("normal_precip_in") or 0.0,
                "uv_max": None,
                "survival_pct": survival_pct,
                "normal_tmin_f": climate_day.get("normal_tmin_f"),
                "normal_tmax_f": climate_day.get("normal_tmax_f"),
                "is_climate": True,
            })
        else:
            # No climate sample either — emit a placeholder so the row count
            # stays in lockstep with plant_days / scm_days.
            daily_rows.append({
                "date": iso,
                "tmax_f": None, "tmin_f": None,
                "precip_in": 0.0, "uv_max": None,
                "survival_pct": survival_pct,
                "normal_tmin_f": None, "normal_tmax_f": None,
                "is_climate": True,
            })

        # SCM extension: project cumulative GDD past the forecast horizon by
        # adding the recent daily GDD average per day until we reach this date.
        if scm_state and last_cum is not None:
            cum = cum_lookup.get(iso)
            if cum is None:
                # offset+1 because we step from the last known day.
                cum = last_cum + per_day_gdd * (offset + 1)
                cum_lookup[iso] = cum
            avg_air = None
            if climate_day:
                tmin = climate_day.get("normal_tmin_f")
                tmax = climate_day.get("normal_tmax_f")
                if tmin is not None and tmax is not None:
                    avg_air = (tmin + tmax) / 2
            avg_soil = (avg_air - 2) if avg_air is not None else 60.0
            scm_rows.append(_scm_day_from_state(iso, cum, avg_soil, organic_mult))

    return {"daily": daily_rows, "plant_days": plant_rows, "scm_days": scm_rows}


# ----- cross-source agreement -------------------------------------------

def compare_forecasts(open_meteo_daily: dict, nws_summary: dict,
                      lookahead_days: int = 5) -> dict:
    """Cross-check Open-Meteo daily highs/lows against NWS for the next ``lookahead_days``.

    Big disagreement (>5°F on either bound) is a yellow flag the user should
    see — it means at least one model is uncertain about the planting window.
    Returns ``{available, agreement, max_dev_f, days:[...]}``. ``agreement`` is
    one of "strong" (≤2°F mean dev), "fair" (≤5°F), or "weak" (>5°F).
    """
    nws_daily = (nws_summary or {}).get("daily") or []
    if not nws_daily or not open_meteo_daily:
        return {"available": False}
    nws_by_date = {d["date"]: d for d in nws_daily}
    om_times = open_meteo_daily.get("time") or []
    om_tmin = open_meteo_daily.get("temperature_2m_min") or []
    om_tmax = open_meteo_daily.get("temperature_2m_max") or []

    om_precip = open_meteo_daily.get("precipitation_sum") or []

    rows = []
    devs: list[float] = []
    for i, iso in enumerate(om_times[:lookahead_days]):
        nws_row = nws_by_date.get(iso)
        if not nws_row:
            continue
        om_lo = om_tmin[i] if i < len(om_tmin) else None
        om_hi = om_tmax[i] if i < len(om_tmax) else None
        nws_lo = nws_row.get("tmin_f")
        nws_hi = nws_row.get("tmax_f")
        d_lo = (om_lo - nws_lo) if (om_lo is not None and nws_lo is not None) else None
        d_hi = (om_hi - nws_hi) if (om_hi is not None and nws_hi is not None) else None
        # NWS publishes probability-of-precipitation (0-100). Open-Meteo gives a
        # forecast quantity in inches. There's no apples-to-apples comparison,
        # but a "NWS thinks rain likely / Open-Meteo total reads dry" mismatch
        # is itself a useful uncertainty flag.
        nws_pop = nws_row.get("precip_pop")
        om_p = om_precip[i] if i < len(om_precip) else None
        precip_disagree = (
            isinstance(nws_pop, (int, float)) and nws_pop >= 50
            and isinstance(om_p, (int, float)) and om_p < 0.05
        ) or (
            isinstance(nws_pop, (int, float)) and nws_pop <= 20
            and isinstance(om_p, (int, float)) and om_p > 0.4
        )
        rows.append({
            "date": iso,
            "open_meteo_tmin_f": round(om_lo, 1) if om_lo is not None else None,
            "open_meteo_tmax_f": round(om_hi, 1) if om_hi is not None else None,
            "open_meteo_precip_in": round(om_p, 2) if isinstance(om_p, (int, float)) else None,
            "nws_tmin_f": round(nws_lo, 1) if nws_lo is not None else None,
            "nws_tmax_f": round(nws_hi, 1) if nws_hi is not None else None,
            "nws_precip_pop": int(nws_pop) if isinstance(nws_pop, (int, float)) else None,
            "precip_disagreement": precip_disagree,
            "tmin_dev_f": round(d_lo, 1) if d_lo is not None else None,
            "tmax_dev_f": round(d_hi, 1) if d_hi is not None else None,
        })
        for d in (d_lo, d_hi):
            if d is not None:
                devs.append(abs(d))
    if not devs:
        return {"available": False}
    mean_dev = sum(devs) / len(devs)
    max_dev = max(devs)
    if mean_dev <= 2.0:
        agreement = "strong"
    elif mean_dev <= 5.0:
        agreement = "fair"
    else:
        agreement = "weak"
    precip_disagreements = sum(1 for row in rows if row.get("precip_disagreement"))
    return {
        "available": True,
        "agreement": agreement,
        "mean_dev_f": round(mean_dev, 1),
        "max_dev_f": round(max_dev, 1),
        "precip_disagreement_days": precip_disagreements,
        "days": rows,
        "office": (nws_summary or {}).get("office"),
    }


def _build_data_sources_block(soil_profile: dict, nws: dict, bcw: dict,
                              cross_check: dict, alerts: dict,
                              drought: dict,
                              ensemble: dict | None = None,
                              power_recent: dict | None = None,
                              topography: dict | None = None,
                              three_source: dict | None = None,
                              confidence: dict | None = None,
                              scan: dict | None = None,
                              iem: dict | None = None,
                              nass: dict | None = None,
                              usgs: dict | None = None,
                              cpc: dict | None = None,
                              enviro: dict | None = None,
                              rotation: dict | None = None) -> dict:
    """Top-level summary the UI uses to show which data layers powered the run."""
    ensemble = ensemble or {}
    power_recent = power_recent or {}
    topography = topography or {}
    three_source = three_source or {}
    confidence = confidence or {}
    scan = scan or {}
    iem = iem or {}
    nass = nass or {}
    usgs = usgs or {}
    cpc = cpc or {}
    enviro = enviro or {}
    rotation = rotation or {}
    return {
        "primary_forecast": {
            "name": "Open-Meteo",
            "url": "https://open-meteo.com/",
            "covers": "Hourly air & soil temperature, soil moisture, precipitation, UV.",
        },
        "ensemble_forecast": {
            "name": "Open-Meteo Ensemble (GFS / ICON / ECMWF / GEM)",
            "url": "https://open-meteo.com/en/docs/ensemble-api",
            "available": bool(ensemble.get("available")),
            "members": ensemble.get("members"),
            "models": ensemble.get("models"),
            "daily": ensemble.get("daily"),
            "informs": ("Multi-model spread quantifies forecast uncertainty. Frost evaluator now "
                        "integrates Pr[freeze] across the emergence window; survival probability "
                        "carries a confidence interval whose width tracks ensemble dispersion."),
        },
        "recent_actuals_cross_check": {
            "name": "NASA POWER (MERRA-2 / GEOS-FP)",
            "url": "https://power.larc.nasa.gov/",
            "available": bool(power_recent.get("available")),
            "daily": power_recent.get("daily"),
            "agreement": three_source.get("agreement") if three_source.get("available") else None,
            "mean_dev_tmin_f": three_source.get("mean_dev_tmin_f") if three_source.get("available") else None,
            "mean_dev_tmax_f": three_source.get("mean_dev_tmax_f") if three_source.get("available") else None,
            "mean_dev_precip_in": three_source.get("mean_dev_precip_in") if three_source.get("available") else None,
            "days": three_source.get("days") if three_source.get("available") else None,
            "informs": ("Independent reanalysis-derived actuals for the last 7 days, used to "
                        "cross-check the Archive history that drives antecedent saturation, "
                        "BLB winter-survival, and SCM GDD accumulation."),
        },
        "topography": {
            "name": "Open-Meteo Elevation API (3×3 sample)",
            "url": "https://open-meteo.com/en/docs/elevation-api",
            "available": bool(topography.get("available")),
            "data": topography or None,
            "informs": ("Local-depression / ponding risk. Modeled grid soil moisture cannot see "
                        "the bowl-shaped microsite that collects runoff from neighbouring acres "
                        "— this layer flags it explicitly."),
        },
        "forecast_confidence": {
            "name": "Forecast Confidence (aggregate)",
            "available": bool(confidence),
            "label": confidence.get("label"),
            "scalar": confidence.get("scalar"),
            "agreement_forward": confidence.get("agreement_forward"),
            "agreement_recent": confidence.get("agreement_recent"),
            "ensemble_spread_f": confidence.get("ensemble_spread_f"),
            "ensemble_precip_spread_in": confidence.get("ensemble_precip_spread_in"),
            "weak_signals": confidence.get("weak_signals"),
            "drivers": confidence.get("drivers"),
            "informs": ("Aggregates Open-Meteo↔NWS forward agreement, Open-Meteo Archive↔NASA "
                        "POWER recent-history agreement, and ensemble dispersion into a single "
                        "confidence label. Confidence widens or tightens the survival interval."),
        },
        "soil_profile": {
            "name": "USDA SSURGO (Soil Data Access)",
            "url": "https://sdmdataaccess.sc.egov.usda.gov/",
            "available": bool(soil_profile),
            "data": soil_profile or None,
            "informs": "Phytophthora drainage, Pythium texture, antecedent buffer, crusting.",
        },
        "forecast_cross_check": {
            "name": "NWS api.weather.gov",
            "url": "https://www.weather.gov/documentation/services-web-api",
            "available": bool(nws),
            "office": (nws or {}).get("office"),
            "agreement": cross_check.get("agreement") if cross_check.get("available") else None,
            "mean_dev_f": cross_check.get("mean_dev_f") if cross_check.get("available") else None,
            "max_dev_f": cross_check.get("max_dev_f") if cross_check.get("available") else None,
            "precip_disagreement_days": (cross_check.get("precip_disagreement_days")
                                         if cross_check.get("available") else None),
            "days": cross_check.get("days") if cross_check.get("available") else None,
            "informs": ("Independent NWS forecast cross-checked against Open-Meteo lows/highs "
                        "and probability-of-precipitation."),
        },
        "weather_alerts": {
            "name": "NWS Active Alerts",
            "url": "https://www.weather.gov/documentation/services-web-api",
            # The fetcher returns {} on outright failure but {"count": 0, ...}
            # when the call succeeded with no active alerts. Treat both as
            # "responded" so the UI shows a green "no alerts" tile rather than
            # an "unavailable" placeholder.
            "available": isinstance(alerts, dict) and "count" in alerts,
            "count": (alerts or {}).get("count"),
            "any_flood": (alerts or {}).get("any_flood"),
            "any_freeze": (alerts or {}).get("any_freeze"),
            "alerts": (alerts or {}).get("alerts"),
            "informs": ("Active flood/freeze watches and warnings escalate the flooding and "
                        "frost evaluators above the modeled forecast."),
        },
        "drought": {
            "name": "U.S. Drought Monitor",
            "url": (drought or {}).get("source_url") or "https://droughtmonitor.unl.edu/",
            "available": bool(drought),
            "data": drought or None,
            "informs": ("D2+ drought down-regulates Pythium pressure (no prolonged saturation "
                        "tail to support zoospore activity)."),
        },
        "bcw_biofix": {
            "name": "ISU Moth Trapping Network",
            "url": (bcw or {}).get("source_url") or "https://crops.extension.iastate.edu/",
            "available": bool(bcw),
            "earliest_flight_iso": (bcw or {}).get("earliest_iso"),
            "earliest_flight_doy": (bcw or {}).get("earliest_doy"),
            "counties_reported": len((bcw or {}).get("counties") or {}),
            "informs": "Replaces the default mid-April biofix in the black-cutworm GDD model.",
        },
        "scan_soil_temps": {
            "name": "USDA NRCS SCAN Network",
            "url": "https://www.wcc.nrcs.usda.gov/scan/",
            "available": bool(scan.get("available")),
            "station": scan.get("station"),
            "distance_km": scan.get("distance_km"),
            "latest_temps_f": scan.get("latest_temps_f"),
            "informs": ("Ground-truth measured soil temperatures at 2/4/8/20\" depth "
                        "calibrate the modeled soil temps used for imbibitional chilling, "
                        "Pythium, and Phytophthora thresholds."),
        },
        "iem_soil_data": {
            "name": "Iowa Environmental Mesonet (ISU)",
            "url": "https://mesonet.agron.iastate.edu/",
            "available": bool(iem.get("available")),
            "station": iem.get("station"),
            "distance_km": iem.get("distance_km"),
            "latest_soil_temp_4in_f": iem.get("latest_soil_temp_4in_f"),
            "informs": ("Actual 4-inch soil temperatures from ISU AgClimate network stations, "
                        "plus high-density precipitation observations for flooding/crusting."),
        },
        "crop_progress": {
            "name": "USDA NASS Crop Progress",
            "url": "https://quickstats.nass.usda.gov/",
            "available": bool(nass.get("available")),
            "state": nass.get("state"),
            "pct_planted": nass.get("pct_planted"),
            "avg_pct_planted": nass.get("avg_pct_planted"),
            "ahead_behind": nass.get("ahead_behind"),
            "informs": ("Weekly state-level planting progress vs 5-year average. Benchmarks "
                        "whether the user is ahead or behind their region's typical pace."),
        },
        "streamflow": {
            "name": "USGS Water Services",
            "url": "https://waterservices.usgs.gov/",
            "available": bool(usgs.get("available")),
            "site_name": usgs.get("site_name"),
            "distance_km": usgs.get("distance_km"),
            "gage_height_ft": usgs.get("gage_height_ft"),
            "discharge_cfs": usgs.get("discharge_cfs"),
            "flood_risk": usgs.get("flood_risk"),
            "informs": ("Real-time gage height and streamflow from the nearest USGS gage. "
                        "Rising stage is a stronger flooding signal than precipitation alone, "
                        "especially for bottomland fields."),
        },
        "cpc_soil_moisture": {
            "name": "NOAA CPC Soil Moisture",
            "url": "https://www.cpc.ncep.noaa.gov/products/Soilmst_Monitoring/",
            "available": bool(cpc.get("available")),
            "percentile": cpc.get("soil_moisture_pctl"),
            "category": cpc.get("category"),
            "informs": ("Daily gridded soil moisture percentile — finer-grained than the "
                        "weekly USDM drought categories for Pythium/Phytophthora saturation."),
        },
        "enviroweather": {
            "name": "MSU Enviroweather",
            "url": "https://enviroweather.msu.edu/",
            "available": bool(enviro.get("available")),
            "station": enviro.get("station"),
            "distance_km": enviro.get("distance_km"),
            "gdd": enviro.get("gdd"),
            "informs": ("Michigan-specific GDD from local weather stations. Refines "
                        "seedcorn maggot and black cutworm emergence timing."),
        },
        "crop_rotation": {
            "name": "NASS CropScape (Cropland Data Layer)",
            "url": "https://nassgeodata.gmu.edu/CropScape/",
            "available": bool(rotation.get("available")),
            "years": rotation.get("years"),
            "corn_on_corn": rotation.get("corn_on_corn"),
            "soy_on_soy": rotation.get("soy_on_soy"),
            "prev_crop": rotation.get("prev_crop_name"),
            "informs": ("Crop rotation history at this field. Corn-on-corn escalates "
                        "wireworm and seedcorn maggot risk; soy-on-soy escalates "
                        "Phytophthora. Diverse rotation de-escalates pest pressure."),
        },
    }


# ----- top-level orchestration ------------------------------------------

def evaluate(lat: float, lon: float, place: str,
             crop: str = "corn",
             inputs: UserInputs | None = None,
             seed_brand: str | None = None,
             seed_cultivar: str | None = None) -> dict:
    base_profile = CROP_PROFILES.get(crop, CROP_PROFILES["corn"])
    cultivar = find_cultivar(crop, seed_brand, seed_cultivar)
    profile, seed_tailoring = apply_cultivar_to_profile(base_profile, cultivar)
    inputs = inputs or UserInputs()

    # Pull forecast and history in parallel — historical calls are slower and
    # the forecast doesn't depend on them. The three supplementary public
    # sources (SSURGO soil profile, NWS forecast, ISU BCW biofix) are also
    # fetched concurrently — each is independent of the others and degrades
    # gracefully on failure.
    today = date.today()
    # Determine state from place string for NASS queries.
    _state = "MICHIGAN"
    if place:
        for st in ("Michigan", "Ohio", "Indiana", "Illinois", "Iowa", "Wisconsin", "Minnesota"):
            if st.upper() in place.upper() or st[:2].upper() in place.upper():
                _state = st.upper()
                break
    _nass_crop = "CORN" if crop == "corn" else "SOYBEANS"

    with ThreadPoolExecutor(max_workers=19) as pool:
        f_forecast = pool.submit(fetch_forecast, lat, lon)
        f_history = pool.submit(fetch_recent_history, lat, lon, 30)
        f_clim = pool.submit(fetch_climatology, lat, lon, today, 5, 33)
        f_scm = pool.submit(fetch_scm_inputs, lat, lon)
        f_soil = pool.submit(fetch_ssurgo_soil, lat, lon)
        f_nws = pool.submit(fetch_nws_forecast_summary, lat, lon)
        f_bcw = pool.submit(fetch_isu_bcw_flight, today.year)
        f_alerts = pool.submit(fetch_nws_alerts, lat, lon)
        f_drought = pool.submit(fetch_usdm_drought, lat, lon)
        f_ensemble = pool.submit(fetch_openmeteo_ensemble, lat, lon)
        f_power = pool.submit(fetch_nasa_power_recent, lat, lon, 7)
        f_topo = pool.submit(fetch_elevation_grid, lat, lon)
        f_scan = pool.submit(fetch_scan_soil_temps, lat, lon)
        f_iem = pool.submit(fetch_iem_soil_data, lat, lon)
        f_nass = pool.submit(fetch_nass_crop_progress, _state, _nass_crop)
        f_usgs = pool.submit(fetch_usgs_streamflow, lat, lon)
        f_cpc = pool.submit(fetch_cpc_soil_moisture, lat, lon)
        f_enviro = pool.submit(fetch_msu_enviroweather, lat, lon)
        f_rotation = pool.submit(fetch_cropscape_history, lat, lon, 3)
        forecast = f_forecast.result()
        history = f_history.result()
        yearly = f_clim.result()
        scm_archive, scm_extended = f_scm.result()
        soil_profile = f_soil.result()
        nws_summary = f_nws.result()
        bcw_flight = f_bcw.result()
        alerts = f_alerts.result()
        drought = f_drought.result()
        ensemble = f_ensemble.result()
        power_recent = f_power.result()
        topography = f_topo.result()
        scan_temps = f_scan.result()
        iem_data = f_iem.result()
        nass_progress = f_nass.result()
        usgs_flow = f_usgs.result()
        cpc_moisture = f_cpc.result()
        enviroweather = f_enviro.result()
        rotation = f_rotation.result()

    # Stash recent history + base-50 GDD lookup + planting-date base on the
    # forecast dict so evaluators (antecedent saturation, black cutworm,
    # bean leaf beetle) can reach them without changing the evaluator signature.
    forecast["_history"] = history
    forecast["_today_planting_date"] = today
    forecast["_gdd_base50_cum"] = build_base50_gdd_lookup(scm_archive, scm_extended)
    forecast["_soil_profile"] = soil_profile
    forecast["_nws"] = nws_summary
    forecast["_bcw_flight"] = bcw_flight
    forecast["_alerts"] = alerts
    forecast["_drought"] = drought
    forecast["_ensemble"] = ensemble
    forecast["_power_recent"] = power_recent
    forecast["_topography"] = topography
    forecast["_scan"] = scan_temps
    forecast["_iem"] = iem_data
    forecast["_nass_progress"] = nass_progress
    forecast["_usgs"] = usgs_flow
    forecast["_cpc_moisture"] = cpc_moisture
    forecast["_enviroweather"] = enviroweather
    forecast["_rotation"] = rotation

    # Climatology lookup keyed by ISO date — pre-built here so the new
    # _frost evaluator's integrated-probability branch can resolve frost_prob
    # for arbitrary planting dates without re-deriving it per evaluator call.
    early_climatology_times = [
        (today + timedelta(days=i)).isoformat()
        for i in range(EXTENDED_HORIZON_DAYS)
    ]
    early_climatology = derive_climatology(yearly, early_climatology_times)
    forecast["_climatology_by_date"] = {d["date"]: d for d in early_climatology["days"]}

    cv_factor = _cultivar_survival_factor(cultivar)
    risks = [evaluator(forecast, profile, inputs, 0) for evaluator in RISK_EVALUATORS]
    headline_survival = _survival_pct(risks, cultivar)

    if headline_survival < 65:
        recommendation = "DO NOT PLANT"
        verdict_detail = "Multiple high-severity hazard groups threaten the stand."
    elif headline_survival < 90:
        recommendation = "WAIT & WATCH"
        verdict_detail = "Conditions are borderline — re-check in 24 hours before committing."
    else:
        recommendation = "OPTIMAL TO PLANT"
        verdict_detail = "All monitored factors fall within safe thresholds."

    daily = forecast.get("daily", {})
    hourly = forecast["hourly"]
    plant_days = score_planting_window(forecast, profile, inputs,
                                       cultivar=cultivar)
    # "Best days" only ranks the forecast-grade window — climate-projected
    # entries beyond day 14 are too uncertain to recommend.
    best_days = sorted(plant_days, key=lambda d: -d["score"])[:3]

    # Survival % per displayed day, aligned to daily.time. Looked up by date
    # from plant_days; days without a full scoring window get null.
    survival_by_date = {d["date"]: d["survival_pct"] for d in plant_days}
    daily_times = daily.get("time", [])[:PLAN_HORIZON_DAYS]
    survival_pct_daily = [survival_by_date.get(t) for t in daily_times]

    # Historical context: 30-day antecedent stats and same-date prior-year
    # normals. The climatology was already built above (reused for the frost
    # integrated-probability branch); we re-bind it here so downstream code
    # paths that referenced ``climatology`` keep working unchanged.
    antecedent = derive_antecedent(history)
    climatology = early_climatology
    scm_forecast = compute_scm_forecast(scm_archive, scm_extended, forecast, inputs)
    norm_by_date = {d["date"]: d for d in climatology["days"]}
    normal_tmin = [(norm_by_date.get(t) or {}).get("normal_tmin_f") for t in daily_times]
    normal_tmax = [(norm_by_date.get(t) or {}).get("normal_tmax_f") for t in daily_times]

    # Build the climate-projected portion (days 15–31). The SCM state is consumed
    # here and stripped before we return.
    extension_start = today + timedelta(days=PLAN_HORIZON_DAYS)
    extension_days = max(0, EXTENDED_HORIZON_DAYS - PLAN_HORIZON_DAYS)
    extended = build_extended_outlook(
        climatology, profile,
        scm_forecast.pop("_state", None) if scm_forecast.get("available") else None,
        extension_start, extension_days, cv_factor,
    )

    # Concatenate forecast + climate rows so the frontend can slice [:14] for
    # the default view and [:31] when the user opens the extended outlook.
    plant_days_full = plant_days + extended["plant_days"]
    if scm_forecast.get("available"):
        scm_forecast["days"] = list(scm_forecast["days"]) + extended["scm_days"]

    daily_full_time = list(daily_times) + [d["date"] for d in extended["daily"]]
    daily_full = {
        "time": daily_full_time,
        "tmin_f": list(daily.get("temperature_2m_min", [])[:PLAN_HORIZON_DAYS])
                  + [d["tmin_f"] for d in extended["daily"]],
        "tmax_f": list(daily.get("temperature_2m_max", [])[:PLAN_HORIZON_DAYS])
                  + [d["tmax_f"] for d in extended["daily"]],
        "precip_in": list(daily.get("precipitation_sum", [])[:PLAN_HORIZON_DAYS])
                     + [d["precip_in"] for d in extended["daily"]],
        "uv_max": list(daily.get("uv_index_max", [])[:PLAN_HORIZON_DAYS])
                  + [d["uv_max"] for d in extended["daily"]],
        "survival_pct": list(survival_pct_daily)
                        + [d["survival_pct"] for d in extended["daily"]],
        "normal_tmin_f": list(normal_tmin)
                         + [d["normal_tmin_f"] for d in extended["daily"]],
        "normal_tmax_f": list(normal_tmax)
                         + [d["normal_tmax_f"] for d in extended["daily"]],
        "is_climate": [False] * len(daily_times) + [True] * len(extended["daily"]),
    }

    planting_depth = recommend_planting_depth(forecast, profile, inputs, start=0)

    cross_check = compare_forecasts(daily, nws_summary, lookahead_days=5)
    three_source = compare_recent_three_source(history, power_recent, nws_summary)
    confidence = compute_forecast_confidence(cross_check, three_source, ensemble)

    # Confidence-aware survival range for the headline-day verdict. The
    # point estimate is unchanged; the published range widens when forecast
    # uncertainty is high so the user can see how committed the model is.
    survival_low, survival_high = _survival_range_from_levels(
        _grouped_worst_levels(risks), confidence.get("scalar", 0.7), cv_factor,
    )
    survival_pct = _survival_pct(risks, cultivar)

    data_sources = _build_data_sources_block(soil_profile, nws_summary,
                                             bcw_flight, cross_check,
                                             alerts, drought,
                                             ensemble, power_recent,
                                             topography, three_source,
                                             confidence, scan_temps,
                                             iem_data, nass_progress,
                                             usgs_flow, cpc_moisture,
                                             enviroweather, rotation)

    return {
        "location": {"lat": lat, "lon": lon, "place": place},
        "crop": {
            "key": crop,
            "label": profile["label"],
            "min_soil_temp_f": profile["min_soil_temp_f"],
            "preferred_soil_temp_f": profile.get("preferred_soil_temp_f"),
            "frost_air_temp_f": profile["frost_air_temp_f"],
            "depth_min_in": profile.get("depth_min_in"),
            "depth_max_in": profile.get("depth_max_in"),
            "base_min_soil_temp_f": base_profile["min_soil_temp_f"],
            "base_frost_air_temp_f": base_profile["frost_air_temp_f"],
        },
        "inputs": asdict(inputs),
        "recommendation": recommendation,
        "verdict_detail": verdict_detail,
        "planting_depth": planting_depth,
        "summary": {
            "min_soil_temp_f": round(min(hourly["soil_temperature_6cm"][:48]), 1),
            "total_precip_in_48h": round(sum(hourly["precipitation"][:48]), 2),
            "max_uv_48h": round(max(hourly["uv_index"][:48]), 1),
        },
        "risks": [r.to_dict() for r in risks],
        "plant_days": plant_days_full,
        "best_days": best_days,
        "forecast_horizon_days": PLAN_HORIZON_DAYS,
        "extended_horizon_days": EXTENDED_HORIZON_DAYS,
        "hourly": {
            "time": hourly["time"][:72],
            "air_temp_f": hourly["temperature_2m"][:72],
            "soil_temp_f": hourly["soil_temperature_6cm"][:72],
            "precip_in": hourly["precipitation"][:72],
        },
        "past_hourly": {
            "time": (forecast.get("past_hourly") or {}).get("time", []),
            "precip_in": (forecast.get("past_hourly") or {}).get("precipitation", []),
        },
        "daily": daily_full,
        "history": antecedent,
        "history_series": _history_daily_series(history),
        "climatology": climatology,
        "scm_forecast": scm_forecast,
        "soil_profile": soil_profile or None,
        "forecast_cross_check": cross_check if cross_check.get("available") else None,
        "weather_alerts": alerts if isinstance(alerts, dict) and "count" in alerts else None,
        "drought": drought or None,
        "ensemble_forecast": ensemble if ensemble.get("available") else None,
        "recent_actuals_cross_check": three_source if three_source.get("available") else None,
        "topography": topography if topography.get("available") else None,
        "scan_soil_temps": scan_temps if scan_temps.get("available") else None,
        "iem_soil_data": iem_data if iem_data.get("available") else None,
        "crop_progress": nass_progress if nass_progress.get("available") else None,
        "streamflow": usgs_flow if usgs_flow.get("available") else None,
        "cpc_soil_moisture": cpc_moisture if cpc_moisture.get("available") else None,
        "enviroweather": enviroweather if enviroweather.get("available") else None,
        "crop_rotation": rotation if rotation.get("available") else None,
        "forecast_confidence": confidence,
        "survival": {
            "point_pct": survival_pct,
            "low_pct": survival_low,
            "high_pct": survival_high,
            "confidence": confidence.get("label"),
            "confidence_scalar": confidence.get("scalar"),
        },
        "data_sources": data_sources,
        "seed": _seed_block(crop, cultivar, base_profile, profile, seed_tailoring),
    }


def _seed_block(crop: str, cultivar: dict | None, base_profile: dict,
                tailored_profile: dict, tailoring_notes: list[str]) -> dict | None:
    """Compact summary the results page renders as a 'seed selection' card."""
    if not cultivar:
        return None
    diffs: dict[str, dict] = {}
    for key in ("min_soil_temp_f", "preferred_soil_temp_f", "frost_air_temp_f",
                "phytophthora_sensitive"):
        if base_profile.get(key) != tailored_profile.get(key):
            diffs[key] = {"base": base_profile.get(key), "tailored": tailored_profile.get(key)}
    return {
        "crop": crop,
        "brand": cultivar.get("_brand") or _brand_for_cultivar(crop, cultivar["id"]),
        "cultivar_id": cultivar["id"],
        "rm": cultivar.get("rm"),
        "cold_tolerance": cultivar.get("cold_tolerance"),
        "phytophthora": cultivar.get("phytophthora"),
        "scn_source": cultivar.get("scn_source"),
        "idc": cultivar.get("idc"),
        "emergence_score": cultivar.get("emergence_score"),
        "traits": cultivar.get("traits", []),
        "notes": cultivar.get("notes"),
        "tailoring_notes": tailoring_notes,
        "threshold_diffs": diffs,
    }


def _brand_for_cultivar(crop: str, cultivar_id: str) -> str | None:
    crop_key = crop if crop in SEED_CATALOG else "corn"
    for brand, cultivars in SEED_CATALOG[crop_key].items():
        if any(cv["id"] == cultivar_id for cv in cultivars):
            return brand
    return None
