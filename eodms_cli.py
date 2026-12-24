"""eodms_cli (non-interactive) focused on eodms-py and NAPL workflows.

This module provides the current command-driven CLI entrypoint with these
flows:
- `search`: STAC catalog discovery, queryables, and GeoJSON export.
- `process`: OGC Processes list/inspect/submit/job workflows.
- `download`: STAC asset, DDS UUID, and legacy RAPI order-item downloads.
- `napl`: NAPL order options and order submission through the NAPL service.
- `user`: create new accounts and manage authenticated EODMS user profiles.

Legacy prompt-driven workflows are implemented separately in eodms_prompt.py.
"""

import json
import os
import csv
import base64
import binascii
import logging
import logging.handlers as handlers
import time
import threading
import re
import posixpath
import uuid
from functools import wraps
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, unquote, urljoin, urlsplit
from urllib.request import (
    HTTPBasicAuthHandler,
    HTTPPasswordMgrWithDefaultRealm,
    Request,
    build_opener,
    urlopen,
)
from typing import Any, Dict, List, Optional, Tuple

import click
import fiona
from shapely.geometry import mapping, shape

from eodms import Processes_API, aaa, config as eodms_config, dds, search
from scripts import config_util, trim
from scripts.date_util import (
    _build_rapi_dates_from_stac_item,
    _format_rapi_datetime,
    _parse_iso_datetime,
)
from scripts.__version__ import EODMS_CLI_VERSION
try:
    from eodms.errors import EODMSError
    EODMS_SERVICE_ERRORS = (EODMSError,)
except Exception:
    # Backward-compatible fallback for eodms versions that do not expose EODMSError.
    from eodms.errors import CatalogError, DDSError, ProcessingError, SearchError
    EODMS_SERVICE_ERRORS = (CatalogError, DDSError, ProcessingError, SearchError)
from eodms_rapi import EODMSRAPI, QueryError


DEFAULT_DDS_BACKOFF_SECONDS = 60
DEFAULT_DDS_CONCURRENT_DOWNLOADS = 10
DEFAULT_DOWNLOADS_MANIFEST_NAME = "downloads.jsonl"
DEFAULT_DDS_RETRY_FILE = os.path.join("downloads", DEFAULT_DOWNLOADS_MANIFEST_NAME)
MAX_DDS_QUEUED_WAITS = 10
CLI_DEFAULT_LOG_NAME = "eodms_cli.log"
CLI_DEFAULT_LOG_DATEFMT = "%Y-%m-%d %H:%M:%S"
CLI_DEFAULT_LOG_LEVEL = logging.INFO

_CLI_LOG_INITIALIZED = False
_CLI_LOG_PATH: Optional[str] = None
_CLI_LOG_DATEFMT = CLI_DEFAULT_LOG_DATEFMT
_CLI_LOG_LEVEL = CLI_DEFAULT_LOG_LEVEL
_SEARCH_UA_PATCHED = False
_CLI_UA_VERSION_ENV_VAR = "EODMS_CLI_UA_VERSION"
_CLI_UA_VERSION = EODMS_CLI_VERSION
_SPINNER_WRITE_LOCK = threading.Lock()
SAR_TOOLBOX_SCHEMA_URL = "https://eodms-sgdot.nrcan-rncan.gc.ca/schemas/st/sar-toolbox-schema.json"
USER_PROFILE_FIELDS = {
    "address",
    "email",
    "surname",
    "given_name",
    "shipping_address",
    "billing_address",
    "language",
}
USER_STAGING_DOMAIN = "https://www-staging-eodms.aws.nrcan-rncan.cloud"
MINIMUM_EODMS_PASSWORD_LENGTH = 15

class _StacRateLimitInfoFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        is_stac_rate_limit = record.name.startswith("eodms.search") and (
            "STAC request rate limited (429)" in message
            or "429 response evidence for server team" in message
        )
        if is_stac_rate_limit:
            record.levelno = logging.INFO
            record.levelname = logging.getLevelName(logging.INFO)
        return True


def _normalize_download_dir(download_dir: Optional[str]) -> str:
    if download_dir is None:
        return "downloads"

    value = str(download_dir).strip()
    if not value or value in {".", os.curdir}:
        return "downloads"

    normalized = os.path.normpath(value.replace("\\", os.sep))
    if normalized in {".", os.curdir}:
        return "downloads"
    return normalized


def _print_search_progress(
    current: int, total: Optional[int], label: str, suffix: str = ""
) -> None:
    bar_length = 40
    if total:
        filled = min(bar_length, int(bar_length * current / total))
        bar = "▒" * filled + "-" * (bar_length - filled)
        status = f"{current}/{total} [{bar}] {int(100 * current / total)}%"
    else:
        status = f"{current} items"
    suffix_text = f" {suffix}" if suffix else ""
    print(f"\r{label} {status}{suffix_text}", end="", flush=True)


def _resolve_downloads_manifest_path(download_dir: str) -> str:
    destination = os.path.abspath(_normalize_download_dir(download_dir))
    return os.path.join(destination, DEFAULT_DOWNLOADS_MANIFEST_NAME)


class OrderedHelpGroup(click.Group):
    """Group that prints commands in a custom help order."""

    def list_commands(self, ctx):
        preferred = ["search", "process", "download", "napl", "user"]
        remaining = sorted(name for name in self.commands if name not in preferred)
        return [name for name in preferred if name in self.commands] + remaining


class ServiceError(click.ClickException):
    exit_code = 2


class _CatalogOutputLogger:
    def __init__(self, logger):
        self.logger = logger

    def info(self, message, *args, **kwargs):
        click.echo(message % args if args else message)

    def __getattr__(self, name):
        return getattr(self.logger, name)


def handle_service_errors(source: str):
    def decorator(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            try:
                return func(*args, **kwargs)
            except EODMS_SERVICE_ERRORS as exc:
                logging.getLogger("eodms_cli").error(
                    "Service error [%s]: %s", source, exc
                )
                raise ServiceError(f"Service error [{source}]: {exc}") from exc

        return wrapper

    return decorator


def _default_config_path() -> str:
    user_home = os.environ.get("USERPROFILE") or os.path.expanduser("~")
    return os.path.join(user_home, ".eodms", "config.ini")


def _load_config_utils(config_path: Optional[str] = None) -> config_util.ConfigUtils:
    cfg = config_util.ConfigUtils(config_path=config_path)
    cfg.import_config()
    return cfg


def _resolve_cli_user_agent_version() -> str:
    env_version = os.environ.get(_CLI_UA_VERSION_ENV_VAR, "").strip()
    if env_version:
        return env_version

    return _CLI_UA_VERSION


def _patch_search_user_agent() -> None:
    global _SEARCH_UA_PATCHED
    if _SEARCH_UA_PATCHED:
        return

    base_method = getattr(search.Search_API, "_default_user_agent", None)
    if not callable(base_method):
        _SEARCH_UA_PATCHED = True
        return

    cli_token = f"eodms-cli/{_resolve_cli_user_agent_version()}"

    def _default_user_agent_with_cli() -> str:
        try:
            base_ua = str(base_method() or "").strip()
        except TypeError:
            # Compatibility fallback for older implementations that are bound instance methods.
            base_ua = str(base_method(search.Search_API) or "").strip()
        if cli_token in base_ua:
            return base_ua
        if base_ua:
            return f"{base_ua} {cli_token}"
        return cli_token

    setattr(search.Search_API, "_default_user_agent", staticmethod(_default_user_agent_with_cli))
    _SEARCH_UA_PATCHED = True


def _resolve_cli_log_path(raw_log_path: Optional[str]) -> str:
    base_dir = os.path.dirname(os.path.abspath(__file__))
    log_path = (raw_log_path or "").strip()

    if not log_path:
        return os.path.join(base_dir, "log", CLI_DEFAULT_LOG_NAME)

    if not os.path.isabs(log_path):
        log_path = os.path.join(base_dir, log_path)

    if os.path.isdir(log_path):
        return os.path.join(log_path, CLI_DEFAULT_LOG_NAME)

    # Keep prompt and CLI logs separated when an old shared filename is used.
    if os.path.basename(log_path).lower() in {
        "logger.log",
        "prompt.log",
        "cli.log",
        "eodms_prompt.log",
    }:
        return os.path.join(os.path.dirname(log_path), CLI_DEFAULT_LOG_NAME)

    return log_path


def _load_cli_log_path(config_path: Optional[str] = None) -> str:
    cfg = _load_config_utils(config_path)
    raw_log_path = cfg.get("Paths", "log")

    return _resolve_cli_log_path(raw_log_path)


def _load_cli_log_datefmt(config_path: Optional[str] = None) -> str:
    cfg = _load_config_utils(config_path)
    return cfg.get_logging_datefmt(CLI_DEFAULT_LOG_DATEFMT)


def _load_cli_log_level(config_path: Optional[str] = None) -> int:
    cfg = _load_config_utils(config_path)
    return cfg.get_logging_level(CLI_DEFAULT_LOG_LEVEL)


def _setup_file_logger(log_name: str, log_path: str, level: int = logging.DEBUG,
                       datefmt: str = CLI_DEFAULT_LOG_DATEFMT) -> logging.Logger:
    logger = logging.getLogger(log_name)
    logger.setLevel(level)
    logger.propagate = False

    formatter = logging.Formatter(
        "%(asctime)s - %(levelname)s - %(message)s",
        datefmt=datefmt,
    )

    target_path = os.path.abspath(log_path)
    log_dir = os.path.dirname(target_path)
    if log_dir:
        os.makedirs(log_dir, exist_ok=True)

    existing_handler = None
    for handler in list(logger.handlers):
        if isinstance(handler, handlers.RotatingFileHandler):
            existing_path = getattr(handler, "baseFilename", None)
            if existing_path and os.path.abspath(existing_path) == target_path:
                existing_handler = handler
            else:
                logger.removeHandler(handler)
                handler.close()

    if existing_handler is None:
        existing_handler = handlers.RotatingFileHandler(
            target_path,
            maxBytes=500000,
            backupCount=2,
            encoding="utf-8",
        )
        logger.addHandler(existing_handler)

    existing_handler.setLevel(level)
    existing_handler.setFormatter(formatter)
    return logger


def _setup_package_logger(log_path: str, level: int = logging.INFO,
                          datefmt: str = CLI_DEFAULT_LOG_DATEFMT) -> None:
    package_logger = logging.getLogger("eodms")
    package_logger.setLevel(level)
    package_logger.propagate = False

    formatter = logging.Formatter(
        "%(asctime)s - %(levelname)s - %(name)s - %(message)s",
        datefmt=datefmt,
    )

    target_path = os.path.abspath(log_path)
    log_dir = os.path.dirname(target_path)
    if log_dir:
        os.makedirs(log_dir, exist_ok=True)

    file_handler = None
    stream_handler = None
    cli_logger = logging.getLogger("eodms_cli")
    target_path = os.path.abspath(log_path)
    for handler in cli_logger.handlers:
        if isinstance(handler, handlers.RotatingFileHandler):
            existing_path = getattr(handler, "baseFilename", None)
            if existing_path and os.path.abspath(existing_path) == target_path:
                file_handler = handler
                break

    for handler in list(package_logger.handlers):
        if isinstance(handler, handlers.RotatingFileHandler):
            existing_path = getattr(handler, "baseFilename", None)
            if file_handler is handler or (existing_path and os.path.abspath(existing_path) == target_path):
                file_handler = handler
            else:
                package_logger.removeHandler(handler)
                handler.close()
        elif isinstance(handler, logging.StreamHandler) and not isinstance(handler, handlers.RotatingFileHandler):
            stream_handler = handler
        elif isinstance(handler, logging.NullHandler):
            package_logger.removeHandler(handler)

    if file_handler is None:
        file_handler = handlers.RotatingFileHandler(
            target_path,
            maxBytes=500000,
            backupCount=2,
            encoding="utf-8",
        )
    if file_handler not in package_logger.handlers:
        package_logger.addHandler(file_handler)

    if stream_handler is None:
        stream_handler = logging.StreamHandler()
        package_logger.addHandler(stream_handler)

    for handler in (file_handler, stream_handler):
        if not any(isinstance(log_filter, _StacRateLimitInfoFilter) for log_filter in handler.filters):
            handler.addFilter(_StacRateLimitInfoFilter())

    file_handler.setLevel(level)
    file_handler.setFormatter(formatter)
    stream_handler.setLevel(level)
    stream_handler.setFormatter(formatter)


def _initialize_cli_logging() -> None:
    global _CLI_LOG_INITIALIZED, _CLI_LOG_PATH, _CLI_LOG_DATEFMT, _CLI_LOG_LEVEL
    if _CLI_LOG_INITIALIZED:
        return

    _CLI_LOG_PATH = _load_cli_log_path()
    _CLI_LOG_DATEFMT = _load_cli_log_datefmt()
    _CLI_LOG_LEVEL = _load_cli_log_level()
    _setup_file_logger("eodms_cli", _CLI_LOG_PATH, level=_CLI_LOG_LEVEL, datefmt=_CLI_LOG_DATEFMT)
    _setup_package_logger(_CLI_LOG_PATH, level=_CLI_LOG_LEVEL, datefmt=_CLI_LOG_DATEFMT)

    logging.getLogger("eodms_cli").info("CLI start time: %s", datetime.now().strftime(_CLI_LOG_DATEFMT))
    _CLI_LOG_INITIALIZED = True


def _decode_config_password(raw_password: str) -> str:
    try:
        return base64.b64decode(raw_password).decode("utf-8")
    except binascii.Error:
        return base64.b64decode(raw_password + "========").decode("utf-8")


def _load_credentials_from_config(config_path: Optional[str] = None) -> Tuple[Optional[str], Optional[str]]:
    cfg = _load_config_utils(config_path)

    username = str(cfg.get("Credentials", "username") or "").strip() or None

    encoded = str(cfg.get("Credentials", "password") or "").strip()
    password = None
    if encoded:
        try:
            password = _decode_config_password(encoded)
        except Exception:
            password = encoded

    return username, password


def resolve_credentials(username: Optional[str], password: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    if username and password:
        return username, password

    cfg_username, cfg_password = _load_credentials_from_config()
    return username or cfg_username, password or cfg_password


def _load_dds_backoff_interval(config_path: Optional[str] = None) -> int:
    cfg = _load_config_utils(config_path)

    for option_name in ("backoff_interval", "back_interval"):
        value = str(cfg.get("DDS", option_name) or "").strip()
        try:
            parsed = int(value)
            if parsed > 0:
                return parsed
        except ValueError:
            continue

    return DEFAULT_DDS_BACKOFF_SECONDS


def _load_dds_concurrent_downloads(config_path: Optional[str] = None) -> int:
    cfg = _load_config_utils(config_path)
    value = str(cfg.get("DDS", "concurrent_downloads") or "").strip()
    try:
        parsed = int(value)
        if parsed > 0:
            return parsed
    except ValueError:
        pass

    return DEFAULT_DDS_CONCURRENT_DOWNLOADS


def _load_search_input_chunk_size(config_path: Optional[str] = None) -> int:
    cfg = _load_config_utils(config_path)
    value = str(cfg.get("Search", "input_chunk_size") or "").strip()
    try:
        parsed = int(value)
        if parsed > 0:
            return parsed
    except ValueError:
        pass

    return 10


def _save_credentials_to_config(username: str, password: str,
                                config_path: Optional[str] = None) -> str:
    cfg = _load_config_utils(config_path)
    cfg.set("Credentials", "username", username)
    encoded_password = base64.b64encode(password.encode("utf-8")).decode("utf-8")
    cfg.set("Credentials", "password", encoded_password)
    cfg.write()

    return cfg.get_filename()


def parse_aoi_file(aoi_file: str) -> List[Dict[str, Any]]:
    """Read polygon features from a geospatial file and return WKT geometries."""
    try:
        with fiona.open(aoi_file) as src:
            features = list(src)
    except Exception as exc:
        raise ValueError(f"Could not open AOI file '{aoi_file}': {exc}")

    polygons: List[Dict[str, Any]] = []
    for feature in features:
        geom = feature.get("geometry")
        if geom is None or geom.get("type") not in ("Polygon", "MultiPolygon"):
            continue
        name = (feature.get("properties") or {}).get("name")
        polygons.append({"name": name, "wkt": shape(geom).wkt})

    if not polygons:
        raise ValueError("No polygon geometries found in AOI file.")
    if len(polygons) > 5:
        raise ValueError(f"AOI file contains {len(polygons)} polygons; maximum is 5.")

    return polygons


def parse_bbox(bbox: Optional[str]) -> Optional[List[float]]:
    if not bbox:
        return None

    try:
        bbox_list = [float(x.strip()) for x in bbox.split(",")]
    except ValueError as exc:
        raise click.BadParameter(f"Invalid bbox values: {exc}")

    if len(bbox_list) != 4:
        raise click.BadParameter("Bounding box must contain exactly 4 values: west,south,east,north")

    return bbox_list


def save_items_geojson(items: Optional[List[Dict[str, Any]]], output_file: str) -> None:
    feature_collection = {
        "type": "FeatureCollection",
        "features": items or [],
    }

    with open(output_file, "w", encoding="utf-8") as out_f:
        json.dump(feature_collection, out_f, indent=2)

    click.echo(f"Saved {len(feature_collection['features'])} item(s) to {os.path.abspath(output_file)}")


def _get_delimiter_for_file(file_path: str) -> str:
    """Return delimiter based on file extension (CSV or TSV)."""
    lower_name = str(file_path or "").strip().lower()
    if lower_name.endswith(".csv"):
        return ","
    return "\t"


def _read_tabular_rows(input_file: str) -> Tuple[List[str], List[Dict[str, str]]]:
    """Read CSV or TSV rows based on file extension."""
    delimiter = _get_delimiter_for_file(input_file)
    try:
        with open(input_file, "r", encoding="utf-8-sig", newline="") as src:
            reader = csv.DictReader(src, delimiter=delimiter)
            if not reader.fieldnames:
                raise click.ClickException("Input file must include a header row.")
            return list(reader.fieldnames), [dict(row) for row in reader]
    except click.ClickException:
        raise
    except Exception as exc:
        raise click.ClickException(f"Failed to read input '{input_file}': {exc}")


def _write_tabular_rows(output_file: str, fieldnames: List[str], rows: List[Dict[str, Any]]) -> None:
    """Write CSV or TSV rows based on output file extension."""
    delimiter = _get_delimiter_for_file(output_file)
    try:
        with open(output_file, "w", encoding="utf-8", newline="") as out_f:
            writer = csv.DictWriter(out_f, fieldnames=fieldnames, delimiter=delimiter)
            writer.writeheader()
            for row in rows:
                writer.writerow({
                    field_name: "" if row.get(field_name) is None else str(row.get(field_name))
                    for field_name in fieldnames
                })
    except Exception as exc:
        raise click.ClickException(f"Failed to write output '{output_file}': {exc}")


def _read_tsv_rows(input_file: str) -> Tuple[List[str], List[Dict[str, str]]]:
    """Deprecated: use _read_tabular_rows instead."""
    return _read_tabular_rows(input_file)


def _write_tsv_rows(output_file: str, fieldnames: List[str], rows: List[Dict[str, Any]]) -> None:
    """Deprecated: use _write_tabular_rows instead."""
    _write_tabular_rows(output_file, fieldnames, rows)


def _write_input_rows_geojson(output_file: str, rows: List[Dict[str, Any]], geometry_field: str = "geometry") -> int:
    """Write matched input rows as a GeoJSON FeatureCollection.

    Only rows with a valid GeoJSON object in `geometry_field` are emitted.
    """
    features: List[Dict[str, Any]] = []

    for row in rows:
        raw_geometry = row.get(geometry_field)
        geometry_obj: Optional[Dict[str, Any]] = None

        if isinstance(raw_geometry, dict):
            geometry_obj = raw_geometry
        elif isinstance(raw_geometry, str):
            raw_geometry = raw_geometry.strip()
            if raw_geometry:
                try:
                    parsed = json.loads(raw_geometry)
                except json.JSONDecodeError:
                    parsed = None
                if isinstance(parsed, dict):
                    geometry_obj = parsed

        if not isinstance(geometry_obj, dict):
            continue

        try:
            # Validate and normalize geometry via Shapely before writing GeoJSON.
            parsed_geom = shape(geometry_obj)
            if parsed_geom.is_empty:
                continue
            geometry_obj = mapping(parsed_geom)
        except Exception:
            continue

        properties = {
            str(key): value
            for key, value in row.items()
            if key != geometry_field
        }

        features.append({
            "type": "Feature",
            "geometry": geometry_obj,
            "properties": properties,
        })

    with open(output_file, "w", encoding="utf-8") as out_f:
        json.dump({"type": "FeatureCollection", "features": features}, out_f, indent=2)

    return len(features)


def _get_tsv_order_key_column(fieldnames: List[str]) -> Optional[str]:
    normalized = {str(name).strip().lower(): name for name in fieldnames}
    return (
        normalized.get("order_keys")
        or normalized.get("order_key")
        or normalized.get("orderkey")
    )


def _build_input_queryable_filter(
    row: Dict[str, Any], queryable_fields: List[str]
) -> Optional[str]:
    predicates = []
    for field_name in queryable_fields:
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_:.]*", field_name):
            raise click.ClickException(
                f"Input column '{field_name}' is not a valid CQL2 queryable name."
            )
        value = str(row.get(field_name) or "").strip()
        if value:
            predicates.append(
                f"{field_name} = {_quote_cql2_text_string(value)}"
            )

    return " AND ".join(predicates) if predicates else None


def _get_tsv_datetime_column(fieldnames: List[str]) -> Optional[str]:
    normalized = {str(name).strip().lower(): name for name in fieldnames}
    return (
        normalized.get("datetime")
        or normalized.get("datetime_start")
        or normalized.get("timestamp")
    )


def _extract_item_title(item: Dict[str, Any]) -> Optional[str]:
    if not isinstance(item, dict):
        return None

    value = item.get("title")
    if value is not None and str(value).strip():
        return str(value)

    props = item.get("properties")
    if isinstance(props, dict):
        value = props.get("title")
        if value is not None and str(value).strip():
            return str(value)

    return None


def _build_enriched_row(row: Dict[str, Any], matched_items_list: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Consolidate all matched items for an order_key into a single row.

    UUIDs and spatial resolutions are ';'-joined across all hits; geometry
    and timestamp are taken from the first hit only.
    """
    enriched_row = dict(row)
    enriched_row["uuids"] = ""
    enriched_row["geometry"] = ""
    enriched_row["spatial_resolution"] = ""
    enriched_row["timestamp"] = ""

    uuids: List[str] = []
    spatial_resolutions: List[str] = []
    for index, matched_item in enumerate(matched_items_list):
        item_uuid = _extract_item_uuid(matched_item)
        if item_uuid is not None:
            uuids.append(str(item_uuid))
        spatial_resolutions.extend(_extract_search_spatial_resolutions(matched_item))
        if index == 0:
            item_geometry = matched_item.get("geometry") if isinstance(matched_item, dict) else None
            if isinstance(item_geometry, dict):
                enriched_row["geometry"] = json.dumps(item_geometry, separators=(",", ":"))
            item_timestamp = _extract_search_timestamp(matched_item)
            if item_timestamp is not None:
                enriched_row["timestamp"] = item_timestamp

    enriched_row["uuids"] = ";".join(uuids)
    enriched_row["spatial_resolution"] = ";".join(spatial_resolutions)
    return enriched_row


def _matches_title_or_order_key(item: Dict[str, Any], order_key: str) -> bool:
    if not order_key:
        return False

    expected = str(order_key).strip()
    if not expected:
        return False

    item_order_key = _extract_order_key(item)
    if item_order_key and str(item_order_key).strip() == expected:
        return True

    item_title = _extract_item_title(item)
    if item_title and expected in str(item_title):
        return True

    return False


def _extract_search_dates_for_row(datetime_value: str) -> List[str]:
    """Return calendar date(s) (YYYY-MM-DD) covered by a datetime value/range."""

    def _coerce_to_utc_datetime(raw_value: str) -> Optional[datetime]:
        parsed = _parse_iso_datetime(raw_value)
        if parsed is not None:
            return parsed

        try:
            date_only = datetime.strptime(raw_value, "%Y-%m-%d")
            return date_only.replace(tzinfo=timezone.utc)
        except ValueError:
            return None

    value = str(datetime_value or "").strip()
    if not value:
        return []

    if "/" in value:
        start_raw, end_raw = value.split("/", 1)
    else:
        start_raw, end_raw = value, value

    start_dt = _coerce_to_utc_datetime(str(start_raw).strip())
    end_dt = _coerce_to_utc_datetime(str(end_raw).strip())
    if start_dt is None or end_dt is None:
        return []

    start_date = min(start_dt, end_dt).date()
    end_date = max(start_dt, end_dt).date()

    dates: List[str] = []
    cursor = start_date
    while cursor <= end_date:
        dates.append(cursor.isoformat())
        cursor += timedelta(days=1)

    return dates


def _extract_search_spatial_resolutions(item: Dict[str, Any]) -> List[str]:
    if not isinstance(item, dict):
        return []

    props = item.get("properties")
    containers = [item]
    if isinstance(props, dict):
        containers.append(props)

    for container in containers:
        for key, value in container.items():
            normalized_key = re.sub(r"[^a-z0-9]", "", str(key).lower())
            if normalized_key != "spatialresolution" or value is None:
                continue
            values = value if isinstance(value, (list, tuple)) else [value]
            resolutions = [
                str(resolution).strip()
                for resolution in values
                if resolution is not None and str(resolution).strip()
            ]
            if resolutions:
                return resolutions

    return []


def _extract_search_timestamp(item: Dict[str, Any]) -> Optional[str]:
    if not isinstance(item, dict):
        return None

    props = item.get("properties")
    containers = [item]
    if isinstance(props, dict):
        containers.append(props)

    for container in containers:
        for key in (
            "timestamp",
            "datetime",
            "date",
            "updated",
            "updated_at",
            "start_datetime",
            "acquisition_datetime",
        ):
            value = container.get(key)
            if value is not None and str(value).strip():
                return str(value)

    return None


def _extract_thumbnail_url(item: Dict[str, Any]) -> Optional[str]:
    if not isinstance(item, dict):
        return None

    # Prefer STAC assets that typically hold browse imagery.
    assets = item.get("assets")
    if isinstance(assets, dict):
        for asset_key in ("thumbnail", "thumb", "quicklook", "browse", "overview", "preview"):
            asset = assets.get(asset_key)
            if isinstance(asset, dict):
                href = asset.get("href")
                if href is not None and str(href).strip():
                    return str(href)

        # Fall back to any asset that has a non-empty href.
        for asset in assets.values():
            if isinstance(asset, dict):
                href = asset.get("href")
                if href is not None and str(href).strip():
                    return str(href)

    # Alternate STAC shape using links with rel hints.
    links = item.get("links")
    if isinstance(links, list):
        for link in links:
            if not isinstance(link, dict):
                continue
            rel = str(link.get("rel") or "").strip().lower()
            if rel in ("thumbnail", "preview", "icon"):
                href = link.get("href")
                if href is not None and str(href).strip():
                    return str(href)

    return None


def _quote_cql2_text_string(value: str) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def _chunk_values(values: List[str], chunk_size: int) -> List[List[str]]:
    resolved_chunk_size = max(1, int(chunk_size or 1))
    return [values[idx:idx + resolved_chunk_size] for idx in range(0, len(values), resolved_chunk_size)]


def _split_datetime_range_by_window(
    datetime_range: str, window_days: int = 1
) -> Optional[List[str]]:
    if "/" not in datetime_range:
        return [datetime_range]

    if window_days < 1:
        raise ValueError("The date window size must be at least one day.")

    start_text, end_text = (part.strip() for part in datetime_range.split("/", 1))
    if not start_text or not end_text or start_text == ".." or end_text == "..":
        return None

    def parse_bound(value: str, is_end: bool) -> datetime:
        if re.fullmatch(r"\d{4}", value):
            year = int(value)
            if is_end:
                return datetime(year, 12, 31, 23, 59, 59, 999999, tzinfo=timezone.utc)
            return datetime(year, 1, 1, tzinfo=timezone.utc)

        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            parsed = datetime.fromisoformat(value).replace(tzinfo=timezone.utc)
            if is_end:
                parsed += timedelta(days=1) - timedelta(microseconds=1)
            return parsed

        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)

    try:
        start = parse_bound(start_text, is_end=False)
        end = parse_bound(end_text, is_end=True)
    except ValueError:
        return None
    if start > end:
        raise ValueError("The --datetime range start must be before its end.")

    date_range_days = (end.date() - start.date()).days + 1
    if window_days > date_range_days:
        raise ValueError(
            f"--window-days cannot exceed the date range ({date_range_days} day(s))."
        )

    window_start_date = datetime(start.year, start.month, start.day, tzinfo=timezone.utc)
    window_ranges = []
    while window_start_date <= end:
        window_end_bound = (
            window_start_date + timedelta(days=window_days) - timedelta(microseconds=1)
        )
        window_start = max(start, window_start_date)
        window_end = min(end, window_end_bound)
        window_ranges.append(
            f"{window_start.isoformat(timespec='microseconds').replace('+00:00', 'Z')}/"
            f"{window_end.isoformat(timespec='microseconds').replace('+00:00', 'Z')}"
        )
        window_start_date += timedelta(days=window_days)
    return window_ranges


def _search_items_by_filter(search_api, collection: str, filter_text: str, limit: int, log_attempt: bool = False) -> List[Dict[str, Any]]:
    resolved_limit = max(1, int(limit or 1))

    if log_attempt:
        logging.getLogger("eodms_cli").debug(
            f"STAC search: collection={collection}, filter={filter_text[:100]}..., limit={resolved_limit}"
        )

    try:
        try:
            items = search_api.stac_search(
                collections=[collection],
                limit=resolved_limit,
                filter=filter_text,
                filter_lang="cql2-text",
            )
        except (AttributeError, TypeError):
            items = search_api.search_multiple_geometries(
                s_intersect_list=[{"name": None, "wkt": None}],
                collection=collection,
                datetime_range=None,
                bbox=None,
                limit=resolved_limit,
                filter_text=filter_text,
            )
    except Exception:
        raise

    if items is None:
        return []
    if isinstance(items, dict):
        features = items.get("features")
        if isinstance(features, list):
            return [item for item in features if isinstance(item, dict)]
        return [items]
    return [item for item in list(items) if isinstance(item, dict)]


def _search_items_by_order_keys(search_api, collection: str, order_keys: List[str],
                                chunk_size: int = 100, log_attempts: bool = False,
                                additional_filter: Optional[str] = None) -> Dict[str, List[Dict[str, Any]]]:
    """Search for items by order_keys. Returns all matching items grouped by order_key."""
    matched_items: Dict[str, List[Dict[str, Any]]] = {}
    cleaned_order_keys = []
    seen_order_keys = set()

    for raw_order_key in order_keys:
        order_key = str(raw_order_key or "").strip()
        if not order_key or order_key in seen_order_keys:
            continue
        cleaned_order_keys.append(order_key)
        seen_order_keys.add(order_key)

    for order_key_chunk in _chunk_values(cleaned_order_keys, chunk_size):
        if not order_key_chunk:
            continue

        like_patterns = {
            order_key: re.compile(''.join(
                '.*' if char == '%' else '.' if char == '_' else re.escape(char)
                for char in order_key
            ))
            for order_key in order_key_chunk
            if '%' in order_key
        }
        chunk_filter = " OR ".join(
            f"order_key {'LIKE' if '%' in order_key else '='} "
            f"{_quote_cql2_text_string(order_key)}"
            for order_key in order_key_chunk
        )
        if additional_filter:
            chunk_filter = f"({chunk_filter}) AND ({additional_filter})"
        items = _search_items_by_filter(
            search_api,
            collection,
            f"({chunk_filter})",
            limit=len(order_key_chunk) * 10,  # Allow multiple items per order_key
            log_attempt=log_attempts,
        )

        for item in items:
            found_order_key = _extract_order_key(item)
            if not found_order_key:
                continue
            for order_key in order_key_chunk:
                pattern = like_patterns.get(order_key)
                matches = (
                    pattern.fullmatch(found_order_key) is not None
                    if pattern is not None else found_order_key == order_key
                )
                if matches:
                    matched_items.setdefault(order_key, []).append(item)

    return matched_items


def make_aaa(username: Optional[str], password: Optional[str], environment: str):
    if username and password:
        return aaa.AAA_API(username, password, environment)
    return None


def make_dds(aaa_api, environment: str):
    try:
        return dds.DDS_API(aaa_api, environment=environment)
    except TypeError:
        return dds.DDS_API(aaa_api, environment)


def make_search(aaa_api, environment: str):
    _patch_search_user_agent()
    try:
        search_api = search.Search_API(aaa_api=aaa_api, environment=environment)
    except TypeError:
        search_api = search.Search_API(aaa_api, environment)
    return search_api


def make_processes(aaa_api, environment: str):
    try:
        return Processes_API(aaa_api=aaa_api, environment=environment)
    except TypeError:
        return Processes_API(aaa_api, environment)


def make_rapi(username: str, password: str, environment: str):
    rapi_api = EODMSRAPI(username, password)
    if environment == "staging":
        domain = eodms_config.get_domain_config("staging")["domain"].rstrip("/")
        rapi_api.set_root_url(f"{domain}/wes/rapi")
    return rapi_api


def _napl_api_request(service_domain: str, path: str, method: str = "GET",
                      payload: Optional[Dict[str, Any]] = None,
                      headers: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    request_headers = {"Accept": "application/json"}
    request_headers.update(headers or {})
    body = None
    if payload is not None:
        request_headers["Content-Type"] = "application/json"
        body = json.dumps(payload).encode("utf-8")

    request = Request(
        f"{service_domain.rstrip('/')}/napl/v1/{path.lstrip('/')}",
        data=body,
        headers=request_headers,
        method=method,
    )
    try:
        with urlopen(request, timeout=35) as response:
            status = response.status
            response_body = response.read()
    except HTTPError as exc:
        status = exc.code
        response_body = exc.read()
    except URLError as exc:
        raise click.ClickException(
            f"[eodms-cli] Could not reach the NAPL order service: {exc.reason}"
        ) from exc

    try:
        response_data = json.loads(response_body.decode("utf-8")) if response_body else {}
    except (UnicodeDecodeError, json.JSONDecodeError):
        response_data = {"raw": response_body.decode("utf-8", errors="replace")}

    if status < 200 or status >= 300:
        if isinstance(response_data, dict):
            message = response_data.get("message") or response_data.get("error") or response_data.get("detail")
            invalid_items = response_data.get("invalid_items")
            if invalid_items:
                message = f"{message or 'Request rejected.'} Invalid item UUID(s): {', '.join(map(str, invalid_items))}"
        else:
            message = None
        message = message or json.dumps(response_data)
        raise click.ClickException(
            f"[eodms-cli] NAPL order service returned HTTP {status}: {message}"
        )
    if not isinstance(response_data, dict):
        raise click.ClickException(
            "[eodms-cli] NAPL order service returned an unexpected response."
        )
    return response_data


def _user_api_request(service_domain: str, username: str, method: str = "GET",
                      payload: Optional[Dict[str, Any]] = None,
                      headers: Optional[Dict[str, str]] = None) -> Any:
    request_headers = {"Accept": "application/json"}
    request_headers.update(headers or {})
    body = None
    if payload is not None:
        request_headers["Content-Type"] = "application/json"
        body = json.dumps(payload).encode("utf-8")

    profile_path = f"/aaa/v1/users/{quote(username, safe='')}"
    endpoint = f"{service_domain.rstrip('/')}{profile_path}"
    if method.upper() == "PATCH":
        click.echo(f"Update Profile - PATCH {profile_path}")
    request = Request(
        endpoint,
        data=body,
        headers=request_headers,
        method=method,
    )
    retry_after = None
    try:
        with urlopen(request, timeout=35) as response:
            status = response.status
            response_body = response.read()
            response_headers = getattr(response, "headers", None)
            retry_after = response_headers.get("Retry-After") if response_headers else None
    except HTTPError as exc:
        status = exc.code
        response_body = exc.read()
        retry_after = exc.headers.get("Retry-After") if exc.headers else None
    except URLError as exc:
        raise click.ClickException(
            f"[eodms-cli] Could not reach the user profile API: {exc.reason}"
        ) from exc

    try:
        response_data = json.loads(response_body.decode("utf-8")) if response_body else {}
    except (UnicodeDecodeError, json.JSONDecodeError):
        response_data = response_body.decode("utf-8", errors="replace")

    if status < 200 or status >= 300:
        if isinstance(response_data, dict):
            message = response_data.get("message") or response_data.get("error") or response_data.get("detail")
            # If no standard error fields, include full response for debugging
            if not message:
                message = json.dumps(response_data)
        else:
            message = response_data
        if status == 429:
            retry_hint = _format_retry_after(retry_after)
            message = f"{message}. {retry_hint or 'The server did not provide a Retry-After value.'}"
        # Always include full response data for debugging
        full_response = f"Full response: {json.dumps(response_data)}" if isinstance(response_data, dict) else ""
        error_msg = f"[eodms-cli] User profile API returned HTTP {status}: {message}"
        if full_response:
            error_msg += f"\n{full_response}"
        raise click.ClickException(error_msg)
    return response_data


def _format_retry_after(value: Optional[str], now: Optional[datetime] = None) -> Optional[str]:
    if not value:
        return None

    current_time = now or datetime.now(timezone.utc)
    try:
        delay_seconds = int(value.strip())
        if delay_seconds < 0:
            return None
        retry_time = current_time + timedelta(seconds=delay_seconds)
    except ValueError:
        try:
            retry_time = parsedate_to_datetime(value)
        except (TypeError, ValueError, OverflowError):
            return None
        if retry_time.tzinfo is None:
            retry_time = retry_time.replace(tzinfo=timezone.utc)
        retry_time = retry_time.astimezone(timezone.utc)
    except OverflowError:
        return None

    return f"Retry after {retry_time.strftime('%Y-%m-%d %H:%M:%S UTC')}"


def _prepare_user_profile_patch(payload: Dict[str, Any]) -> Dict[str, Any]:
    if "personal-information" not in payload:
        return payload

    profile_fields = USER_PROFILE_FIELDS | {"personal-information", "environment", "organization"}
    unsupported_fields = sorted(set(payload) - profile_fields)
    if unsupported_fields:
        raise click.ClickException(
            f"Unsupported profile field(s): {', '.join(unsupported_fields)}. "
            f"Supported fields: {', '.join(sorted(USER_PROFILE_FIELDS))}."
        )

    personal_information = payload["personal-information"]
    if not isinstance(personal_information, dict):
        raise click.ClickException("The 'personal-information' profile section must be a JSON object.")

    patch = {field: payload[field] for field in USER_PROFILE_FIELDS if field in payload}
    patch.update({
        field: personal_information[field]
        for field in USER_PROFILE_FIELDS
        if field in personal_information and personal_information[field] is not None
    })

    identification = personal_information.get("identification")
    if isinstance(identification, dict):
        name = identification.get("name")
        if isinstance(name, dict):
            for source_field, target_field in (("given-name", "given_name"), ("surname", "surname")):
                value = name.get(source_field)
                if value is not None:
                    patch[target_field] = value

    contact_information = personal_information.get("contact-information")
    if isinstance(contact_information, dict):
        for field in ("address", "email"):
            value = contact_information.get(field)
            if value is not None:
                patch[field] = value

    environment = payload.get("environment")
    if isinstance(environment, dict) and environment.get("language") is not None:
        patch["language"] = environment["language"]

    if not patch:
        raise click.ClickException("The profile file contains no supported fields to update.")
    return patch


def _normalize_status(value: Optional[str]) -> str:
    if not value:
        return ""
    return "".join(ch for ch in str(value).upper() if ch.isalnum())


def _extract_dds_status(item_info: Any) -> Optional[str]:
    if not isinstance(item_info, dict):
        return None

    for key in ("status", "item_status", "itemStatus", "state"):
        value = item_info.get(key)
        if value is not None and str(value).strip():
            return str(value)

    props = item_info.get("properties")
    if isinstance(props, dict):
        for key in ("status", "item_status", "itemStatus", "state"):
            value = props.get(key)
            if value is not None and str(value).strip():
                return str(value)

    return None


def _extract_dds_timestamp(item_info: Any) -> Optional[str]:
    if not isinstance(item_info, dict):
        return None

    for key in (
        "last_update",
        "lastUpdate",
        "timestamp",
        "updated",
        "updated_at",
        "date",
        "datetime",
    ):
        value = item_info.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()

    props = item_info.get("properties")
    if isinstance(props, dict):
        for key in (
            "last_update",
            "lastUpdate",
            "timestamp",
            "updated",
            "updated_at",
            "date",
            "datetime",
        ):
            value = props.get(key)
            if value is not None and str(value).strip():
                return str(value).strip()

    return None


def _extract_dds_download_filename(item_info: Dict[str, Any], item_uuid: str) -> Optional[str]:
    if not isinstance(item_info, dict):
        return None

    download_url = item_info.get("download_url")
    if download_url is not None and str(download_url).strip():
        parsed = urlsplit(str(download_url).strip())
        file_name = unquote(os.path.basename(parsed.path or "")).strip()
        if file_name:
            return file_name

    for key in ("filename", "file_name", "name", "title"):
        value = item_info.get(key)
        if value is None:
            continue
        file_name = str(value).strip()
        if file_name:
            return file_name

    if item_uuid:
        return f"{item_uuid}.zip"

    return None


def _coerce_http_status_code(value: Any) -> Optional[int]:
    if value is None:
        return None

    if isinstance(value, bool):
        return None

    if isinstance(value, int):
        return value if 100 <= value <= 599 else None

    value_str = str(value).strip()
    if not value_str:
        return None

    if value_str.isdigit():
        code = int(value_str)
        return code if 100 <= code <= 599 else None

    match = re.search(r"\b([1-5][0-9]{2})\b", value_str)
    if not match:
        return None

    code = int(match.group(1))
    return code if 100 <= code <= 599 else None


def _extract_http_status_code(payload: Any) -> Optional[int]:
    if payload is None:
        return None

    if isinstance(payload, dict):
        for key in (
            "http_response_code",
            "http_status_code",
            "status_code",
            "response_code",
            "http_status",
            "status",
            "code",
        ):
            code = _coerce_http_status_code(payload.get(key))
            if code is not None:
                return code

        nested_response = payload.get("response")
        nested_code = _extract_http_status_code(nested_response)
        if nested_code is not None:
            return nested_code

    for attr in (
        "http_response_code",
        "http_status_code",
        "status_code",
        "response_code",
        "http_status",
        "status",
        "code",
    ):
        code = _coerce_http_status_code(getattr(payload, attr, None))
        if code is not None:
            return code

    nested_response = getattr(payload, "response", None)
    nested_code = _extract_http_status_code(nested_response)
    if nested_code is not None:
        return nested_code

    return _coerce_http_status_code(payload)


def _write_jsonl_rows_atomic(file_path: str, rows: List[Dict[str, Any]]) -> None:
    target_path = os.path.abspath(file_path)
    target_dir = os.path.dirname(target_path)
    if target_dir:
        os.makedirs(target_dir, exist_ok=True)

    temp_path = f"{target_path}.tmp.{os.getpid()}.{threading.get_ident()}"
    try:
        with open(temp_path, "w", encoding="utf-8") as out_f:
            for row in rows:
                out_f.write(json.dumps(row, ensure_ascii=True) + "\n")
            out_f.flush()
            os.fsync(out_f.fileno())

        os.replace(temp_path, target_path)

        if target_dir:
            try:
                dir_fd = os.open(target_dir, os.O_RDONLY)
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
            except Exception:
                pass
    finally:
        if os.path.exists(temp_path):
            try:
                os.remove(temp_path)
            except OSError:
                pass


def _append_dds_retry_item(
    retry_file: str,
    collection: str,
    item_uuid: str,
    status: str,
    timestamp: Optional[str] = None,
    http_response_code: Optional[int] = None,
    source: Optional[str] = None,
    file_name: Optional[str] = None,
    file_path: Optional[str] = None,
    download_expires: Optional[int] = None,
    download_expires_at: Optional[str] = None,
    detail: Optional[str] = None,
    update_existing_only: bool = False,
) -> bool:
    retry_path = os.path.abspath(retry_file)
    resolved_timestamp = timestamp or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    normalized_uuid = str(item_uuid or "").strip().lower()
    if not normalized_uuid:
        return False

    deduped_by_uuid: Dict[str, Dict[str, Any]] = {}
    if os.path.exists(retry_path):
        with open(retry_path, "r", encoding="utf-8") as in_f:
            for line in in_f:
                candidate = line.strip()
                if not candidate:
                    continue

                try:
                    row = json.loads(candidate)
                except json.JSONDecodeError:
                    continue

                if not isinstance(row, dict):
                    continue

                row_uuid = str(
                    row.get("uuid")
                    or row.get("id")
                    or row.get("item_id")
                    or row.get("itemId")
                    or ""
                ).strip()
                if not row_uuid:
                    continue

                deduped_by_uuid[row_uuid.lower()] = {
                    "collection": str(row.get("collection") or "").strip(),
                    "uuid": row_uuid,
                    "status": str(row.get("status") or "").strip(),
                    "timestamp": str(row.get("timestamp") or "").strip()
                    or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "http_response_code": _extract_http_status_code(row),
                    "source": str(row.get("source") or "").strip(),
                    "file_name": str(row.get("file_name") or "").strip(),
                    "file_path": str(row.get("file_path") or "").strip(),
                    "download_expires": row.get("download_expires"),
                    "download_expires_at": str(row.get("download_expires_at") or "").strip(),
                    "detail": str(row.get("detail") or "").strip(),
                }

    current_row = deduped_by_uuid.get(normalized_uuid)
    if current_row is None and update_existing_only:
        return False

    if current_row is None:
        current_row = {
            "collection": str(collection or "").strip(),
            "uuid": str(item_uuid).strip(),
            "status": str(status or "").strip(),
            "timestamp": resolved_timestamp,
        }
    else:
        current_row["collection"] = str(collection or current_row.get("collection") or "").strip()
        current_row["status"] = str(status or current_row.get("status") or "").strip()
        current_row["timestamp"] = resolved_timestamp

    if http_response_code is None:
        current_row.pop("http_response_code", None)
    else:
        current_row["http_response_code"] = int(http_response_code)

    if source is None:
        current_row.pop("source", None)
    else:
        current_row["source"] = str(source).strip()

    if file_name is None:
        current_row.pop("file_name", None)
    else:
        current_row["file_name"] = str(file_name).strip()

    if file_path is None:
        current_row.pop("file_path", None)
    else:
        current_row["file_path"] = str(file_path).strip()

    if download_expires is None:
        current_row.pop("download_expires", None)
    else:
        current_row["download_expires"] = int(download_expires)

    if download_expires_at is None:
        current_row.pop("download_expires_at", None)
    else:
        current_row["download_expires_at"] = str(download_expires_at).strip()

    if detail is None:
        current_row.pop("detail", None)
    else:
        current_row["detail"] = str(detail).strip()

    deduped_by_uuid[normalized_uuid] = current_row

    rows = list(deduped_by_uuid.values())
    rows.sort(key=lambda row: str(row.get("timestamp") or "").strip() or "0000-01-01T00:00:00Z")

    _write_jsonl_rows_atomic(retry_path, rows)

    return True


def _compact_dds_retry_file(retry_file: str) -> int:
    retry_path = os.path.abspath(retry_file)
    if not os.path.exists(retry_path):
        return 0

    deduped: Dict[str, Dict[str, Any]] = {}

    with open(retry_path, "r", encoding="utf-8") as in_f:
        for line in in_f:
            candidate = line.strip()
            if not candidate:
                continue

            try:
                row = json.loads(candidate)
            except json.JSONDecodeError:
                continue

            if not isinstance(row, dict):
                continue

            row_collection = str(row.get("collection", "")).strip()
            row_uuid = str(
                row.get("uuid")
                or row.get("id")
                or row.get("item_id")
                or row.get("itemId")
                or ""
            ).strip()
            row_status = str(row.get("status", "")).strip()

            if not row_collection or not row_uuid:
                continue

            if not row_status:
                continue

            deduped[row_uuid.lower()] = {
                "collection": row_collection,
                "uuid": row_uuid,
                "status": row_status,
                "timestamp": str(row.get("timestamp") or "").strip()
                or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "http_response_code": _extract_http_status_code(row),
                "source": str(row.get("source") or "").strip(),
                "file_name": str(row.get("file_name") or "").strip(),
                "file_path": str(row.get("file_path") or "").strip(),
                "download_expires": row.get("download_expires"),
                "download_expires_at": str(row.get("download_expires_at") or "").strip(),
                "detail": str(row.get("detail") or "").strip(),
            }

    deduped_rows = list(deduped.values())
    deduped_rows.sort(
        key=lambda row: (
            str(row.get("uuid") or "").lower(),
        )
    )

    _write_jsonl_rows_atomic(retry_path, deduped_rows)

    return len(deduped_rows)


def _record_dds_retry(
    retry_file: str,
    collection: str,
    item_uuid: str,
    status: str,
    timestamp: Optional[str] = None,
    http_response_code: Optional[int] = None,
    source: Optional[str] = None,
    file_name: Optional[str] = None,
    file_path: Optional[str] = None,
    download_expires: Optional[int] = None,
    download_expires_at: Optional[str] = None,
    detail: Optional[str] = None,
    update_existing_only: bool = False,
) -> Dict[str, Any]:
    retry_abs_path = os.path.abspath(retry_file)
    retry_rel_path = os.path.relpath(retry_abs_path, os.getcwd())
    retry_rel_path = os.path.normpath(retry_rel_path)
    if not (retry_rel_path.startswith(".") or os.path.isabs(retry_rel_path)):
        retry_rel_path = f".{os.sep}{retry_rel_path}"

    wrote_record = _append_dds_retry_item(
        retry_file=retry_file,
        collection=collection,
        item_uuid=item_uuid,
        status=status,
        timestamp=timestamp,
        http_response_code=http_response_code,
        source=source,
        file_name=file_name,
        file_path=file_path,
        download_expires=download_expires,
        download_expires_at=download_expires_at,
        detail=detail,
        update_existing_only=update_existing_only,
    )

    if not wrote_record and update_existing_only:
        click.echo(
            f"Download manifest update skipped (uuid not present in manifest): "
            f"collection={collection}, uuid={item_uuid}, status={status}"
        )
        return {
            "_dds_retry_logged": False,
            "_dds_retry_skipped": True,
            "_manifest_status": status,
            "collection": collection,
            "uuid": item_uuid,
            "status": status,
            "timestamp": timestamp,
            "http_response_code": http_response_code,
            "source": source,
            "file_name": file_name,
            "file_path": file_path,
            "download_expires": download_expires,
            "download_expires_at": download_expires_at,
            "detail": detail,
        }

    extra_detail = f", detail={detail}" if detail else ""
    extra_http = f", http_response_code={http_response_code}" if http_response_code is not None else ""
    extra_source = f", source={source}" if source else ""
    extra_file_name = f", file_name={file_name}" if file_name else ""
    extra_file_path = f", file_path={file_path}" if file_path else ""
    extra_expires = f", download_expires={download_expires}" if download_expires is not None else ""
    click.echo(
        f"Download manifest updated: collection={collection}, uuid={item_uuid}, "
        f"status={status}{extra_source}{extra_http}{extra_file_name}{extra_file_path}{extra_expires}{extra_detail}, "
        f"manifest={retry_rel_path}"
    )
    if status.lower().find("restoring") > -1 or status.lower().find("queued") > -1:
        click.echo(
            "Replay with: "
            f"py eodms_cli.py download --input \"{retry_rel_path}\""
        )

    return {
        "_dds_retry_logged": True,
        "_manifest_status": status,
        "collection": collection,
        "uuid": item_uuid,
        "status": status,
        "timestamp": timestamp,
        "http_response_code": http_response_code,
        "source": source,
        "file_name": file_name,
        "file_path": file_path,
        "download_expires": download_expires,
        "download_expires_at": download_expires_at,
        "detail": detail,
    }


def _spinner_backoff_wait(wait_seconds: int, label: str) -> None:
    total = int(wait_seconds)
    if total <= 0:
        return

    with _SPINNER_WRITE_LOCK:
        click.echo(f"{label} waiting {total}s...")

    start = time.monotonic()
    last_print_elapsed = 0.0
    _PRINT_INTERVAL = 15

    while True:
        elapsed = time.monotonic() - start
        remaining = int(max(0, total - elapsed + 0.999))
        if remaining <= 0:
            break

        if elapsed - last_print_elapsed >= _PRINT_INTERVAL:
            with _SPINNER_WRITE_LOCK:
                click.echo(f"{label} {remaining}s remaining...")
            last_print_elapsed = elapsed

        time.sleep(1)

    with _SPINNER_WRITE_LOCK:
        click.echo(f"{label} done.")


def download_dds_item(dds_api, collection: str, item_uuid: str, download_dir: str,
                      queued_backoff_seconds: int = DEFAULT_DDS_BACKOFF_SECONDS,
                      retry_file: str = DEFAULT_DDS_RETRY_FILE,
                      update_retry_existing_only: bool = True) -> Optional[Dict[str, Any]]:
    download_dir = _normalize_download_dir(download_dir)
    retry_file = _resolve_downloads_manifest_path(download_dir) if not retry_file else retry_file
    waits = 0

    while True:
        try:
            item_info = dds_api.get_item(collection, item_uuid)
        except Exception as exc:
            http_response_code = _extract_http_status_code(exc)
            click.echo(
                f"DDS get_item failed: collection={collection}, uuid={item_uuid}, "
                f"http_response_code={http_response_code}, error={exc}"
            )
            return _record_dds_retry(
                retry_file=retry_file,
                collection=collection,
                item_uuid=item_uuid,
                status="GetItemError",
                http_response_code=http_response_code,
                source="dds",
                detail=str(exc),
                update_existing_only=update_retry_existing_only,
            )

        if item_info is None:
            click.echo(f"Item not found: collection={collection}, uuid={item_uuid}")
            return _record_dds_retry(
                retry_file=retry_file,
                collection=collection,
                item_uuid=item_uuid,
                status="ItemNotFound",
                source="dds",
                update_existing_only=update_retry_existing_only,
            )

        if not isinstance(item_info, dict):
            http_response_code = _extract_http_status_code(item_info)
            click.echo(
                f"Unexpected DDS item response type: collection={collection}, uuid={item_uuid}, "
                f"http_response_code={http_response_code}, type={type(item_info).__name__}"
            )
            return _record_dds_retry(
                retry_file=retry_file,
                collection=collection,
                item_uuid=item_uuid,
                status="InvalidItemResponse",
                http_response_code=http_response_code,
                source="dds",
                update_existing_only=update_retry_existing_only,
            )

        status_value = _extract_dds_status(item_info)
        normalized_status = _normalize_status(status_value)
        item_timestamp = _extract_dds_timestamp(item_info)
        item_http_response_code = _extract_http_status_code(item_info)
        item_download_expires = item_info.get("download_expires")
        item_download_expires_at = item_info.get("download_expires_at")

        if normalized_status == "QUEUED":
            _record_dds_retry(
                retry_file=retry_file,
                collection=collection,
                item_uuid=item_uuid,
                status="Queued",
                timestamp=item_timestamp,
                http_response_code=item_http_response_code,
                source="dds",
                detail=f"wait_attempt={waits + 1}/{MAX_DDS_QUEUED_WAITS}",
                update_existing_only=update_retry_existing_only,
            )

            if waits >= MAX_DDS_QUEUED_WAITS:
                click.echo(
                    f"Item remained Queued after {MAX_DDS_QUEUED_WAITS} wait(s): "
                    f"collection={collection}, uuid={item_uuid}"
                )
                return _record_dds_retry(
                    retry_file=retry_file,
                    collection=collection,
                    item_uuid=item_uuid,
                    status="QueuedTimeout",
                    timestamp=item_timestamp,
                    http_response_code=item_http_response_code,
                    source="dds",
                    update_existing_only=update_retry_existing_only,
                )

            waits += 1
            click.echo(
                f"DDS item Queued: collection={collection}, uuid={item_uuid}. "
                f"Waiting {queued_backoff_seconds}s before retry ({waits}/{MAX_DDS_QUEUED_WAITS})..."
            )
            _spinner_backoff_wait(
                queued_backoff_seconds,
                f"Backoff wait ({waits}/{MAX_DDS_QUEUED_WAITS}) for {item_uuid}:",
            )
            continue

        if normalized_status in {"ITEMRESTORING", "ITEMSRESTORING"}:
            return _record_dds_retry(
                retry_file=retry_file,
                collection=collection,
                item_uuid=item_uuid,
                status=status_value or "ItemRestoring",
                timestamp=item_timestamp,
                http_response_code=item_http_response_code,
                source="dds",
                update_existing_only=update_retry_existing_only,
            )

        if "download_url" not in item_info:
            click.echo(
                f"Item has no download URL: collection={collection}, uuid={item_uuid}, "
                f"status={status_value or 'unknown'}"
            )
            return _record_dds_retry(
                retry_file=retry_file,
                collection=collection,
                item_uuid=item_uuid,
                status=status_value or "NoDownloadURL",
                timestamp=item_timestamp,
                http_response_code=item_http_response_code,
                source="dds",
                update_existing_only=update_retry_existing_only,
            )

        resolved_download_dir = os.path.abspath(download_dir)
        os.makedirs(resolved_download_dir, exist_ok=True)

        expected_file_name = _extract_dds_download_filename(item_info, item_uuid)
        if expected_file_name:
            expected_file_path = os.path.join(resolved_download_dir, expected_file_name)
            if os.path.exists(expected_file_path):
                click.echo(
                    f"Skipping DDS download (file already exists): "
                    f"collection={collection}, uuid={item_uuid}, file={expected_file_path}"
                )
                return _record_dds_retry(
                    retry_file=retry_file,
                    collection=collection,
                    item_uuid=item_uuid,
                    status="SkippedExisting",
                    timestamp=item_timestamp,
                    http_response_code=item_http_response_code,
                    source="dds",
                    file_name=expected_file_name,
                    file_path=expected_file_path,
                    download_expires=item_download_expires,
                    download_expires_at=item_download_expires_at,
                    update_existing_only=update_retry_existing_only,
                )

        try:
            download_result = dds_api.download_item(resolved_download_dir)
        except Exception as exc:
            http_response_code = _extract_http_status_code(exc)
            click.echo(
                f"[download] DDS download failed: collection={collection}, uuid={item_uuid}, "
                f"http_response_code={http_response_code}, error={exc}"
            )
            return _record_dds_retry(
                retry_file=retry_file,
                collection=collection,
                item_uuid=item_uuid,
                status="DownloadError",
                timestamp=item_timestamp,
                http_response_code=http_response_code,
                source="dds",
                file_name=expected_file_name,
                file_path=(os.path.join(resolved_download_dir, expected_file_name)
                           if expected_file_name else None),
                download_expires=item_download_expires,
                download_expires_at=item_download_expires_at,
                detail=str(exc),
                update_existing_only=update_retry_existing_only,
            )

        resolved_path: Optional[str] = None
        if isinstance(download_result, str) and str(download_result).strip():
            resolved_path = str(download_result).strip()
        elif expected_file_name:
            resolved_path = os.path.join(resolved_download_dir, expected_file_name)

        return _record_dds_retry(
            retry_file=retry_file,
            collection=collection,
            item_uuid=item_uuid,
            status="Downloaded",
            timestamp=item_timestamp,
            http_response_code=item_http_response_code,
            source="dds",
            file_name=expected_file_name,
            file_path=resolved_path,
            download_expires=item_download_expires,
            download_expires_at=item_download_expires_at,
            update_existing_only=update_retry_existing_only,
        )


def _is_public_asset_collection(collection: str) -> bool:
    normalized = str(collection or "").strip().lower()
    return normalized in {"rcm-ard", "sentinel-1", "sentinel-2", "sentinel-3"}


def _asset_filename(item_uuid: str, asset_name: str, href: str) -> str:
    parsed = urlsplit(href)
    file_name = os.path.basename(parsed.path)
    file_name = unquote(file_name)
    if file_name:
        return file_name
    return f"{item_uuid}_{asset_name}"


def _unique_destination_path(destination_dir: str, file_name: str) -> str:
    full_path = os.path.join(destination_dir, file_name)
    if not os.path.exists(full_path):
        return full_path

    stem, ext = os.path.splitext(file_name)
    idx = 1
    while True:
        candidate = os.path.join(destination_dir, f"{stem}_{idx}{ext}")
        if not os.path.exists(candidate):
            return candidate
        idx += 1


class _DirectoryHrefParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.hrefs: List[str] = []

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        if str(tag).lower() != "a":
            return

        for key, value in attrs:
            if str(key).lower() == "href" and value:
                self.hrefs.append(str(value))
                break


def _build_http_opener_for_cart(base_url: str, username: Optional[str], password: Optional[str]):
    handlers = []
    if username and password:
        parsed = urlsplit(base_url)
        top_level_url = f"{parsed.scheme}://{parsed.netloc}"
        password_mgr = HTTPPasswordMgrWithDefaultRealm()
        password_mgr.add_password(None, top_level_url, username, password)
        password_mgr.add_password(None, base_url, username, password)
        handlers.append(HTTPBasicAuthHandler(password_mgr))

    return build_opener(*handlers)


def _open_cart_http_url(opener, url: str):
    req = Request(
        url,
        headers={"User-Agent": f"eodms-cli/{_resolve_cli_user_agent_version()}"},
    )
    return opener.open(req)


def _extract_cart_links(html_text: str, current_url: str) -> List[str]:
    parser = _DirectoryHrefParser()
    parser.feed(html_text)

    links: List[str] = []
    for raw_href in parser.hrefs:
        href = str(raw_href or "").strip()
        if not href:
            continue
        lowered = href.lower()
        if lowered.startswith("#") or lowered.startswith("?"):
            continue
        if lowered.startswith("javascript:") or lowered.startswith("mailto:"):
            continue
        links.append(urljoin(current_url, href))

    return links


def _to_relative_cart_file_path(file_url: str, root_url: str) -> str:
    file_parts = urlsplit(file_url)
    root_parts = urlsplit(root_url)

    file_path = unquote(file_parts.path or "")
    root_path = unquote(root_parts.path or "")
    if not root_path.endswith("/"):
        root_path = f"{root_path}/"

    if file_path.startswith(root_path):
        rel_path = file_path[len(root_path):]
    else:
        rel_path = os.path.basename(file_path)

    return rel_path.lstrip("/")


def _safe_cart_output_path(destination_dir: str, relative_path: str) -> Optional[str]:
    rel_parts = [part for part in str(relative_path).split("/") if part not in {"", ".", ".."}]
    if not rel_parts:
        return None

    candidate = os.path.abspath(os.path.join(destination_dir, *rel_parts))
    destination_abs = os.path.abspath(destination_dir)
    if candidate != destination_abs and not candidate.startswith(destination_abs + os.sep):
        return None

    return candidate


def download_http_cart_directory(
    cart_url: str,
    download_dir: str,
    username: Optional[str] = None,
    password: Optional[str] = None,
    manifest_file: Optional[str] = None,
) -> Dict[str, int]:
    parsed = urlsplit(str(cart_url or "").strip())
    if parsed.scheme not in {"http", "https"}:
        raise click.ClickException(f"Cart URL must use http/https: {cart_url}")

    root_url = str(cart_url or "").strip()
    if not root_url.endswith("/"):
        root_url = f"{root_url}/"

    root_parts = urlsplit(root_url)
    root_prefix_path = unquote(root_parts.path or "")
    if not root_prefix_path.endswith("/"):
        root_prefix_path = f"{root_prefix_path}/"

    opener = _build_http_opener_for_cart(root_url, username, password)
    destination = os.path.abspath(download_dir)
    os.makedirs(destination, exist_ok=True)

    queue: List[str] = [root_url]
    visited_dirs: set = set()
    downloaded = 0
    skipped_existing = 0
    errors = 0

    while queue:
        current_url = queue.pop(0)
        if current_url in visited_dirs:
            continue
        visited_dirs.add(current_url)

        try:
            with _open_cart_http_url(opener, current_url) as resp:
                page = resp.read().decode("utf-8", errors="replace")
        except HTTPError as exc:
            if exc.code == 401 and not (username and password):
                raise click.ClickException(
                    f"[download] HTTP 401 for cart URL '{cart_url}'. Provide --username and --password "
                    "(or configure credentials)."
                )

            errors += 1
            click.echo(f"[download] Failed to list directory '{current_url}': HTTP {exc.code}")
            continue
        except URLError as exc:
            errors += 1
            click.echo(f"[download] Failed to list directory '{current_url}': {exc}")
            continue

        child_links = _extract_cart_links(page, current_url)
        for link_url in child_links:
            link_parts = urlsplit(link_url)
            if link_parts.scheme != root_parts.scheme or link_parts.netloc != root_parts.netloc:
                continue

            path = unquote(link_parts.path or "")
            normalized_path = posixpath.normpath(path)
            if path.endswith("/") and not normalized_path.endswith("/"):
                normalized_path = f"{normalized_path}/"

            if not normalized_path.startswith(root_prefix_path):
                continue

            if (link_parts.path or "").endswith("/"):
                if link_url not in visited_dirs:
                    queue.append(link_url)
                continue

            relative_file_path = _to_relative_cart_file_path(link_url, root_url)
            local_path = _safe_cart_output_path(destination, relative_file_path)
            if not local_path:
                continue

            os.makedirs(os.path.dirname(local_path), exist_ok=True)
            if os.path.exists(local_path):
                skipped_existing += 1
                if manifest_file:
                    _record_dds_retry(
                        retry_file=manifest_file,
                        collection="http-cart",
                        item_uuid=relative_file_path,
                        status="SkippedExisting",
                        source="http-cart",
                        file_name=os.path.basename(local_path),
                        file_path=local_path,
                        detail=f"url={link_url}",
                        update_existing_only=False,
                    )
                continue

            try:
                with _open_cart_http_url(opener, link_url) as resp, open(local_path, "wb") as out_f:
                    while True:
                        chunk = resp.read(1024 * 1024)
                        if not chunk:
                            break
                        out_f.write(chunk)
                downloaded += 1
                click.echo(f"Saved cart file to {os.path.abspath(local_path)}")

                if manifest_file:
                    _record_dds_retry(
                        retry_file=manifest_file,
                        collection="http-cart",
                        item_uuid=relative_file_path,
                        status="Downloaded",
                        source="http-cart",
                        file_name=os.path.basename(local_path),
                        file_path=local_path,
                        detail=f"url={link_url}",
                        update_existing_only=False,
                    )
            except HTTPError as exc:
                errors += 1
                click.echo(f"[download] Failed to download '{link_url}': HTTP {exc.code}")
                if manifest_file:
                    _record_dds_retry(
                        retry_file=manifest_file,
                        collection="http-cart",
                        item_uuid=relative_file_path,
                        status="DownloadError",
                        http_response_code=exc.code,
                        source="http-cart",
                        file_name=os.path.basename(local_path),
                        file_path=local_path,
                        detail=f"url={link_url}",
                        update_existing_only=False,
                    )
            except URLError as exc:
                errors += 1
                click.echo(f"[download] Failed to download '{link_url}': {exc}")
                if manifest_file:
                    _record_dds_retry(
                        retry_file=manifest_file,
                        collection="http-cart",
                        item_uuid=relative_file_path,
                        status="DownloadError",
                        source="http-cart",
                        file_name=os.path.basename(local_path),
                        file_path=local_path,
                        detail=f"url={link_url}, error={exc}",
                        update_existing_only=False,
                    )

    return {
        "downloaded": downloaded,
        "skipped_existing": skipped_existing,
        "errors": errors,
    }


def download_public_stac_assets(search_api, collection: str, item_uuid: str, download_dir: str,
                                manifest_file: Optional[str] = None) -> int:
    click.echo(f"Retrieving STAC item: collection={collection}, uuid={item_uuid}")
    item_info = search_api.get_item(collection, item_uuid)
    if item_info is None:
        click.echo(f"Item not found: collection={collection}, uuid={item_uuid}")
        if manifest_file:
            _record_dds_retry(
                retry_file=manifest_file,
                collection=collection,
                item_uuid=item_uuid,
                status="ItemNotFound",
                source="stac",
                update_existing_only=False,
            )
        return 0

    assets = item_info.get("assets") if isinstance(item_info, dict) else None
    if not isinstance(assets, dict) or not assets:
        click.echo(f"Item has no assets: collection={collection}, uuid={item_uuid}")
        if manifest_file:
            _record_dds_retry(
                retry_file=manifest_file,
                collection=collection,
                item_uuid=item_uuid,
                status="NoAssets",
                source="stac",
                update_existing_only=False,
            )
        return 0

    destination = os.path.abspath(download_dir)
    os.makedirs(destination, exist_ok=True)

    downloaded_count = 0
    for asset_name, asset_obj in assets.items():
        href = None
        if isinstance(asset_obj, dict):
            href = asset_obj.get("href")
        elif isinstance(asset_obj, str):
            href = asset_obj

        if not href:
            continue

        out_name = _asset_filename(item_uuid, str(asset_name), str(href))
        out_path = _unique_destination_path(destination, out_name)

        # Log initial download attempt
        if manifest_file:
            _record_dds_retry(
                retry_file=manifest_file,
                collection=collection,
                item_uuid=item_uuid,
                status="Downloading",
                source="stac",
                file_name=out_name,
                file_path=out_path,
                detail=f"asset={asset_name}, url={href}",
                update_existing_only=False,
            )

        click.echo(f"Downloading asset '{asset_name}'...")
        try:
            with urlopen(str(href)) as resp:
                total_size = int(resp.headers.get('content-length', 0))
                downloaded = 0
                http_status_code = resp.status
                
                with open(out_path, "wb") as out_f:
                    if total_size > 0:
                        with click.progressbar(length=total_size, label="Progress", show_percent=True) as pbar:
                            while True:
                                chunk = resp.read(1024 * 1024)
                                if not chunk:
                                    break
                                out_f.write(chunk)
                                downloaded += len(chunk)
                                pbar.update(len(chunk))
                    else:
                        while True:
                            chunk = resp.read(1024 * 1024)
                            if not chunk:
                                break
                            out_f.write(chunk)
        except KeyboardInterrupt:
            # Gracefully handle Ctrl+C with partial download tracking
            file_size = os.path.getsize(out_path) if os.path.exists(out_path) else 0
            click.echo(f"\nDownload interrupted by user: '{asset_name}'")
            if manifest_file:
                _record_dds_retry(
                    retry_file=manifest_file,
                    collection=collection,
                    item_uuid=item_uuid,
                    status="DownloadInterrupted",
                    http_response_code=http_status_code if 'http_status_code' in locals() else None,
                    source="stac",
                    file_name=out_name,
                    file_path=out_path,
                    detail=f"asset={asset_name}, partial_size={file_size}, url={href}",
                    update_existing_only=False,
                )
            raise
        except Exception as exc:
            click.echo(f"[download] Failed to download asset '{asset_name}': {exc}")
            http_code = _extract_http_status_code(exc)
            if manifest_file:
                _record_dds_retry(
                    retry_file=manifest_file,
                    collection=collection,
                    item_uuid=item_uuid,
                    status="AssetDownloadError",
                    http_response_code=http_code,
                    source="stac",
                    file_name=out_name,
                    file_path=out_path,
                    detail=f"asset={asset_name}, error={str(exc)}, url={href}",
                    update_existing_only=False,
                )
            continue

        downloaded_count += 1
        file_size = os.path.getsize(out_path) if os.path.exists(out_path) else 0
        click.echo(f"Saved asset to {os.path.abspath(out_path)}")
        if manifest_file:
            _record_dds_retry(
                retry_file=manifest_file,
                collection=collection,
                item_uuid=item_uuid,
                status="Downloaded",
                http_response_code=http_status_code if 'http_status_code' in locals() else 200,
                source="stac",
                file_name=out_name,
                file_path=out_path,
                detail=f"asset={asset_name}, size={file_size}, url={href}",
                update_existing_only=False,
            )

    if downloaded_count == 0:
        click.echo(f"No downloadable asset links found for collection={collection}, uuid={item_uuid}")
        if manifest_file:
            _record_dds_retry(
                retry_file=manifest_file,
                collection=collection,
                item_uuid=item_uuid,
                status="NoDownloadableAssets",
                source="stac",
                update_existing_only=False,
            )
    else:
        click.echo(f"Downloaded {downloaded_count} asset(s) for collection={collection}, uuid={item_uuid}")

    return downloaded_count


def _load_download_items_from_geojson(input_file: str) -> List[Dict[str, Any]]:
    try:
        with open(input_file, "r", encoding="utf-8") as src:
            raw_text = src.read().strip()
    except Exception as exc:
        raise click.ClickException(f"Failed to read input file '{input_file}': {exc}")

    if not raw_text:
        return []

    payload: Any = None
    parsed_json = False
    try:
        payload = json.loads(raw_text)
        parsed_json = True
    except json.JSONDecodeError:
        parsed_json = False

    if parsed_json:
        if isinstance(payload, dict):
            features = payload.get("features")
            if isinstance(features, list):
                return [feature for feature in features if isinstance(feature, dict)]

            manifest_items = payload.get("items")
            if isinstance(manifest_items, list):
                return [item for item in manifest_items if isinstance(item, dict)]

            # Accept a single manifest object (for example one JSONL line copied to .json)
            # when it has an identifiable item UUID/id field.
            if _extract_item_uuid(payload):
                return [payload]

            raise click.ClickException(
                "Input JSON must be GeoJSON FeatureCollection ('features') "
                "or manifest JSON with an 'items' list (or a single item object with uuid/id)."
            )

        if isinstance(payload, list):
            return [item for item in payload if isinstance(item, dict)]

        raise click.ClickException("Input JSON must be an object or list.")

    # Fallback: JSON lines support for manifest files (one object per line).
    items: List[Dict[str, Any]] = []
    for idx, line in enumerate(raw_text.splitlines(), start=1):
        candidate = line.strip()
        if not candidate:
            continue
        try:
            parsed_line = json.loads(candidate)
        except json.JSONDecodeError as exc:
            raise click.ClickException(
                f"Invalid JSON line at {idx} in '{input_file}': {exc}"
            )
        if isinstance(parsed_line, dict):
            items.append(parsed_line)

    if items:
        return items

    raise click.ClickException(
        "Input file must be GeoJSON, JSON manifest records, or JSONL manifest records."
    )


def _load_download_items_from_tsv(input_file: str) -> List[Dict[str, Any]]:
    fieldnames, rows = _read_tsv_rows(input_file)

    normalized = {str(name).strip().lower(): name for name in fieldnames}
    uuid_col = (
        normalized.get("uuid")
        or normalized.get("id")
        or normalized.get("item_id")
        or normalized.get("itemid")
    )
    collection_col = normalized.get("collection")

    if not uuid_col:
        raise click.ClickException(
            "Input TSV for download must contain a 'uuid' (or id/item_id) column."
        )

    features: List[Dict[str, Any]] = []
    for row in rows:
        item_uuid = str(row.get(uuid_col) or "").strip()
        if not item_uuid:
            continue

        item_collection = ""
        if collection_col:
            item_collection = str(row.get(collection_col) or "").strip()

        feature: Dict[str, Any] = {"id": item_uuid}
        if item_collection:
            feature["collection"] = item_collection
        features.append(feature)

    return features


def _load_download_items_from_csv(input_file: str) -> List[Dict[str, Any]]:
    fieldnames, rows = _read_tabular_rows(input_file)

    normalized = {str(name).strip().lower(): name for name in fieldnames}
    uuid_col = (
        normalized.get("archive id")
        or normalized.get("archiveimageid")
        or normalized.get("uuid")
        or normalized.get("service uuid")
        or normalized.get("id")
        or normalized.get("item_id")
        or normalized.get("itemid")
    )
    collection_col = (
        normalized.get("collection")
        or normalized.get("collection id")
        or normalized.get("collectionid")
    )

    if not uuid_col:
        raise click.ClickException(
            "Input CSV for download must contain an 'Archive ID', 'uuid', "
            "'id', or equivalent identifier column."
        )

    features: List[Dict[str, Any]] = []
    for row in rows:
        item_uuid = str(row.get(uuid_col) or "").strip()
        if not item_uuid:
            continue

        feature: Dict[str, Any] = {"id": item_uuid}
        if collection_col:
            item_collection = str(row.get(collection_col) or "").strip()
            if item_collection:
                feature["collection"] = item_collection
        features.append(feature)

    return features


def _load_download_items(input_file: str) -> List[Dict[str, Any]]:
    lower_name = str(input_file or "").strip().lower()
    if lower_name.endswith(".csv"):
        return _load_download_items_from_csv(input_file)
    if lower_name.endswith(".tsv"):
        return _load_download_items_from_tsv(input_file)
    return _load_download_items_from_geojson(input_file)


def parse_legacy_order_items(order_items: str) -> Tuple[List[str], List[str]]:
    """Parse legacy order-item selector syntax: order:id1,id2|item:id3,id4"""
    order_ids: List[str] = []
    item_ids: List[str] = []

    for part in order_items.split("|"):
        part = part.strip()
        if not part or ":" not in part:
            continue

        key, raw_ids = [p.strip().lower() for p in part.split(":", 1)]
        ids = [value.strip() for value in raw_ids.split(",") if value.strip()]

        if key.startswith("order"):
            order_ids.extend(ids)
        elif key.startswith("item"):
            item_ids.extend(ids)

    return order_ids, item_ids


def _to_rapi_orders_dt_string(value: Any) -> Optional[str]:
    if value is None:
        return None

    if isinstance(value, datetime):
        dt_val = value.astimezone(timezone.utc)
        return dt_val.strftime("%Y-%m-%dT%H:%M:%SZ")

    if isinstance(value, str):
        parsed = _parse_iso_datetime(value)
        if parsed is not None:
            return parsed.strftime("%Y-%m-%dT%H:%M:%SZ")
        stripped = value.strip()
        if stripped:
            return stripped

    return None


def _build_rapi_orders_url(rapi_api: EODMSRAPI, max_orders: int,
                           dtstart: Any = None, dtend: Any = None,
                           status: Optional[str] = None,
                           out_format: str = "json") -> str:
    params: Dict[str, Any] = {"maxOrders": max_orders}

    dtstart_s = _to_rapi_orders_dt_string(dtstart)
    dtend_s = _to_rapi_orders_dt_string(dtend)
    if dtstart_s:
        params["dtstart"] = dtstart_s
    if dtend_s:
        params["dtend"] = dtend_s
    if status:
        params["status"] = status.upper()

    param_str = urlencode(params)
    return f"{rapi_api.rapi_root}/order?{param_str}&format={out_format}"


def _safe_rapi_call(callable_obj, *args, **kwargs):
    result = callable_obj(*args, **kwargs)
    if isinstance(result, QueryError):
        raise click.ClickException(result.get_msgs(as_str=True))
    return result


def _first_dict(payload: Any) -> Optional[Dict[str, Any]]:
    if isinstance(payload, dict):
        if isinstance(payload.get("results"), list):
            for entry in payload["results"]:
                found = _first_dict(entry)
                if found is not None:
                    return found
        if isinstance(payload.get("items"), list):
            for entry in payload["items"]:
                found = _first_dict(entry)
                if found is not None:
                    return found
        return payload
    if isinstance(payload, list):
        for entry in payload:
            found = _first_dict(entry)
            if found is not None:
                return found
    return None


def _extract_first_order_id(payload: Any) -> Optional[str]:
    if isinstance(payload, dict):
        for key in ("orderId", "order_id", "ORDER_ID"):
            value = payload.get(key)
            if value is not None:
                return str(value)
        for key in ("results", "items"):
            value = payload.get(key)
            if isinstance(value, list):
                for entry in value:
                    found = _extract_first_order_id(entry)
                    if found:
                        return found
        return None

    if isinstance(payload, list):
        for entry in payload:
            found = _extract_first_order_id(entry)
            if found:
                return found

    return None


def _extract_order_key(stac_item: Dict[str, Any]) -> Optional[str]:
    props = stac_item.get("properties") if isinstance(stac_item, dict) else None
    if not isinstance(props, dict):
        return None

    return (
        props.get("order_key")
        or props.get("orderKey")
        or props.get("Order Key")
    )


def _extract_item_uuid(stac_item: Dict[str, Any]) -> Optional[str]:
    if not isinstance(stac_item, dict):
        return None

    for key in ("id", "uuid", "item_id", "itemId"):
        value = stac_item.get(key)
        if value is not None and str(value).strip():
            return str(value)

    props = stac_item.get("properties")
    if isinstance(props, dict):
        for key in ("uuid", "UUID", "id"):
            value = props.get(key)
            if value is not None and str(value).strip():
                return str(value)

    return None


def _download_rapi_items(rapi_api: EODMSRAPI, items: List[Dict[str, Any]], download_dir: str,
                         manifest_file: Optional[str] = None) -> None:
    if not items:
        click.echo("No downloadable items found.")
        return

    destination = os.path.abspath(download_dir)
    os.makedirs(destination, exist_ok=True)

    click.echo(f"Downloading {len(items)} item(s) to {destination}")
    result = _safe_rapi_call(rapi_api.download, items, destination)

    if manifest_file:
        for item in items:
            if not isinstance(item, dict):
                continue

            row_collection = str(item.get("collection") or item.get("collectionId") or "").strip()
            row_uuid = str(
                item.get("uuid")
                or item.get("id")
                or item.get("item_id")
                or item.get("itemId")
                or item.get("recordId")
                or item.get("orderItemId")
                or item.get("orderId")
                or ""
            ).strip()
            if not row_uuid:
                continue

            _record_dds_retry(
                retry_file=manifest_file,
                collection=row_collection,
                item_uuid=row_uuid,
                status="DownloadRequested",
                source="rapi",
                update_existing_only=False,
            )

    if isinstance(result, list):
        click.echo(f"Downloaded/attempted {len(result)} item(s).")
    else:
        click.echo("Download request submitted.")


def _load_json_input(raw: Optional[str], label: str) -> Optional[Dict[str, Any]]:
    if raw is None:
        return None

    candidate = raw.strip()
    if not candidate:
        return None

    if os.path.exists(candidate):
        with open(candidate, "r", encoding="utf-8") as src:
            return json.load(src)

    try:
        return json.loads(candidate)
    except json.JSONDecodeError as exc:
        raise click.ClickException(
            f"Invalid {label} JSON. Provide either a valid JSON string or a file path."
        ) from exc


def _fetch_sar_toolbox_schema() -> Dict[str, Any]:
    try:
        with urlopen(SAR_TOOLBOX_SCHEMA_URL) as resp:
            body = resp.read().decode("utf-8")
        schema_json = json.loads(body)
    except (URLError, ValueError) as exc:
        raise click.ClickException(f"Failed to fetch SAR Toolbox schema: {exc}") from exc

    if not isinstance(schema_json, dict):
        raise click.ClickException("Failed to fetch SAR Toolbox schema: expected a JSON object.")

    return schema_json


def _extract_sar_toolbox_category_names(schema_json: Dict[str, Any]) -> List[str]:
    categories = schema_json.get("categories")
    if not isinstance(categories, list):
        return []

    extracted: List[Tuple[int, str]] = []
    for idx, category in enumerate(categories):
        if not isinstance(category, dict):
            continue

        raw_name = category.get("name")
        name = str(raw_name or "").strip()
        if not name:
            continue

        display_order = category.get("display_order")
        try:
            sort_key = int(display_order)
        except (TypeError, ValueError):
            sort_key = idx

        extracted.append((sort_key, name))

    extracted.sort(key=lambda entry: (entry[0], entry[1].lower()))
    return [name for _, name in extracted]


def _print_process_summary(processes_json: Dict[str, Any]) -> None:
    all_processes = processes_json.get("processes", [])
    click.echo("\nProcessing Service:\n")
    for process_obj in all_processes:
        process_id = process_obj.get("id", "N/A")
        version = process_obj.get("version", "N/A")
        description = process_obj.get("description") or process_obj.get("abstract") or "N/A"
        click.echo(f"* {process_id} (v{version}): {description}")

    click.echo("\nSAR Toolbox:\n")
    try:
        schema_json = _fetch_sar_toolbox_schema()
        category_names = _extract_sar_toolbox_category_names(schema_json)
    except click.ClickException as exc:
        click.echo(f"* SAR_Toolbox: categories unavailable ({exc})")
        return

    if category_names:
        click.echo(f"* SAR_Toolbox categories: {', '.join(category_names)}")
    else:
        click.echo("* SAR_Toolbox: no categories found in remote schema")


def _example_scalar_from_schema(schema: Dict[str, Any], input_name: str) -> Any:
    if not isinstance(schema, dict):
        return "example"

    if "default" in schema:
        return schema["default"]

    enum_vals = schema.get("enum")
    if isinstance(enum_vals, list) and enum_vals:
        return enum_vals[0]

    schema_type = schema.get("type")
    schema_format = schema.get("format")

    if schema_type == "boolean":
        return True
    if schema_type in ("integer", "number"):
        return 1
    if schema_type == "array":
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            return [_example_scalar_from_schema(item_schema, input_name)]
        return ["example"]
    if schema_type == "object":
        return {}

    if schema_format == "date-time":
        return "2000-01-01T00:00:00Z"

    lower_name = input_name.lower()
    if lower_name in ("uuid", "id", "segment_id"):
        return "00000000-0000-0000-0000-000000000000"
    if lower_name in ("start_time", "stop_time"):
        return "2000-01-01T00:00:00Z"

    return "example"


def _example_value_from_input_def(input_name: str, input_def: Dict[str, Any]) -> Any:
    if not isinstance(input_def, dict):
        return "example"

    if "default" in input_def:
        return input_def["default"]

    for schema_key in ("schema", "valueSchema"):
        schema_obj = input_def.get(schema_key)
        if isinstance(schema_obj, dict):
            return _example_scalar_from_schema(schema_obj, input_name)

    return _example_scalar_from_schema(input_def, input_name)


def _build_sample_payload(process_id: str, process_json: Dict[str, Any]) -> Dict[str, Any]:
    input_defs = process_json.get("inputs", {})
    sample_inputs: Dict[str, Any] = {}

    if isinstance(input_defs, dict):
        for input_name, input_def in input_defs.items():
            sample_inputs[input_name] = _example_value_from_input_def(str(input_name), input_def)

    sample_outputs = {
        f"{process_id}-response": {
            "format": {"mediaType": "application/json"}
        }
    }

    return {
        "inputs": sample_inputs,
        "outputs": sample_outputs,
        "mode": "async",
    }


@click.group(cls=OrderedHelpGroup, context_settings={"help_option_names": ["-h", "--help"]})
def cli():
    """Search, process, order, and download EODMS imagery; configure credentials and manage user profiles."""
    try:
        _initialize_cli_logging()
    except Exception as exc:
        click.echo(f"Warning: failed to initialize CLI file logging: {exc}")
    click.echo()


@cli.command("configure")
@click.option("--username", "username", "-u", required=False,
              help="EODMS username to store in config.ini.")
@click.option("--password", "password", "-p", required=False,
              help="EODMS password to store in config.ini.")
@click.option("--show", "show_config", is_flag=True,
              help="Print the current config.ini file and exit.")
def configure_cmd(username: Optional[str], password: Optional[str], show_config: bool):
    """Save Credentials.username/password to %USERPROFILE%\\.eodms\\config.ini."""

    cfg_path = _default_config_path()

    if show_config:
        if username or password:
            raise click.ClickException("--show cannot be combined with --username or --password.")

        if not os.path.exists(cfg_path):
            raise click.ClickException(f"Config file not found: {cfg_path}")

        click.echo(f"Config file: {os.path.abspath(cfg_path)}")
        click.echo()
        with open(cfg_path, "r", encoding="utf-8") as cfg_file:
            click.echo(cfg_file.read().rstrip())
        return

    if not username or not password:
        raise click.ClickException("--username and --password are required unless --show is used.")

    cfg_path = _save_credentials_to_config(username=username, password=password)
    click.echo(f"Saved credentials to {os.path.abspath(cfg_path)}")


@cli.group("napl")
def napl_cmd():
    """Inspect NAPL order options and submit NAPL orders."""


@cli.group("user")
def user_cmd():
    """Create accounts, retrieve or update user profiles, and change passwords."""


def _get_user_access_token(username: Optional[str], password: Optional[str], environment: str) -> Tuple[str, str]:
    username, password = resolve_credentials(username, password)
    if not username or not password:
        raise click.ClickException("EODMS username and password are required to access a user profile.")

    if environment == "staging":
        get_domain_config = eodms_config.get_domain_config

        def get_user_domain_config(target_environment="prod"):
            if str(target_environment).lower() == "staging":
                verify_ssl = next(
                    (os.environ[name] for name in ("REQUESTS_CA_BUNDLE", "SSL_CERT_FILE", "CURL_CA_BUNDLE")
                     if os.environ.get(name)),
                    False,
                )
                return {"domain": USER_STAGING_DOMAIN, "verify_ssl": verify_ssl}
            return get_domain_config(target_environment)

        eodms_config.get_domain_config = get_user_domain_config
        try:
            aaa_api = make_aaa(username, password, environment)
        finally:
            eodms_config.get_domain_config = get_domain_config
    else:
        aaa_api = make_aaa(username, password, environment)
    try:
        access_token = aaa_api.get_access_token()
    except Exception as exc:
        raise click.ClickException(f"Could not obtain an AAA access token: {exc}") from exc
    if not access_token:
        raise click.ClickException("Could not obtain an AAA access token. Check credentials and AAA availability.")
    return username, access_token


def _get_user_service_domain(environment: str) -> str:
    if environment == "staging":
        return USER_STAGING_DOMAIN
    return str(eodms_config.get_domain_config(environment)["domain"]).rstrip("/")


@user_cmd.command("get")
@click.option("--username", "username", "-u", required=False, help="EODMS username.")
@click.option("--password", "password", "-p", required=False, help="EODMS password.")
@click.option("--output", "-o", default=None, type=click.Path(dir_okay=False),
              help="Write the profile as JSON to this file instead of stdout.")
@click.option("--env", "aaa_environment", default="prod",
              type=click.Choice(["prod", "staging"], case_sensitive=False),
              help="EODMS environment used for AAA and the user profile API (default: prod).")
def user_get_cmd(username: Optional[str], password: Optional[str], output: Optional[str], aaa_environment: str):
    """Print the authenticated user's profile."""
    resolved_username, access_token = _get_user_access_token(username, password, aaa_environment.lower())
    service_domain = _get_user_service_domain(aaa_environment.lower())
    profile = _user_api_request(
        service_domain,
        resolved_username,
        headers={"Authorization": f"Bearer {access_token}"},
    )
    if output:
        try:
            with open(output, "w", encoding="utf-8") as output_file:
                output_file.write(json.dumps(profile, indent=2))
                output_file.write("\n")
        except OSError as exc:
            raise click.ClickException(f"Could not write user profile to '{output}': {exc}") from exc
        click.echo(f"Saved user profile to {os.path.abspath(output)}")
    else:
        click.echo(json.dumps(profile, indent=2) if isinstance(profile, (dict, list)) else profile)


@user_cmd.command("update")
@click.option("--payload-file", default=None, type=click.File("r", encoding="utf-8"),
              help="Optional partial JSON object; use '-' to read from stdin.")
@click.option("--address", default=None,
              help="Set the profile address as a JSON object or array.")
@click.option("--email", default=None, help="Set the profile email address.")
@click.option("--surname", default=None, help="Set the profile surname.")
@click.option("--given-name", "given_name", default=None, help="Set the profile given name.")
@click.option("--username", "username", "-u", required=False, help="EODMS username.")
@click.option("--password", "password", "-p", required=False, help="EODMS password.")
@click.option("--env", "aaa_environment", default="prod",
              type=click.Choice(["prod", "staging"], case_sensitive=False),
              help="EODMS environment used for AAA and the user profile API (default: prod).")
def user_update_cmd(payload_file: Any, address: Optional[str], email: Optional[str],
                    surname: Optional[str], given_name: Optional[str], username: Optional[str],
                    password: Optional[str], aaa_environment: str):
    """Update profile fields from options or a partial JSON file."""
    address_value = None
    if address is not None:
        try:
            address_value = json.loads(address)
        except json.JSONDecodeError as exc:
            raise click.ClickException(
                "--address must be a JSON object or a non-empty array of objects."
            ) from exc
        if not isinstance(address_value, (dict, list)) or (
            isinstance(address_value, list)
            and (not address_value or any(not isinstance(entry, dict) for entry in address_value))
        ):
            raise click.ClickException(
                "--address must be a JSON object or a non-empty array of objects."
            )

    option_payload = {
        field: value
        for field, value in {
            "address": address_value,
            "email": email,
            "surname": surname,
            "given_name": given_name,
        }.items()
        if value is not None
    }
    if payload_file is not None and option_payload:
        raise click.ClickException("Use either --payload-file or profile field options, not both.")

    if payload_file is not None:
        try:
            payload = json.load(payload_file)
        except json.JSONDecodeError as exc:
            raise click.ClickException(f"Invalid JSON in --payload-file: {exc}") from exc
        if not isinstance(payload, dict) or not payload:
            raise click.ClickException("--payload-file must contain a non-empty JSON object.")
    else:
        payload = option_payload
        if not payload:
            raise click.ClickException(
                "Provide --payload-file or at least one profile field option to update."
            )

    if "password" in payload:
        raise click.ClickException("Change passwords with `user change-password` instead of a profile JSON file.")
    if payload_file is not None:
        payload = _prepare_user_profile_patch(payload)
    unsupported_fields = sorted(set(payload) - USER_PROFILE_FIELDS)
    if unsupported_fields:
        raise click.ClickException(
            f"Unsupported profile field(s): {', '.join(unsupported_fields)}. "
            f"Supported fields: {', '.join(sorted(USER_PROFILE_FIELDS))}."
        )
    if payload.get("language") is not None:
        _validate_language(payload["language"])
        payload["language"] = payload["language"].strip()

    resolved_username, access_token = _get_user_access_token(username, password, aaa_environment.lower())
    service_domain = _get_user_service_domain(aaa_environment.lower())
    result = _user_api_request(
        service_domain,
        resolved_username,
        method="PATCH",
        payload=payload,
        headers={"Authorization": f"Bearer {access_token}"},
    )
    click.echo(json.dumps(result, indent=2) if isinstance(result, (dict, list)) else result)


@user_cmd.command("change-password")
@click.option("--username", "username", "-u", required=False, help="EODMS username.")
@click.option("--password", "password", "-p", required=False, help="Current EODMS password.")
@click.option("--env", "aaa_environment", default="prod",
              type=click.Choice(["prod", "staging"], case_sensitive=False),
              help="EODMS environment used for AAA and the user profile API (default: prod).")
def user_change_password_cmd(username: Optional[str], password: Optional[str], aaa_environment: str):
    """Change the authenticated user's password."""
    resolved_username, access_token = _get_user_access_token(username, password, aaa_environment.lower())
    click.echo("Password requirements: at least 15 characters.")
    new_password = click.prompt(
        "New EODMS password",
        hide_input=True,
        confirmation_prompt="Confirm new EODMS password",
    )
    if len(new_password.encode("utf-8")) < MINIMUM_EODMS_PASSWORD_LENGTH:
        raise click.ClickException("EODMS passwords must be at least 15 characters long.")

    service_domain = _get_user_service_domain(aaa_environment.lower())
    _user_api_request(
        service_domain,
        resolved_username,
        method="PATCH",
        payload={"password": new_password},
        headers={"Authorization": f"Bearer {access_token}"},
    )

    stored_username, _ = _load_credentials_from_config()
    if stored_username == resolved_username:
        try:
            cfg_path = _save_credentials_to_config(resolved_username, new_password)
        except Exception as exc:
            raise click.ClickException(
                f"Password changed, but the updated credentials could not be saved: {exc}"
            ) from exc
        click.echo(f"Password changed successfully. Updated credentials in {os.path.abspath(cfg_path)}")
    else:
        click.echo("Password changed successfully.")


def _validate_username(username: str) -> None:
    """Validate username is not empty.
    
    :param username: The username to validate
    :raises click.ClickException: If validation fails
    """
    if not username or not isinstance(username, str):
        raise click.ClickException("Username is required.")
    
    username = username.strip()
    if not username:
        raise click.ClickException("Username cannot be empty.")


def _validate_password(password: str) -> None:
    """Validate password meets minimum length requirement.
    
    :param password: The password to validate
    :raises click.ClickException: If validation fails
    """
    if not password or not isinstance(password, str):
        raise click.ClickException("Password is required.")
    
    byte_length = len(password.encode("utf-8"))
    if byte_length < MINIMUM_EODMS_PASSWORD_LENGTH:
        raise click.ClickException(
            f"Password must be at least {MINIMUM_EODMS_PASSWORD_LENGTH} characters long."
        )


def _validate_email(email: str) -> None:
    """Validate email has basic format (contains @ and domain).
    
    :param email: The email address to validate
    :raises click.ClickException: If validation fails
    """
    if not email or not isinstance(email, str):
        raise click.ClickException("Email is required.")
    
    email = email.strip()
    if not email:
        raise click.ClickException("Email cannot be empty.")
    
    if "@" not in email or "." not in email.split("@")[-1]:
        raise click.ClickException("Email must be in a valid format (e.g., user@example.com).")


def _validate_name(name: str, field_name: str) -> None:
    """Validate name is not empty.
    
    :param name: The name to validate
    :param field_name: Field name for error messages (e.g., "Given name" or "Surname")
    :raises click.ClickException: If validation fails
    """
    if not name or not isinstance(name, str):
        raise click.ClickException(f"{field_name} is required.")
    
    name = name.strip()
    if not name:
        raise click.ClickException(f"{field_name} cannot be empty.")


def _validate_language(language: str) -> None:
    """Validate language is one of the supported options.
    
    :param language: The language to validate
    :raises click.ClickException: If validation fails
    """
    if not language or not isinstance(language, str):
        raise click.ClickException("Language is required.")
    
    language = language.strip()
    valid_languages = ["English", "French"]
    if language not in valid_languages:
        raise click.ClickException(
            f"Language must be one of: {', '.join(valid_languages)}."
        )


def _validate_address(address_data: Any, field_name: str = "Address") -> Dict[str, Any]:
    """Validate and parse address data. Ensures @type is present.
    
    :param address_data: The address to validate (JSON string or dict)
    :param field_name: Field name for error messages
    :returns: Parsed address dict
    :raises click.ClickException: If validation fails
    """
    if isinstance(address_data, str):
        try:
            address_dict = json.loads(address_data)
        except json.JSONDecodeError as exc:
            raise click.ClickException(
                f"{field_name} must be valid JSON: {exc}"
            ) from exc
    elif isinstance(address_data, dict):
        address_dict = address_data
    else:
        raise click.ClickException(f"{field_name} must be a JSON object or string.")
    
    if not isinstance(address_dict, dict):
        raise click.ClickException(f"{field_name} must be a JSON object.")
    
    if not address_dict:
        raise click.ClickException(f"{field_name} cannot be empty.")
    
    address_type = address_dict.get("@type")
    if not address_type:
        raise click.ClickException(f'{field_name} must include "@type" field.')
    
    return address_dict


@user_cmd.command("create")
@click.option("--username", "-u", required=True, prompt="Username",
              help="The username for the new account.")
@click.option("--password", "-p", required=False, default=None,
              help="The password for the new account (will prompt if not provided).")
@click.option("--given-name", required=True, prompt="Given name",
              help="The given name of the account holder.")
@click.option("--surname", required=True, prompt="Surname",
              help="The surname of the account holder.")
@click.option("--email", required=True, prompt="Email address",
              help="The email address for the account.")
@click.option("--language", default="English",
              type=click.Choice(["English", "French"], case_sensitive=True),
              help="Preferred language (default: English).")
@click.option("--address", default=None,
              help='Optional main address as JSON object with @type="main". '
                   'E.g.: \'{"@type":"main","country":"Canada","province":"Ontario","postal-code":"K1A 0Y7"}\'')
@click.option("--shipping-address", default=None,
              help='Optional shipping address as JSON object with @type="shipping". '
                   'E.g.: \'{"@type":"shipping","country":"Canada","province":"Quebec"}\'')
@click.option("--billing-address", default=None,
              help='Optional billing address as JSON object with @type="billing". '
                   'E.g.: \'{"@type":"billing","country":"USA","province":"California"}\'')
@click.option("--env", "aaa_environment", default="prod",
              type=click.Choice(["prod", "staging"], case_sensitive=False),
              help="EODMS environment for account creation (default: prod).")
def user_create_cmd(
    username: str,
    password: Optional[str],
    given_name: str,
    surname: str,
    email: str,
    language: str,
    address: Optional[str],
    shipping_address: Optional[str],
    billing_address: Optional[str],
    aaa_environment: str,
):
    """Create a new EODMS user account."""
    
    username = username.strip() if username else ""
    _validate_username(username)
    
    if password is None:
        password = click.prompt(
            "Password",
            hide_input=True,
            confirmation_prompt="Confirm password",
        )
    else:
        password = password.strip()
    
    _validate_password(password)
    
    given_name = given_name.strip() if given_name else ""
    _validate_name(given_name, "Given name")
    
    surname = surname.strip() if surname else ""
    _validate_name(surname, "Surname")
    
    email = email.strip() if email else ""
    _validate_email(email)
    
    _validate_language(language)
    
    address_dict = None
    if address:
        address_dict = _validate_address(address, "Address")
    
    shipping_address_dict = None
    if shipping_address:
        shipping_address_dict = _validate_address(shipping_address, "Shipping address")
    
    billing_address_dict = None
    if billing_address:
        billing_address_dict = _validate_address(billing_address, "Billing address")
    
    payload = {
        "username": username,
        "password": password,
        "given_name": given_name,
        "surname": surname,
        "email": email,
        "language": language,
    }
    
    if address_dict is not None:
        payload["address"] = address_dict
    if shipping_address_dict is not None:
        payload["shipping_address"] = shipping_address_dict
    if billing_address_dict is not None:
        payload["billing_address"] = billing_address_dict
    
    service_domain = _get_user_service_domain(aaa_environment.lower())
    
    click.echo("Creating new EODMS account...")
    logger = logging.getLogger("eodms_cli")
    logger.info(f"Sending account creation request for username: {username}")
    
    # Log environment proxy settings
    for proxy_var in ["HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"]:
        proxy_value = os.environ.get(proxy_var)
        if proxy_value:
            logger.info(f"Environment proxy setting: {proxy_var}={proxy_value}")
    
    try:
        request_headers = {"Accept": "application/json", "Content-Type": "application/json"}
        body = json.dumps(payload).encode("utf-8")
        
        url = f"{service_domain.rstrip('/')}/aaa/v1/users"
        logger.info(f"POST {url}")
        logger.debug(f"Request headers: {request_headers}")
        
        request = Request(
            url,
            data=body,
            headers=request_headers,
            method="POST",
        )
        
        try:
            with urlopen(request, timeout=35) as response:
                response_body = response.read()
                result = json.loads(response_body.decode("utf-8")) if response_body else {}
                
                # Log response details including any request ID or tracing info
                logger.info(f"Account creation response HTTP {response.status}")
                logger.debug(f"Response headers: {dict(response.headers)}")
                if hasattr(response, 'headers'):
                    request_id = response.headers.get("X-Request-ID") or response.headers.get("Request-ID")
                    if request_id:
                        logger.info(f"API Request-ID: {request_id}")
                logger.info(f"Response message: {result.get('message', 'No message')}")
        except HTTPError as exc:
            status = exc.code
            response_body = exc.read()
            try:
                response_data = json.loads(response_body.decode("utf-8")) if response_body else {}
            except (UnicodeDecodeError, json.JSONDecodeError):
                response_data = response_body.decode("utf-8", errors="replace")
            
            logger.error(f"[eodms-cli] Account creation failed with HTTP {status}")
            if exc.headers:
                logger.info(f"Error response headers: {dict(exc.headers)}")
                request_id = exc.headers.get("X-Request-ID") or exc.headers.get("Request-ID") or exc.headers.get("x-request-id")
                if request_id:
                    logger.info(f"API Request-ID: {request_id}")
                retry_after = exc.headers.get("retry-after") or exc.headers.get("Retry-After") or exc.headers.get("x-ratelimit-after")
                if retry_after:
                    logger.info(f"Retry-After: {retry_after} seconds")
            logger.info(f"Error response body: {response_data}")
            
            if isinstance(response_data, dict):
                # Try error field first (more specific), then message, then detail
                message = response_data.get("error") or response_data.get("message") or response_data.get("detail")
            else:
                message = None
            message = message or json.dumps(response_data)
            
            # Add retry-after hint to 429 errors
            if status == 429 and exc.headers:
                retry_after = exc.headers.get("retry-after") or exc.headers.get("Retry-After") or exc.headers.get("x-ratelimit-after")
                if retry_after:
                    try:
                        seconds = int(retry_after)
                        minutes = seconds // 60
                        message = f"{message} (retry after {minutes} minute{'s' if minutes != 1 else ''})"
                    except (ValueError, TypeError):
                        pass
            
            raise click.ClickException(
                f"[eodms-cli] User profile API returned HTTP {status}: {message}"
            )
        except URLError as exc:
            raise click.ClickException(
                f"[eodms-cli] Could not reach the user profile API: {exc.reason}"
            ) from exc
        
        click.echo("Account created successfully!")
        click.echo(json.dumps(result, indent=2) if isinstance(result, (dict, list)) else result)
    except click.ClickException:
        raise
    except Exception as exc:
        raise click.ClickException(
            f"[eodms-cli] Failed to create account: {exc}"
        ) from exc


@napl_cmd.command("options")
@click.option("--env", "aaa_environment", default="prod",
              type=click.Choice(["prod", "staging"], case_sensitive=False),
              help="EODMS environment used for the service domain (default: prod).")
def napl_options_cmd(aaa_environment: str):
    """List the option values accepted when submitting a NAPL order."""
    service_domain = eodms_config.get_domain_config(aaa_environment.lower())["domain"]
    options = _napl_api_request(service_domain, "order-options")
    click.echo(json.dumps(options, indent=2))


@napl_cmd.command("order")
@click.option("--uuid", "item_uuids", multiple=True,
              help="NAPL item UUID; repeat the option or provide comma-separated UUIDs.")
@click.option("--media-type",
              help="Media type value from `napl options`.")
@click.option("--file-format",
              help="File format value from `napl options`.")
@click.option("--image-resolution", type=click.IntRange(min=1),
              help="Image resolution in dpi from `napl options`.")
@click.option("--quantity", type=click.IntRange(min=1, max=2147483647), default=1, show_default=True,
              help="Quantity for each --uuid line; quantities count toward the hourly limit.")
@click.option("--flight-line-index-map", type=click.Choice(["PDF", "Paper"]), default=None,
              help="Optional flight-line index-map format for each --uuid line.")
@click.option("--items-file", type=click.File("r", encoding="utf-8"),
              help="JSON order body with an items array, for per-line options and quantities.")
@click.option("--idempotency-key", default=None,
              help="Client key for safely retrying the same order request.")
@click.option("--username", "username", "-u", required=False, help="EODMS username.")
@click.option("--password", "password", "-p", required=False, help="EODMS password.")
@click.option("--env", "aaa_environment", default="prod",
              type=click.Choice(["prod", "staging"], case_sensitive=False),
              help="EODMS environment used for AAA and the service domain (default: prod).")
@click.option("--yes", is_flag=True, help="Submit without interactive confirmation.")
@handle_service_errors("eodms-cli")
def napl_order_cmd(
    item_uuids: Tuple[str, ...],
    media_type: Optional[str],
    file_format: Optional[str],
    image_resolution: Optional[int],
    quantity: int,
    flight_line_index_map: Optional[str],
    items_file: Any,
    idempotency_key: Optional[str],
    username: Optional[str],
    password: Optional[str],
    aaa_environment: str,
    yes: bool,
):
    """Submit one or more NAPL item UUIDs to the NAPL order service."""
    if items_file is not None:
        if item_uuids or media_type or file_format or image_resolution is not None or quantity != 1 or flight_line_index_map is not None:
            raise click.UsageError("Use --items-file without --uuid or shared item-option flags.")
        try:
            order_body = json.load(items_file)
        except (ValueError, UnicodeError) as exc:
            raise click.ClickException("--items-file must contain a JSON order body.") from exc
        if not isinstance(order_body, dict):
            raise click.ClickException("--items-file must contain an object with an items array.")
        items = order_body.get("items")
    else:
        if not item_uuids or not media_type:
            raise click.UsageError(
            "Provide --uuid and --media-type (plus applicable format/resolution), or --items-file."
            )
        items = [
            {
                "unique_identifier": value.strip(), "quantity": quantity,
                "options": {"media_type": media_type,
                            **({"file_format": file_format} if file_format is not None else {}),
                            **({"image_resolution": image_resolution} if image_resolution is not None else {}),
                            **({"flight_line_index_map": flight_line_index_map} if flight_line_index_map is not None else {})},
            }
            for option_value in item_uuids
            for value in option_value.split(",")
            if value.strip()
        ]
    if not isinstance(items, list) or not 1 <= len(items) <= 100:
        raise click.ClickException("A NAPL order must contain between 1 and 100 item lines.")
    normalized_items = []
    for index, item in enumerate(items):
        if not isinstance(item, dict) or not isinstance(item.get("unique_identifier"), str) or not item["unique_identifier"].strip():
            raise click.ClickException(f"items[{index}].unique_identifier is required.")
        line_quantity = item.get("quantity", 1)
        if type(line_quantity) is not int or not 1 <= line_quantity <= 2147483647:
            raise click.ClickException(f"items[{index}].quantity must be a positive integer no greater than 2147483647.")
        options = item.get("options")
        if (not isinstance(options, dict)
                or not isinstance(options.get("media_type"), str) or not options["media_type"]):
            raise click.ClickException(f"items[{index}].options.media_type is required.")
        if options["media_type"] in ("Digital", "PaperPrint"):
            allowed_formats = ("Jpeg", "Tiff") if options["media_type"] == "Digital" else ("ContactPrint", "Enlargement")
            if options.get("file_format") not in allowed_formats:
                raise click.ClickException(f"items[{index}].options.file_format must be one of {', '.join(allowed_formats)}.")
            if options["media_type"] == "Digital" and (type(options.get("image_resolution")) is not int or options["image_resolution"] < 1):
                raise click.ClickException(f"items[{index}].options.image_resolution must be a positive integer.")
            if options["media_type"] == "PaperPrint" and "image_resolution" in options:
                raise click.ClickException(f"items[{index}].options.image_resolution is not accepted for PaperPrint.")
        elif "file_format" in options or "image_resolution" in options:
            raise click.ClickException(f"items[{index}].options must omit file_format and image_resolution for this media type.")
        if "flight_line_index_map" in options and options["flight_line_index_map"] not in ("PDF", "Paper"):
            raise click.ClickException(f"items[{index}].options.flight_line_index_map must be PDF or Paper.")
        normalized_items.append({
            "unique_identifier": item["unique_identifier"].strip(), "quantity": line_quantity,
            "options": {key: options[key] for key in ("media_type", "file_format", "image_resolution", "flight_line_index_map") if key in options},
        })

    if not yes:
        click.confirm(
            f"Submit a NAPL order containing {len(normalized_items)} line(s), "
            f"{sum(item['quantity'] for item in normalized_items)} unit(s)?",
            default=False,
            abort=True,
        )

    username, password = resolve_credentials(username, password)
    if not username or not password:
        raise click.ClickException("EODMS username and password are required to submit a NAPL order.")

    aaa_api = make_aaa(username, password, aaa_environment.lower())
    try:
        access_token = aaa_api.get_access_token()
    except EODMS_SERVICE_ERRORS:
        raise
    except Exception as exc:
        raise click.ClickException(f"Could not obtain an AAA access token: {exc}") from exc
    if not access_token:
        raise click.ClickException("Could not obtain an AAA access token. Check credentials and AAA availability.")

    service_domain = eodms_config.get_domain_config(aaa_environment.lower())["domain"]
    idempotency_key = idempotency_key or str(uuid.uuid4())
    result = _napl_api_request(
        service_domain,
        "orders",
        method="POST",
        payload={"items": normalized_items},
        headers={
            "Authorization": f"Bearer {access_token}",
            "Idempotency-Key": idempotency_key,
        },
    )
    click.echo(f"Idempotency-Key: {idempotency_key}")
    display_order_id = result.get("order_number") or result.get("order_id")
    if display_order_id is not None:
        click.echo(f"Order ID: {display_order_id}")
    click.echo(json.dumps(result, indent=2))


@cli.command("search")
@click.option("--username", "-u", required=False, help="EODMS username.")
@click.option("--password", "-p", required=False, help="EODMS password.")
@click.option("--collection", "-c", required=False, help="Collection name.")
@click.option("--list", "list_collections", is_flag=True,
              help="List STAC collections, or queryables for --collection, and exit.")
@click.option("--uuid2record", "uuid2record", is_flag=True,
              help="Resolve UUID to order_key (search) then recordId (RAPI).")
@click.option("--orderkey2uuid", "orderkey2uuid", is_flag=True,
              help="Resolve order_key value(s) to UUID(s) using search.")
@click.option("--uuid", required=False, default=None,
              help="UUID (or comma-separated UUIDs) used with --uuid2record.")
@click.option("--order-key", "order_key", required=False, default=None,
              help="order_key value (or comma-separated values) used with --orderkey2uuid.")
@click.option("--queryables", "show_queryables", is_flag=True,
              help="Print queryables for --collection and exit.")
@click.option("--datetime", "-d", "datetime_range", required=False, default=None,
              help='Temporal filter as ISO 8601 string/range (example: "2023-01-01/2023-12-31").')
@click.option("--window-days", type=click.IntRange(min=1), default=1, show_default=True,
              help="Number of days per date window when splitting a search range.")
@click.option("--bbox", "-b", required=False, default=None,
              help="Bounding box as west,south,east,north")
@click.option("--limit", "-l", required=False, default=None, type=int,
              help="Maximum total number of items to fetch (default: all results, queried in date windows).")
@click.option("--filter", "-f", "filter_text", required=False, default=None,
              help="CQL2 text filter expression.")
@click.option("--trim", "trim_text", default=None,
              help="Locally filter results using CQL2-style comparisons.")
@click.option("--s-intersect", "s_intersect", required=False, default=None,
              help="WKT geometry used with S_INTERSECTS.")
@click.option("--aoi", required=False, default=None, type=click.Path(exists=True),
              help="Path to geospatial AOI file with 1-5 polygons.")
@click.option("--input", "input_file", required=False, default=None, type=click.Path(exists=True),
              help="Input CSV/TSV for search, or GeoJSON to filter locally with --trim.")
@click.option("--chunk-size", type=click.IntRange(min=1), default=None, metavar="ROWS",
              help="Input rows to process at a time (default: Search.input_chunk_size).")
@click.option("--retry-unmatched", is_flag=True,
              help="Retry only rows without UUIDs in a previous CSV/TSV search result.")
@click.option("--output", "-o", required=False, default=None,
              help="Output file path (GeoJSON or TSV).")
@click.option("--env", "-e", required=False, default="prod",
              type=click.Choice(["prod", "staging"], case_sensitive=False),
              help='Environment (default: "prod").')
@click.option("--anonymous", is_flag=True,
              help="Search anonymously (skip EODMS authentication/authorization).")
@handle_service_errors("eodms-py/search")
def search_cmd(
    username: Optional[str],
    password: Optional[str],
    collection: Optional[str],
    list_collections: bool,
    uuid2record: bool,
    orderkey2uuid: bool,
    uuid: Optional[str],
    order_key: Optional[str],
    show_queryables: bool,
    datetime_range: Optional[str],
    window_days: int,
    bbox: Optional[str],
    limit: Optional[int],
    filter_text: Optional[str],
    trim_text: Optional[str],
    s_intersect: Optional[str],
    aoi: Optional[str],
    input_file: Optional[str],
    chunk_size: Optional[int],
    retry_unmatched: bool,
    output: Optional[str],
    env: str,
    anonymous: bool,
):
    """STAC geotemporal/queryables and GeoJSON/TSV output."""

    if retry_unmatched and not input_file:
        raise click.ClickException("--retry-unmatched requires --input.")
    if chunk_size is not None and not input_file:
        raise click.ClickException("--chunk-size requires --input.")

    trim_expression = None
    if trim_text is not None:
        try:
            trim_expression = trim.parse_trim(trim_text)
        except ValueError as exc:
            raise click.BadParameter(str(exc), param_hint="--trim") from exc
        if list_collections or show_queryables or uuid2record or orderkey2uuid:
            raise click.UsageError("--trim cannot be used with listing or ID lookup options.")

    geojson_input = bool(input_file and os.path.splitext(input_file)[1].lower() in (".geojson", ".json"))
    if geojson_input and trim_expression is not None:
        if not output:
            raise click.UsageError("--output is required when trimming a GeoJSON file.")
        if os.path.splitext(output)[1].lower() not in (".geojson", ".json"):
            raise click.UsageError("GeoJSON trimming requires a .geojson or .json output file.")
        if os.path.abspath(input_file) == os.path.abspath(output) or (
                os.path.exists(output) and os.path.samefile(input_file, output)):
            raise click.UsageError("Trim output must be different from the input file.")
        if collection or datetime_range or bbox or limit is not None or filter_text or \
                s_intersect or aoi or chunk_size is not None or retry_unmatched:
            raise click.UsageError("Search and tabular options cannot be combined with local GeoJSON trimming.")
        try:
            with open(input_file, encoding="utf-8") as source:
                data = json.load(source)
            if not isinstance(data, dict) or data.get("type") != "FeatureCollection" or \
                    not isinstance(data.get("features"), list):
                raise ValueError("Input must be a GeoJSON FeatureCollection.")
            features = data["features"]
            if not all(isinstance(item, dict) and item.get("type") == "Feature" for item in features):
                raise ValueError("Every input item must be a GeoJSON Feature.")
            data["features"] = [item for item in features if trim.matches_trim(item, trim_expression)]
            with open(output, "w", encoding="utf-8") as destination:
                json.dump(data, destination, indent=2)
        except (OSError, ValueError) as exc:
            raise click.ClickException(f"Cannot trim GeoJSON: {exc}") from exc
        click.echo(f"Trimmed {len(features)} feature(s) to {len(data['features'])}; "
                   f"saved to {os.path.abspath(output)}")
        return
    if input_file and trim_expression is not None:
        raise click.UsageError("--trim with --input requires a GeoJSON FeatureCollection.")

    if anonymous:
        username, password = None, None
        aaa_api = None
    else:
        username, password = resolve_credentials(username, password)
        aaa_api = make_aaa(username, password, env)

    bbox_list = parse_bbox(bbox)

    if list_collections or show_queryables:
        search_api = make_search(aaa_api, env)
        original_logger = search_api.logger
        search_api.logger = _CatalogOutputLogger(original_logger)
        try:
            if collection:
                coll = search_api.client.get_collection(collection)
                if coll is None:
                    raise click.ClickException(f"Collection not found: {collection}")

                search_api.print_queryables(coll)
            elif show_queryables:
                raise click.ClickException("--collection is required with --queryables.")
            else:
                click.echo("Fetching collections and queryables...")
                search_api.print_collections()
        finally:
            search_api.logger = original_logger
        return

    if uuid2record and orderkey2uuid:
        raise click.ClickException("Use either --uuid2record or --orderkey2uuid, not both.")

    if uuid2record:
        if not uuid:
            raise click.ClickException("--uuid is required with --uuid2record.")
        if not collection:
            raise click.ClickException("--collection is required with --uuid2record.")
        if not username or not password:
            raise click.ClickException("--username and --password are required with --uuid2record.")

        search_api = make_search(aaa_api, env)
        rapi_api = make_rapi(username, password, env)
        uuid_values = [u.strip() for u in uuid.split(",") if u.strip()]
        if not uuid_values:
            raise click.ClickException("At least one UUID must be provided.")

        for uuid_value in uuid_values:
            item = search_api.get_item(collection, uuid_value)
            if item is None:
                click.echo(f"{uuid_value}: no item found in search/{collection}")
                continue

            order_key = _extract_order_key(item)
            if not order_key:
                click.echo(f"{uuid_value}: no order_key on STAC item")
                continue

            filter_dict = {"ARCHIVE_IMAGE.ORDER_KEY": ("=", [order_key])}
            rapi_dates = _build_rapi_dates_from_stac_item(item, span_days=1)
            try:
                search_kwargs: Dict[str, Any] = {
                    "filters": filter_dict,
                    "max_results": 5,
                }
                if rapi_dates:
                    search_kwargs["dates"] = rapi_dates

                if hasattr(rapi_api, "clear_results"):
                    rapi_api.clear_results()
                _safe_rapi_call(rapi_api.search, collection, **search_kwargs)
                payload = _safe_rapi_call(rapi_api.get_results, "brief", show_progress=False)
            except Exception as exc:
                click.echo(f"{uuid_value}: order_key={order_key}; RAPI lookup error: {exc}")
                continue

            record = _first_dict(payload)
            record_id = None
            if isinstance(record, dict):
                record_id = (
                    record.get("recordId")
                    or record.get("record_id")
                    or record.get("RECORD_ID")
                )

            if record_id:
                click.echo(f"{uuid_value}: order_key={order_key}; record_id={record_id}")
            else:
                click.echo(f"{uuid_value}: order_key={order_key}; record_id not found")
        return

    if orderkey2uuid:
        if not order_key:
            raise click.ClickException("--order-key is required with --orderkey2uuid.")
        if not collection:
            raise click.ClickException("--collection is required with --orderkey2uuid.")

        search_api = make_search(aaa_api, env)
        order_key_values = [value.strip() for value in order_key.split(",") if value.strip()]
        if not order_key_values:
            raise click.ClickException("At least one order_key value must be provided.")

        items_by_order_key = _search_items_by_order_keys(
            search_api,
            collection,
            order_key_values,
            chunk_size=100,
        )

        for order_key_value in order_key_values:
            item = items_by_order_key.get(order_key_value)
            if item is None:
                click.echo(f"{order_key_value}: no item found in search/{collection}")
                continue

            item_uuid = _extract_item_uuid(item)
            if item_uuid:
                click.echo(f"{order_key_value}: uuid={item_uuid}")
            else:
                click.echo(f"{order_key_value}: uuid not found")
        return

    if input_file:
        if not collection:
            raise click.ClickException("--collection is required with --input.")
        if not output:
            raise click.ClickException("--output is required with --input.")

        input_fields, input_rows = _read_tabular_rows(input_file)
        if retry_unmatched:
            if "uuids" not in input_fields:
                raise click.ClickException("--retry-unmatched requires an input with a uuids column.")
            if os.path.splitext(str(output))[1].lower() in (".geojson", ".json"):
                raise click.ClickException("--retry-unmatched requires CSV or TSV output to retain unmatched rows.")
        order_key_column = _get_tsv_order_key_column(input_fields)
        enrichment_field_names = {
            "uuids", "geometry", "spatial_resolution", "timestamp",
        }
        queryable_fields = [
            field_name for field_name in input_fields
            if str(field_name).strip().lower() not in enrichment_field_names
        ]
        has_additional_queryables = any(
            field_name != order_key_column for field_name in queryable_fields
        )
        queryable_mapping = (
            not order_key_column
            or (
                str(order_key_column).strip().lower() == "order_key"
                and has_additional_queryables
            )
        )

        search_api = make_search(aaa_api, env)
        output_fields = list(input_fields)
        for field_name in ("uuids", "geometry", "spatial_resolution", "timestamp"):
            if field_name not in output_fields:
                output_fields.append(field_name)

        chunk_size = (
            chunk_size if chunk_size is not None else _load_search_input_chunk_size()
        )
        matched_count = 0
        total_rows = len(input_rows)

        # Preserve existing results when retrying a previous run.
        for row in input_rows:
            if not retry_unmatched:
                for field_name in enrichment_field_names:
                    row[field_name] = ""

        retry_indices = [
            index for index, row in enumerate(input_rows)
            if not str(row.get("uuids") or "").strip()
        ] if retry_unmatched else list(range(total_rows))
        if retry_unmatched:
            click.echo(f"Retrying {len(retry_indices)} unmatched input row(s); preserving existing matches.")

        # Process rows in chunks; all hits for a search input are consolidated into one row.
        output_rows: List[Dict[str, Any]] = list(input_rows)
        if queryable_mapping:
            queryable_fields = [
                field_name for field_name in queryable_fields
                if str(field_name).strip().lower() not in enrichment_field_names
            ]
            for chunk_idx in range(0, len(retry_indices), chunk_size):
                chunk_end = min(chunk_idx + chunk_size, len(retry_indices))
                for row_index in retry_indices[chunk_idx:chunk_end]:
                    row = input_rows[row_index]
                    row_filter = _build_input_queryable_filter(row, queryable_fields)
                    if not row_filter:
                        continue
                    if filter_text:
                        row_filter = f"({row_filter}) AND ({filter_text})"
                    matched_items_list = _search_items_by_filter(
                        search_api, collection, row_filter, limit=1000
                    )
                    matched_items_list = [
                        item for item in matched_items_list
                        if str(_extract_order_key(item) or "").strip()
                    ]
                    if matched_items_list:
                        output_rows[row_index] = _build_enriched_row(row, matched_items_list)
                        matched_count += 1
                        if retry_unmatched and output_rows[row_index]["uuids"]:
                            click.echo(f"  Newly matched input row {row_index + 2}: {row_filter}; uuids={output_rows[row_index]['uuids']}")
                click.echo(f"Processed rows {chunk_idx + 1} to {chunk_end} of {len(retry_indices)}...")
        else:
            if not order_key_column:
                raise click.ClickException(
                    "Input file must contain an order_key/order_keys column."
                )

            for chunk_idx in range(0, len(retry_indices), chunk_size):
                chunk_end = min(chunk_idx + chunk_size, len(retry_indices))
                chunk_indices = retry_indices[chunk_idx:chunk_end]
                chunk_rows = [input_rows[index] for index in chunk_indices]

                chunk_order_keys = [
                    str(row.get(order_key_column) or "").strip()
                    for row in chunk_rows
                    if str(row.get(order_key_column) or "").strip()
                ]

                if chunk_order_keys:
                    items_by_order_key = _search_items_by_order_keys(
                        search_api, collection, chunk_order_keys, chunk_size=100,
                        additional_filter=filter_text,
                    )

                    for row_index in chunk_indices:
                        row = input_rows[row_index]
                        order_key_val = str(row.get(order_key_column) or "").strip()
                        if not order_key_val:
                            continue
                        matched_items_list = items_by_order_key.get(order_key_val, [])
                        if not matched_items_list:
                            continue
                        output_rows[row_index] = _build_enriched_row(row, matched_items_list)
                        matched_count += 1
                        if retry_unmatched and output_rows[row_index]["uuids"]:
                            click.echo(f"  Newly matched input row {row_index + 2}: {order_key_column}={order_key_val}; uuids={output_rows[row_index]['uuids']}")

                click.echo(f"Processed rows {chunk_idx + 1} to {chunk_end} of {len(retry_indices)}...")

        # Second pass: retry unmatched rows
        unmatched_indices = [
            index for index in retry_indices
            if not str(output_rows[index].get("uuids") or "").strip()
        ]
        if unmatched_indices and not queryable_mapping:
            unmatched_order_keys = [
                str(output_rows[index].get(order_key_column) or "").strip()
                for index in unmatched_indices
                if str(output_rows[index].get(order_key_column) or "").strip()
            ]
            if unmatched_order_keys:
                click.echo(f"\nSecond pass: retrying {len(unmatched_order_keys)} unmatched order_key(s)...")
                retry_items = _search_items_by_order_keys(
                    search_api, collection, unmatched_order_keys, chunk_size=100, log_attempts=True,
                    additional_filter=filter_text,
                )
                for row_index in unmatched_indices:
                    row = output_rows[row_index]
                    order_key_val = str(row.get(order_key_column) or "").strip()
                    if not order_key_val:
                        continue
                    matched_items_list = retry_items.get(order_key_val, [])
                    if not matched_items_list:
                        logging.getLogger("eodms_cli").debug(f"No match found in second pass for order_key={order_key_val}")
                        continue
                    output_rows[row_index] = _build_enriched_row(row, matched_items_list)
                    matched_count += 1
                    if retry_unmatched and output_rows[row_index]["uuids"]:
                        click.echo(f"  Newly matched input row {row_index + 2}: {order_key_column}={order_key_val}; uuids={output_rows[row_index]['uuids']}")
                    else:
                        click.echo(f"  Matched in second pass: {order_key_val}")

        if retry_unmatched:
            newly_matched = sum(
                bool(str(output_rows[index].get("uuids") or "").strip())
                for index in retry_indices
            )
            click.echo(
                f"Retry results: {newly_matched} newly matched; "
                f"{len(retry_indices) - newly_matched} still without UUIDs."
            )

        output_ext = os.path.splitext(str(output))[1].lower()
        output_abs = os.path.abspath(output)
        if output_ext in (".geojson", ".json"):
            feature_count = _write_input_rows_geojson(output, output_rows, geometry_field="geometry")
            click.echo(
                f"Saved {feature_count} feature(s) to {output_abs}; "
                f"processed {total_rows} input row(s) in chunks of {chunk_size}; "
                f"matched {matched_count} "
                f"{'input row(s)' if queryable_mapping else 'order_key(s)'}."
            )
        else:
            _write_tabular_rows(output, output_fields, output_rows)
            click.echo(
                f"Saved {len(output_rows)} row(s) to {output_abs}; "
                f"processed {total_rows} input row(s) in chunks of {chunk_size}; "
                f"matched {matched_count} "
                f"{'input row(s)' if queryable_mapping else 'order_key(s)'}."
            )
        return

    if not collection:
        raise click.ClickException("--collection is required unless --list is used.")

    s_intersect_list: List[Dict[str, Any]] = []
    if aoi:
        try:
            s_intersect_list = parse_aoi_file(aoi)
            click.echo(f"Loaded {len(s_intersect_list)} polygon(s) from AOI file")
        except ValueError as exc:
            raise click.ClickException(str(exc))
    elif s_intersect:
        s_intersect_list = [{"name": None, "wkt": s_intersect}]

    if not s_intersect_list:
        s_intersect_list = [{"name": None, "wkt": None}]

    if limit is None:
        click.echo(
            "Warning: no --limit specified; all matching results will be retrieved. "
            "This may take a long time and use substantial memory.",
            err=True,
        )

    # Set default datetime range if not provided
    if datetime_range is None:
        cfg = _load_config_utils()
        default_days = int(cfg.get('Search', 'default_date_range_days') or '90')
        now = datetime.now()
        start_date = now - timedelta(days=default_days)
        datetime_range = f"{start_date.strftime('%Y-%m-%d')}/{now.strftime('%Y-%m-%d')}"
        click.echo(f"Using default date range ({default_days} days): {datetime_range}")

    search_api = make_search(aaa_api, env)
    try:
        datetime_ranges = _split_datetime_range_by_window(datetime_range, window_days)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    if datetime_ranges is None:
        if limit is None:
            raise click.ClickException(
                "An unlimited search requires a bounded --datetime range so it can be split into date windows."
            )
        datetime_ranges = [datetime_range]

    items: List[Dict[str, Any]] = []
    seen_item_ids = set()
    progress_count = 0
    progress_total = limit if limit is not None else len(datetime_ranges)
    progress_label = "Searching"
    _print_search_progress(0, progress_total, progress_label)
    try:
        for range_index, day_range in enumerate(datetime_ranges, start=1):
            if limit is not None and len(items) >= limit:
                break
            range_date = day_range.split("/")[0][:10]
            progress_label = "Searching"
            if limit is not None:
                progress_label = (
                    f"Searching {range_index}/{len(datetime_ranges)} ({range_date})"
                )
            progress_suffix = (
                f"({range_date}) {progress_count} items" if limit is None else ""
            )
            progress_position = range_index if limit is None else progress_count
            _print_search_progress(
                progress_position, progress_total, progress_label, progress_suffix
            )

            for geometry_entry in s_intersect_list:
                remaining = limit - len(items) if limit is not None else None
                if remaining == 0:
                    break
                composed_filter = search_api.compose_filter(
                    filter_text=filter_text,
                    geometry_wkt=geometry_entry.get("wkt"),
                )
                item_search = search_api.client.search(
                    method="GET",
                    max_items=remaining,
                    limit=None,
                    collections=[collection],
                    datetime=day_range,
                    bbox=bbox_list,
                    filter=composed_filter,
                    filter_lang="cql2-text" if composed_filter else None,
                )
                for item in item_search.items_as_dicts():
                    item_id = item.get("id")
                    if item_id is not None and item_id in seen_item_ids:
                        continue
                    if item_id is not None:
                        seen_item_ids.add(item_id)
                    items.append(item)
                    progress_count += 1
                    if limit is None:
                        progress_suffix = f"({range_date}) {progress_count} items"
                        progress_position = range_index
                    else:
                        progress_suffix = ""
                        progress_position = progress_count
                    _print_search_progress(
                        progress_position,
                        progress_total,
                        progress_label,
                        progress_suffix,
                    )
                    if limit is not None and len(items) >= limit:
                        break
    finally:
        if limit is not None and progress_count < limit and progress_count:
            _print_search_progress(progress_count, progress_count, progress_label)
        print()

    if trim_expression is not None:
        count_before_trim = len(items)
        try:
            items = [item for item in items if trim.matches_trim(item, trim_expression)]
        except ValueError as exc:
            raise click.ClickException(f"Cannot trim search results: {exc}") from exc
        click.echo(f"Trimmed {count_before_trim} item(s) to {len(items)}.")
        if output:
            save_items_geojson(items, output)
            return

    if not items:
        click.echo("No items found.")
        return

    click.echo(f"Found {len(items)} item(s).")

    if output:
        save_items_geojson(items, output)
        return

    preview_uuids: List[str] = []
    for item in items:
        item_uuid = _extract_item_uuid(item)
        if item_uuid:
            preview_uuids.append(item_uuid)
        if len(preview_uuids) == 5:
            break

    if preview_uuids:
        click.echo("First 5 UUID(s):")
        for item_uuid in preview_uuids:
            click.echo(item_uuid)
    else:
        click.echo("No UUID values found in search results.")


@cli.command("process")
@click.option("--username", "-u", required=False, help="EODMS username.")
@click.option("--password", "-p", required=False, help="EODMS password.")
@click.option("--env", "-e", required=False, default="prod",
              type=click.Choice(["prod", "staging"], case_sensitive=False),
              help='Environment (default: "prod").')
@click.option("--process_id", "-pi", required=False, default=None,
              help="Processing service ID.")
@click.option("--list/--no-list", "list_processes", default=True,
              help="List available processes (default behavior).")
@click.option("--describe", "describe", is_flag=True,
              help="Print process input structure and sample payload.")
@click.option("--submit", is_flag=True,
              help="Submit a processing job (requires auth).")
@click.option("--inputs_json", "--input_json", required=False, default=None,
              help="JSON string or path to JSON file for submit inputs.")
@click.option("--outputs_json", required=False, default=None,
              help="JSON string or path to JSON file for generic submit outputs.")
@click.option("--mode", required=False, default="async",
              help="Execution mode for generic submit (default: async).")
@click.option("--job_id", "-j", required=False, default=None,
              help="Existing job ID to check, poll, retrieve results, or download outputs.")
@click.option("--wait", is_flag=True,
              help="Poll job status until terminal state.")
@click.option("--interval", required=False, default=30, type=int,
              help="Polling interval seconds for --wait (default: 30).")
@click.option("--timeout", required=False, default=600, type=int,
              help="Polling timeout seconds for --wait (default: 600).")
@click.option("--show_results", is_flag=True,
              help="Print job results JSON.")
@click.option("--download_dir", "-dl", required=False, default=None,
              help="Download all job result files to this folder.")
@click.option("--skip_existing/--no-skip_existing", default=True,
              help="Skip existing local files when downloading results (default: enabled).")
@click.option("--output", "-o", required=False, default=None,
              help="Write JSON response (process details or submit response) to file.")
@handle_service_errors("eodms-py/processes")
def order_st_cmd(
    username: Optional[str],
    password: Optional[str],
    env: str,
    process_id: Optional[str],
    list_processes: bool,
    describe: bool,
    submit: bool,
    inputs_json: Optional[str],
    outputs_json: Optional[str],
    mode: str,
    job_id: Optional[str],
    wait: bool,
    interval: int,
    timeout: int,
    show_results: bool,
    download_dir: Optional[str],
    skip_existing: bool,
    output: Optional[str],
):
    """Processing Service for RADARDAT data; Level-1, SAR Toolbox, and ARD."""

    username, password = resolve_credentials(username, password)

    aaa_api = make_aaa(username, password, env)
    proc_api = make_processes(aaa_api, env)

    if list_processes and not submit and not describe and not job_id:
        processes_json = proc_api.list_processes()
        _print_process_summary(processes_json)
        return

    if describe:
        if not process_id:
            raise click.UsageError("--process_id is required with --describe")

        if str(process_id).strip() == "SAR_Toolbox":
            schema_json = _fetch_sar_toolbox_schema()

            click.echo(json.dumps(schema_json, indent=4))
            if output:
                with open(output, "w", encoding="utf-8") as out_f:
                    json.dump(schema_json, out_f, indent=2)
                click.echo(f"Saved SAR Toolbox schema to {os.path.abspath(output)}")
            return

        process_json = proc_api.get_process(process_id)
        click.echo(json.dumps(process_json.get("inputs", {}), indent=4))

        sample_payload = _build_sample_payload(process_id, process_json)
        click.echo("\nSample execution payload:")
        click.echo(json.dumps(sample_payload, indent=4))

        if output:
            with open(output, "w", encoding="utf-8") as out_f:
                json.dump(process_json, out_f, indent=2)
            click.echo(f"Saved process description to {os.path.abspath(output)}")
        return

    submitted_job_id = None
    if submit:
        if not process_id:
            raise click.UsageError("--process_id is required with --submit")
        if aaa_api is None:
            raise click.UsageError("--username and --password are required with --submit")

        loaded_inputs = _load_json_input(inputs_json, "inputs")
        if str(process_id).strip() == "SAR_Toolbox":
            if loaded_inputs is None:
                raise click.UsageError("--input_json (or --inputs_json) is required with --submit for SAR_Toolbox")

            sar_request = loaded_inputs
            if isinstance(loaded_inputs, dict) and "inputs" in loaded_inputs and isinstance(loaded_inputs.get("inputs"), dict):
                nested_inputs = loaded_inputs.get("inputs")
                if isinstance(nested_inputs, dict) and "items" in nested_inputs:
                    sar_request = nested_inputs

            if not isinstance(sar_request, dict) or not isinstance(sar_request.get("items"), list):
                raise click.UsageError(
                    "SAR_Toolbox submit expects a JSON request containing an 'items' list "
                    "(same structure used by legacy order_st / st_request)."
                )

            rapi_api = make_rapi(username, password, env)
            submit_json = _safe_rapi_call(rapi_api.order_json, sar_request)
            click.echo(json.dumps(submit_json, indent=2))

            if output:
                with open(output, "w", encoding="utf-8") as out_f:
                    json.dump(submit_json, out_f, indent=2)
                click.echo(f"Saved submission response to {os.path.abspath(output)}")

            if download_dir:
                order_id = _extract_first_order_id(submit_json)
                if not order_id:
                    raise click.ClickException("No orderId found in SAR_Toolbox submit response; cannot download.")
                order_payload = _safe_rapi_call(rapi_api.get_order, order_id)
                order_items = _safe_rapi_call(rapi_api.collect_order_items, order_payload)
                _download_rapi_items(
                    rapi_api,
                    order_items,
                    download_dir,
                    manifest_file=_resolve_downloads_manifest_path(download_dir),
                )

            return

        outputs = _load_json_input(outputs_json, "outputs")
        if loaded_inputs is None:
            raise click.UsageError("--inputs_json is required with --submit")

        request_mode = mode
        if isinstance(loaded_inputs, dict) and "inputs" in loaded_inputs:
            inputs = loaded_inputs.get("inputs")
            if outputs is None and isinstance(loaded_inputs.get("outputs"), dict):
                outputs = loaded_inputs.get("outputs")
            if isinstance(loaded_inputs.get("mode"), str) and loaded_inputs.get("mode").strip():
                request_mode = loaded_inputs.get("mode").strip()
        else:
            inputs = loaded_inputs

        if not isinstance(inputs, dict):
            raise click.UsageError("Resolved submit inputs must be a JSON object.")

        submit_json = proc_api.submit_process(
            process_id=process_id,
            inputs=inputs,
            outputs=outputs,
            mode=request_mode,
        )

        click.echo(json.dumps(submit_json, indent=2))
        submitted_job_id = submit_json.get("jobID")
        click.echo(f"Submitted jobID: {submitted_job_id}")

        if output:
            with open(output, "w", encoding="utf-8") as out_f:
                json.dump(submit_json, out_f, indent=2)
            click.echo(f"Saved submission response to {os.path.abspath(output)}")

    target_job_id = job_id or submitted_job_id

    if wait:
        if not target_job_id:
            raise click.UsageError("A job ID is required for --wait (provide --job_id or --submit)")
        status_json = proc_api.poll_job_status(target_job_id, interval=interval, timeout=timeout)
        click.echo(json.dumps(status_json, indent=2))
    elif target_job_id and not show_results and not download_dir:
        status_json = proc_api.get_job_status(target_job_id)
        click.echo(json.dumps(status_json, indent=2))

    if show_results:
        if not target_job_id:
            raise click.UsageError("A job ID is required for --show_results")
        results_json = proc_api.get_job_results(target_job_id)
        click.echo(json.dumps(results_json, indent=2))

    if download_dir:
        if not target_job_id:
            raise click.UsageError("A job ID is required for --download_dir")
        downloaded = proc_api.download_job_results(
            job_id=target_job_id,
            out_dir=os.path.abspath(download_dir),
            skip_existing=skip_existing,
        )
        click.echo(json.dumps({"jobID": target_job_id, "downloaded_files": downloaded}, indent=2))


@cli.command("download")
@click.option("--username", "-u", required=False, help="EODMS username.")
@click.option("--password", "-p", required=False, help="EODMS password.")
@click.option("--uuid", required=False, default=None,
              help="Download UUID directly via STAC assets (public collections) or DDS.")
@click.option("--input", "input_file", required=False, default=None, type=click.Path(exists=True),
              help="Input file for download items (CSV, TSV, GeoJSON, JSON, or JSONL). Use downloads.jsonl here to replay tracked items.")
@click.option("--collection", "-c", required=False, default=None,
              help="Collection for --uuid download.")
@click.option("--env", "-e", required=False, default="prod",
              type=click.Choice(["prod", "staging"], case_sensitive=False),
              help='Environment for DDS download (default: "prod").')
@click.option("--order-items", required=False, default=None,
              help="Legacy selector syntax: order:id1,id2|item:id3,id4")
@click.option("--limit", "-l", required=False, default=100, type=int,
              help="Maximum AVAILABLE_FOR_DOWNLOAD orders to retrieve.")
@click.option("--dtstart", required=False, default=None,
              help="Optional start datetime filter for order retrieval.")
@click.option("--dtend", required=False, default=None,
              help="Optional end datetime filter for order retrieval.")
@click.option("--list", "list_orders", is_flag=True,
              help="List orders in the last 30 days and exit (no download).")
@click.option("--order-id", "order_id_filter", required=False, default=None,
              help="Fetch a specific order by ID with --list (skips date-range query).")
@click.option("--order-status", required=False, default=None,
              help="Optional status filter for --list (example: AVAILABLE_FOR_DOWNLOAD).")
@click.option("--download-available", is_flag=True,
              help="Download AVAILABLE_FOR_DOWNLOAD order items (required for default bulk download mode).")
@click.option("--dl_dir", "download_dir", required=False, default="downloads",
              help="Destination directory for downloads.")
@click.option("--download-dir", "download_dir", required=False,
              help="Destination directory for downloads.")
@click.option("--cart-url", "cart_urls", required=False, multiple=True,
              help="HTTP cart directory URL to recursively download. Can be provided multiple times.")
@handle_service_errors("download")
def download_available_cmd(
    username: Optional[str],
    password: Optional[str],
    uuid: Optional[str],
    input_file: Optional[str],
    collection: Optional[str],
    env: str,
    order_items: Optional[str],
    limit: int,
    dtstart: Optional[str],
    dtend: Optional[str],
    list_orders: bool,
    order_id_filter: Optional[str],
    order_status: Optional[str],
    download_available: bool,
    download_dir: str,
    cart_urls: Tuple[str, ...],
):
    """Download by UUID (public STAC assets or DDS) and legacy RAPI order-item downloads."""

    download_dir = _normalize_download_dir(download_dir)
    username, password = resolve_credentials(username, password)
    dds_backoff_seconds = _load_dds_backoff_interval()
    dds_concurrent_downloads = _load_dds_concurrent_downloads()

    if uuid and input_file:
        raise click.ClickException("Use either --uuid or --input, not both.")

    if cart_urls:
        if any([uuid, input_file, order_items, order_id_filter, list_orders, download_available]):
            raise click.ClickException(
                "--cart-url cannot be combined with UUID/input/order download options."
            )

        manifest_file_for_run = _resolve_downloads_manifest_path(download_dir)
        click.echo(f"Download manifest path: {os.path.abspath(manifest_file_for_run)}")

        total_downloaded = 0
        total_skipped_existing = 0
        total_errors = 0
        failed_carts = 0

        for cart_url in cart_urls:
            click.echo(f"Recursively downloading cart URL: {cart_url}")
            try:
                summary = download_http_cart_directory(
                    cart_url=cart_url,
                    download_dir=download_dir,
                    username=username,
                    password=password,
                    manifest_file=manifest_file_for_run,
                )
            except click.ClickException as exc:
                failed_carts += 1
                click.echo(f"[download] Cart download failed for {cart_url}: {exc}")
                continue

            total_downloaded += int(summary.get("downloaded", 0) or 0)
            total_skipped_existing += int(summary.get("skipped_existing", 0) or 0)
            total_errors += int(summary.get("errors", 0) or 0)

        if failed_carts == len(cart_urls):
            raise click.ClickException("[download] All cart URL downloads failed.")

        click.echo(
            "Cart download summary: "
            f"downloaded={total_downloaded}, skipped_existing={total_skipped_existing}, "
            f"errors={total_errors}, failed_cart_urls={failed_carts}"
        )
        return

    if input_file:
        features = _load_download_items(input_file)
        if not features:
            click.echo("No items found in input file.")
            return

        # Download activity is tracked in a manifest inside the active
        # download directory and updated for every status transition.
        input_abs = os.path.abspath(input_file)
        update_retry_existing_only = False
        manifest_file_for_run = _resolve_downloads_manifest_path(download_dir)

        input_suffix = str(input_file).strip().lower()
        is_manifest_input = input_suffix.endswith(".manifest") or input_suffix.endswith(".jsonl")
        if is_manifest_input:
            deduped_count = _compact_dds_retry_file(input_file)
            if deduped_count:
                click.echo(
                    f"Compacted download manifest to {deduped_count} unique item(s): {input_abs}"
                )
                features = _load_download_items(input_file)

        click.echo(
            f"Download manifest path: {os.path.abspath(manifest_file_for_run)}"
        )

        aaa_api = make_aaa(username, password, env)
        search_api = None
        dds_api = None
        dds_work_items: List[Tuple[str, str]] = []

        total_features = len(features)
        processed_count = 0
        skipped_count = 0
        asset_download_count = 0
        dds_download_count = 0
        dds_retry_logged_count = 0
        dds_no_download_count = 0

        click.echo(f"Found {total_features} item(s) in input file.")
        for feature in features:
            item_uuid = _extract_item_uuid(feature)
            item_collection = collection or feature.get("collection")

            if not item_collection and isinstance(feature.get("properties"), dict):
                item_collection = feature.get("properties", {}).get("collection")

            if not item_uuid:
                click.echo("Skipping item with no UUID/id field.")
                skipped_count += 1
                continue

            if not item_collection:
                click.echo(f"Skipping uuid={item_uuid}: no collection on feature and no --collection override.")
                skipped_count += 1
                continue

            if _is_public_asset_collection(str(item_collection)):
                if search_api is None:
                    search_api = make_search(aaa_api, env)
                click.echo(f"Downloading public assets: collection={item_collection}, uuid={item_uuid}")
                downloaded_assets = download_public_stac_assets(
                    search_api,
                    str(item_collection),
                    item_uuid,
                    download_dir,
                    manifest_file=manifest_file_for_run,
                )
                asset_download_count += downloaded_assets
                processed_count += 1
                continue

            if not username or not password:
                click.echo(
                    f"Skipping uuid={item_uuid} in collection={item_collection}: credentials required for DDS."
                )
                skipped_count += 1
                continue

            if dds_api is None:
                dds_api = make_dds(aaa_api, env)
            dds_work_items.append((str(item_collection), item_uuid))

        if dds_work_items:
            click.echo(
                f"Downloading {len(dds_work_items)} DDS item(s) with "
                f"up to {dds_concurrent_downloads} concurrent worker(s)..."
            )

            def _dds_worker(work_item: Tuple[str, str]) -> Optional[Dict[str, Any]]:
                work_collection, work_uuid = work_item
                click.echo(f"Downloading DDS item: collection={work_collection}, uuid={work_uuid}")
                return download_dds_item(
                    dds_api,
                    work_collection,
                    work_uuid,
                    download_dir,
                    queued_backoff_seconds=dds_backoff_seconds,
                    retry_file=manifest_file_for_run,
                    update_retry_existing_only=update_retry_existing_only,
                )

            with ThreadPoolExecutor(max_workers=dds_concurrent_downloads) as executor:
                future_map = {
                    executor.submit(_dds_worker, work_item): work_item
                    for work_item in dds_work_items
                }

                for future in as_completed(future_map):
                    work_collection, work_uuid = future_map[future]
                    try:
                        item_info = future.result()
                    except Exception as exc:
                        click.echo(
                            f"[download] DDS download failed: collection={work_collection}, "
                            f"uuid={work_uuid}, error={exc}"
                        )
                        dds_no_download_count += 1
                        continue

                    if isinstance(item_info, dict):
                        manifest_status = _normalize_status(item_info.get("_manifest_status") or item_info.get("status"))
                        if manifest_status in {"DOWNLOADED", "SKIPPEDEXISTING"}:
                            dds_download_count += 1
                        elif item_info.get("_dds_retry_logged"):
                            dds_retry_logged_count += 1
                        else:
                            dds_no_download_count += 1
                    elif item_info is not None:
                        dds_download_count += 1
                    else:
                        dds_no_download_count += 1

            processed_count += len(dds_work_items)

        click.echo(
            "Input download summary: "
            f"processed_features={processed_count}, skipped_features={skipped_count}, "
            f"public_assets_downloaded={asset_download_count}, dds_items_downloaded={dds_download_count}, "
            f"dds_retry_logged={dds_retry_logged_count}, dds_not_downloaded={dds_no_download_count}"
        )
        return

    if uuid:
        if not collection:
            raise click.ClickException("--collection is required when using --uuid.")

        if _is_public_asset_collection(collection):
            aaa_api = make_aaa(username, password, env)
            search_api = make_search(aaa_api, env)
            click.echo(f"Downloading all available STAC assets for UUID: {uuid}")
            downloaded_count = download_public_stac_assets(
                search_api,
                collection,
                uuid,
                download_dir,
                manifest_file=_resolve_downloads_manifest_path(download_dir),
            )
            click.echo(f"Downloaded {downloaded_count} asset(s).")
            return

        if not username or not password:
            raise click.ClickException(
                "--username and --password are required for DDS UUID downloads "
                "(non-public collections)."
            )

        aaa_api = make_aaa(username, password, env)
        dds_api = make_dds(aaa_api, env)
        click.echo(f"Downloading UUID: {uuid}")
        download_dds_item(
            dds_api,
            collection,
            uuid,
            download_dir,
            queued_backoff_seconds=dds_backoff_seconds,
            retry_file=_resolve_downloads_manifest_path(download_dir),
            update_retry_existing_only=False,
        )
        return

    if not username or not password:
        raise click.ClickException(
            "--username and --password are required for order listing/downloading."
        )

    if not order_items and not order_id_filter and not list_orders and not download_available:
        raise click.ClickException(
            "Use --download-available to download AVAILABLE_FOR_DOWNLOAD items, "
            "or use --list to list only."
        )

    rapi_api = make_rapi(username, password, env)

    if list_orders:
        if order_id_filter:
            click.echo(f"Getting order: {order_id_filter}...")
            payload = _safe_rapi_call(rapi_api.get_order, order_id_filter)
            items = _safe_rapi_call(rapi_api.collect_order_items, payload) if payload else []
            if not items:
                click.echo(f"No items found for order {order_id_filter}.")
                return

            click.echo(f"\nFound {len(items)} item(s) in order {order_id_filter}.")
            for item in items:
                click.echo(json.dumps(item, indent=2, ensure_ascii=True))
            return

        if dtstart and dtend:
            list_dtstart = _parse_iso_datetime(dtstart)
            list_dtend = _parse_iso_datetime(dtend)
            if list_dtstart is None or list_dtend is None:
                raise click.ClickException("--dtstart and --dtend must be ISO datetime strings (example: 2026-05-21T00:00:00Z).")
            list_dtstart_label = str(dtstart)
            list_dtend_label = str(dtend)
        else:
            now_utc = datetime.now(timezone.utc)
            list_dtend = now_utc
            list_dtstart = now_utc - timedelta(days=30)
            list_dtstart_label = _format_rapi_datetime(list_dtstart)
            list_dtend_label = _format_rapi_datetime(list_dtend)

        click.echo(f"Getting list of orders from {list_dtstart_label} to {list_dtend_label}...")
        list_params: Dict[str, Any] = {
            "maxOrders": limit,
            "dtstart": _to_rapi_orders_dt_string(list_dtstart),
            "dtend": _to_rapi_orders_dt_string(list_dtend),
            "status": order_status.upper() if order_status else None,
            "collection": collection,
            "env": env,
        }
        click.echo(f"List parameters: {json.dumps(list_params, indent=2)}")
        request_url = _build_rapi_orders_url(
            rapi_api,
            max_orders=limit,
            dtstart=list_dtstart,
            dtend=list_dtend,
            status=order_status,
        )
        click.echo(f"RAPI GET URL: {request_url}")
        payload = _safe_rapi_call(
            rapi_api.get_order_summaries,
            max_orders=limit,
            dtstart=list_dtstart,
            dtend=list_dtend,
            status=order_status,
        )
        orders = payload or []

        if not orders:
            click.echo("No orders found.")
            return

        click.echo(f"\nFound {len(orders)} order(s).")
        for order in orders:
            flat_order = {
                "order_id": order.get("order_id") or "N/A",
                "status": order.get("status") or "N/A",
                "submitted": order.get("submitted") or "N/A",
                "updated": order.get("updated") or "N/A",
                "priority": order.get("priority") or "N/A",
                "items": order.get("items") if order.get("items") is not None else 0,
                "record_ids": order.get("record_ids") or [],
                "collections": order.get("collections") or [],
                "name": order.get("names") or [],
                "destinations": order.get("destinations") or [],
            }
            click.echo(json.dumps(flat_order, indent=2, ensure_ascii=True))
        return

    downloadable_items: List[Dict[str, Any]] = []
    filtered_items: List[Dict[str, Any]] = []

    if order_items or order_id_filter:
        if order_id_filter:
            payload = _safe_rapi_call(rapi_api.get_order, order_id_filter)
            downloadable_items.extend(_safe_rapi_call(rapi_api.collect_order_items, payload))

        order_ids: List[str] = []
        item_ids: List[str] = []
        if order_items:
            order_ids, item_ids = parse_legacy_order_items(order_items)

        for order_id in order_ids:
            payload = _safe_rapi_call(rapi_api.get_order, order_id)
            downloadable_items.extend(_safe_rapi_call(rapi_api.collect_order_items, payload))

        for item_id in item_ids:
            payload = _safe_rapi_call(rapi_api.get_order_item, item_id)
            downloadable_items.extend(_safe_rapi_call(rapi_api.collect_order_items, payload))

        # Explicit order/item selectors can include non-downloadable states.
        for item in downloadable_items:
            status = str(item.get("status", "")).upper()
            if not status or status == "AVAILABLE_FOR_DOWNLOAD":
                filtered_items.append(item)
    else:
        bulk_dtstart = _parse_iso_datetime(dtstart) if dtstart else None
        bulk_dtend = _parse_iso_datetime(dtend) if dtend else None
        if (dtstart and bulk_dtstart is None) or (dtend and bulk_dtend is None):
            raise click.ClickException("--dtstart and --dtend must be ISO datetime strings (example: 2026-05-21T00:00:00Z).")

        payload = _safe_rapi_call(
            rapi_api.list_order_items,
            max_orders=limit,
            dtstart=bulk_dtstart,
            dtend=bulk_dtend,
            status="AVAILABLE_FOR_DOWNLOAD",
        )
        filtered_items = list(payload or [])

    if not filtered_items:
        click.echo("No AVAILABLE_FOR_DOWNLOAD order items found.")
        return

    click.echo(f"Found {len(filtered_items)} AVAILABLE_FOR_DOWNLOAD item(s).")

    _download_rapi_items(
        rapi_api,
        filtered_items,
        download_dir,
        manifest_file=_resolve_downloads_manifest_path(download_dir),
    )


if __name__ == "__main__":
    cli()
