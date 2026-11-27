"""
FastAPI service for Spoolify.
Exposes analytics endpoints, onboarding helpers, and import APIs.
"""

from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, List, Dict, Any, Literal
from urllib.parse import urlsplit
import json
import logging
import os
import shutil
import tempfile
import zipfile

from fastapi import FastAPI, Query, HTTPException, UploadFile, File, Form, Cookie, Depends, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import authentik
from db import get_connection, init_db, list_users, _safe_username
from archive_refresh import archive_status, postpone_archive_reminder, record_archive_refresh
from auth import (
    user_count, create_first_user, verify_user, check_setup_token, CredentialError,
    make_session_token, verify_session_token, revoke_session, revoke_all_sessions,
    SESSION_COOKIE, SESSION_MAX_AGE, user_exists,
)
from importer import ImportFileError, import_file_stats, is_valid_timestamp, load_history_file
from integrity import count_invalid_timestamp_rows
from playback import duration_breakdown, duration_uncertainty, get_status
from request_limits import RequestBodyLimitMiddleware
import throttle
from query_data import (
    get_top_artists, get_top_tracks, get_monthly_stats,
    get_yearly_stats, get_hourly_stats, get_overall_stats,
    get_listening_profile_data, get_unique_artist_count,
    get_unique_track_count, get_date_range, get_peak_month,
    get_overall_stats_filtered, get_unique_artist_count_filtered,
    get_unique_track_count_filtered, get_monthly_stats_filtered,
    get_hourly_stats_filtered, get_yearly_stats_filtered,
    get_top_artists_filtered, get_top_tracks_filtered,
    get_date_range_filtered, get_peak_month_filtered,
    get_yearly_trend, get_wrapped, validate_month_param,
)

logger = logging.getLogger(__name__)

API_DOCS_ENABLED = os.environ.get("SPOOLIFY_API_DOCS", "").strip().lower() in {"1", "true", "yes"}
app = FastAPI(
    title="Spoolify API",
    description="FastAPI service for Spotify listening analytics and onboarding",
    version="1.0.0",
    docs_url="/docs" if API_DOCS_ENABLED else None,
    redoc_url="/redoc" if API_DOCS_ENABLED else None,
    openapi_url="/openapi.json" if API_DOCS_ENABLED else None,
)


# Pages load only same-origin scripts, styles, fonts and data. Inline style attributes are
# still used by the templates, so styles allow 'unsafe-inline'; scripts never do.
CONTENT_SECURITY_POLICY = "; ".join([
    "default-src 'self'",
    "script-src 'self'",
    "style-src 'self' 'unsafe-inline'",
    "img-src 'self' data:",
    "font-src 'self'",
    "connect-src 'self'",
    "object-src 'none'",
    "base-uri 'none'",
    "form-action 'self'",
    "frame-ancestors 'none'",
])
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
}
# FastAPI's interactive docs load Swagger UI / ReDoc from a CDN with inline bootstrap
# scripts, so they are served without the CSP when explicitly enabled.
CSP_EXEMPT_PATHS = {"/docs", "/docs/oauth2-redirect", "/redoc"}


class SecurityHeadersMiddleware:
    """Adds the CSP and related hardening headers to every HTTP response."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        extra = dict(SECURITY_HEADERS)
        if not scope["path"].startswith("/frontend/"):
            extra["Cache-Control"] = "no-store"
        if not API_DOCS_ENABLED or scope["path"] not in CSP_EXEMPT_PATHS:
            extra["Content-Security-Policy"] = CONTENT_SECURITY_POLICY

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                present = {name.lower() for name, _ in headers}
                for name, value in extra.items():
                    if name.lower().encode() not in present:
                        headers.append((name.lower().encode(), value.encode()))
                message = {**message, "headers": headers}
            await send(message)

        if scope["method"] not in {"GET", "HEAD", "OPTIONS"}:
            headers = Request(scope).headers
            origin = headers.get("origin")
            try:
                # The proxy must preserve Host. TLS may terminate upstream of the application.
                origin_host = urlsplit(origin).netloc if origin is not None else None
            except ValueError:
                origin_host = ""
            if headers.get("sec-fetch-site") in {"same-site", "cross-site"} or (
                origin is not None and (not origin_host or origin_host.lower() != headers.get("host", "").lower())
            ):
                response = JSONResponse({"detail": "Cross-origin request denied"}, status_code=403)
                await response(scope, receive, send_with_headers)
                return

        await self.app(scope, receive, send_with_headers)


def get_current_user(spoolify_session: Optional[str] = Cookie(None)) -> str:
    """FastAPI dependency for API routes — returns username or raises 401."""
    username = verify_session_token(spoolify_session) if spoolify_session else None
    if not username:
        raise HTTPException(status_code=401, detail="Not authenticated")
    return username


def session_user(spoolify_session: Optional[str] = Cookie(None)) -> Optional[str]:
    """FastAPI dependency for page routes — returns username or None (no error)."""
    return verify_session_token(spoolify_session) if spoolify_session else None


def _cookie_secure() -> bool:
    """Set SPOOLIFY_COOKIE_SECURE=1 when Spoolify is served over HTTPS (e.g. behind a TLS proxy)."""
    return os.environ.get("SPOOLIFY_COOKIE_SECURE", "").strip().lower() in {"1", "true", "yes"}


def _set_session_cookie(response, username: str, *, secure: bool = False) -> None:
    response.set_cookie(
        SESSION_COOKIE,
        make_session_token(username),
        max_age=SESSION_MAX_AGE,
        httponly=True,
        samesite="lax",
        secure=secure or _cookie_secure(),
    )


def _clear_session_cookie(response) -> None:
    response.delete_cookie(SESSION_COOKIE, httponly=True, samesite="lax", secure=_cookie_secure())

API_SCHEMA_VERSION = "2.0.0"

# ZIP safety limits for onboarding uploads.
MAX_ZIP_UPLOAD_BYTES = 200 * 1024 * 1024
MAX_ZIP_ENTRIES = 2000
MAX_ZIP_JSON_FILES = 500
MAX_ZIP_TOTAL_UNCOMPRESSED_BYTES = 512 * 1024 * 1024
MAX_ZIP_FILE_UNCOMPRESSED_BYTES = 64 * 1024 * 1024
MAX_ZIP_COMPRESSION_RATIO = 200

# Request body limits, enforced by RequestBodyLimitMiddleware before any parsing.
UPLOAD_PATHS = {"/onboarding/validate-archive-zip", "/onboarding/import-zip"}
MULTIPART_OVERHEAD_BYTES = 1024 * 1024
MAX_REQUEST_BODY_BYTES = 1024 * 1024  # every non-upload request (JSON, forms)


def _body_limit_for(path: str) -> int:
    if path in UPLOAD_PATHS:
        return MAX_ZIP_UPLOAD_BYTES + MULTIPART_OVERHEAD_BYTES
    return MAX_REQUEST_BODY_BYTES


# Starlette runs the last-added middleware first: security headers wrap everything,
# including the 401/413 responses produced by the body limit.
app.add_middleware(
    RequestBodyLimitMiddleware,
    limit_for=lambda path: _body_limit_for(path),
    requires_session=lambda path: path in UPLOAD_PATHS,
    session_valid=lambda token: verify_session_token(token) is not None,
    cookie_name=SESSION_COOKIE,
)
app.add_middleware(SecurityHeadersMiddleware)

ACCOUNT_INFO_EXPORT_MARKERS = {
    "yoursoundcapsule.json",
    "yourlibrary.json",
    "wrapped2025.json",
    "userdata.json",
    "streaminghistory_podcast_0.json",
    "streaminghistory_music_0.json",
    "streaminghistory_music_1.json",
    "searchqueries.json",
    "playlists1.json",
    "payments.json",
    "messagedata.json",
    "marquee.json",
    "identity.json",
    "identifiers.json",
    "follow.json",
    "duonewfamily.json",
}

FRONTEND_DIR = Path(__file__).resolve().parent / "frontend"
if FRONTEND_DIR.exists():
    app.mount("/frontend", StaticFiles(directory=str(FRONTEND_DIR)), name="frontend")


# ==============================================================================
# PYDANTIC MODELS
# ==============================================================================

class Artist(BaseModel):
    name: str
    minutes: int


class Track(BaseModel):
    name: str
    artist: str
    minutes: int


class MonthlyEntry(BaseModel):
    month: str
    plays: int
    minutes: int


class YearlyEntry(BaseModel):
    year: str
    plays: int
    minutes: int


class HourlyEntry(BaseModel):
    hour: int
    plays: int
    minutes: int


class OverallStats(BaseModel):
    total_minutes: int
    total_minutes_exact: float
    total_hours: float
    total_plays: int


class BucketStats(BaseModel):
    night: float
    morning: float
    afternoon: float
    evening: float


class ListeningProfile(BaseModel):
    bucket_minutes: BucketStats
    bucket_pct: BucketStats
    primary_profile: str
    primary_pct: float
    peak_hour: Optional[int]
    confidence: str
    skew: Optional[str] = None
    very_low_night: Optional[bool] = None
    total_minutes: Optional[float] = None
    total_minutes_exact: Optional[float] = None


class HealthResponse(BaseModel):
    status: str
    message: str


class StatsResponse(BaseModel):
    overall: OverallStats
    profile: ListeningProfile
    top_artists: List[Artist]
    top_tracks: List[Track]


class LoginRequest(BaseModel):
    username: str
    password: str


class SetupRequest(BaseModel):
    username: str
    password: str
    setup_token: str = ""


class ArchivePathRequest(BaseModel):
    path: str
    user: Optional[str] = None


class OnboardingImportRequest(BaseModel):
    path: str
    user: Optional[str] = None
    mode: str = "historical_backfill"


def _extract_username_from_files(files: List[Path]) -> Optional[str]:
    """Detect Spotify username from the username field present in streaming history entries."""
    for file_path in files[:3]:
        try:
            with file_path.open("r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, list):
                continue
            for entry in data[:10]:
                if isinstance(entry, dict):
                    raw = entry.get("username", "")
                    if raw and isinstance(raw, str):
                        candidate = raw.strip()
                        try:
                            return _safe_username(candidate)
                        except ValueError:
                            continue
        except Exception:
            continue
    return None


def _generated_at_utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def _with_meta(data: Any, year: Optional[Any] = None, **extra_meta: Any) -> Dict[str, Any]:
    meta: Dict[str, Any] = {
        "generated_at": _generated_at_utc(),
        "schema_version": API_SCHEMA_VERSION,
    }
    if year is not None:
        meta["year"] = str(year)
    meta.update(extra_meta)
    return {
        "meta": meta,
        "data": data,
    }


def _get_import_base() -> Path:
    """Returns the base directory that import paths must be within."""
    base = os.environ.get("SPOOLIFY_IMPORT_BASE")
    if base:
        return Path(base).expanduser().resolve()
    return Path.home().resolve()


def _is_macos_metadata(name: str) -> bool:
    """Finder adds __MACOSX/ and AppleDouble '._*' files when re-zipping; they are not history."""
    parts = name.replace("\\", "/").split("/")
    return "__MACOSX" in parts or parts[-1].startswith("._")


def _discover_json_files(input_path: str) -> List[Path]:
    path = Path(input_path).expanduser().resolve()

    # Prevent path traversal: ensure the resolved path is within the allowed base.
    allowed_base = _get_import_base()
    try:
        path.relative_to(allowed_base)
    except ValueError:
        raise HTTPException(
            status_code=400,
            detail=(
                "Import path must be within the allowed import directory. "
                "Set SPOOLIFY_IMPORT_BASE to override."
            ),
        )

    if not path.exists():
        raise HTTPException(status_code=400, detail="Path does not exist")

    if path.is_file():
        if path.suffix.lower() != ".json":
            raise HTTPException(status_code=400, detail="Expected a .json file or directory containing .json files")
        return [path]

    files = []
    for candidate in sorted(path.iterdir()):
        if candidate.suffix.lower() != ".json" or _is_macos_metadata(candidate.name) or not candidate.is_file():
            continue
        if not candidate.resolve().is_relative_to(allowed_base):
            raise HTTPException(status_code=400, detail="Archive contains a JSON file outside the allowed import directory")
        files.append(candidate)
    if not files:
        raise HTTPException(status_code=400, detail="No .json files were found in the provided directory")
    return files


def _select_files_for_sampling(files: List[Path], max_files: int = 8) -> List[Path]:
    """Select files evenly across sorted archive list to avoid oldest-file bias."""
    if len(files) <= max_files:
        return files

    selected: List[Path] = []
    for i in range(max_files):
        idx = round(i * (len(files) - 1) / (max_files - 1))
        selected.append(files[idx])
    return selected


def _iter_sample_entries(data: List[Any], per_file_limit: int = 250) -> List[Any]:
    """Sample entries from both start and end of a file for better timespan coverage."""
    if len(data) <= per_file_limit:
        return data

    head_n = per_file_limit // 2
    tail_n = per_file_limit - head_n
    return data[:head_n] + data[-tail_n:]


def _detect_account_export_markers(files: List[Path]) -> List[str]:
    markers_found = {
        p.name.lower()
        for p in files
        if p.name.lower() in ACCOUNT_INFO_EXPORT_MARKERS
    }
    return sorted(markers_found)


def _validate_archive_files(files: List[Path], source_label: str, archive_type: str, username: Optional[str] = None) -> Dict[str, Any]:
    expected_keys = {
        "ts",
        "ms_played",
        "spotify_track_uri",
        "master_metadata_track_name",
        "master_metadata_album_artist_name",
    }

    issues: List[str] = []
    files_sampled = 0
    sampled_entries = 0
    valid_track_uri_entries = 0
    missing_track_uri_entries = 0
    expected_key_hits = 0
    expected_key_checks = 0
    min_ts = None
    max_ts = None

    sampled_files = _select_files_for_sampling(files, max_files=8)
    account_markers = _detect_account_export_markers(files)
    detected_export_type = "account_info_export" if account_markers else "extended_streaming_history_archive"

    if account_markers:
        issues.append(
            "Detected account-info export markers. This looks like an account export package, not a pure Extended Streaming History drop."
        )

    # Every file gets the same structural check as the import; entries are sampled
    # across the archive and from both ends of each sampled file.
    sampled_set = set(sampled_files)
    unreadable_files: List[Dict[str, str]] = []
    invalid_timestamp_entries = 0
    for file_path in files:
        is_sampled = file_path in sampled_set
        if is_sampled:
            files_sampled += 1
        try:
            data = load_history_file(file_path)
        except ImportFileError as exc:
            unreadable_files.append({"file": exc.file_name, "reason": exc.reason})
            issues.append(f"{exc.file_name} {exc.reason}. Nothing can be imported until it is removed or replaced.")
            continue
        if not is_sampled:
            continue

        for entry in _iter_sample_entries(data, per_file_limit=250):
            if not isinstance(entry, dict):
                continue

            sampled_entries += 1
            for key in expected_keys:
                expected_key_checks += 1
                if key in entry:
                    expected_key_hits += 1

            if entry.get("spotify_track_uri"):
                valid_track_uri_entries += 1
                if not is_valid_timestamp(entry.get("ts")):
                    invalid_timestamp_entries += 1
            else:
                missing_track_uri_entries += 1

            parsed_ts = _parse_ts(entry.get("ts"))
            if parsed_ts is not None:
                if min_ts is None or parsed_ts < min_ts:
                    min_ts = parsed_ts
                if max_ts is None or parsed_ts > max_ts:
                    max_ts = parsed_ts

    if sampled_entries == 0:
        issues.append("No valid entries found while sampling archive files.")
    if invalid_timestamp_entries:
        issues.append(
            f"{invalid_timestamp_entries} sampled entries have invalid timestamps; "
            "entries like these are skipped and reported during import."
        )

    if username:
        conn = get_connection(username)
        init_db(conn)
        try:
            db_total_rows = _get_db_total_rows(conn)
            db_latest_ts = _get_db_latest_ts(conn)
        finally:
            conn.close()
    else:
        db_total_rows = 0
        db_latest_ts = None
    recommendation = _recommend_mode(db_total_rows, max_ts, db_latest_ts)

    key_match_pct = round((expected_key_hits / expected_key_checks) * 100, 2) if expected_key_checks else 0.0

    return {
        "path": source_label,
        "archive_type": archive_type,
        "json_files_found": len(files),
        "json_files_sampled": files_sampled,
        "sampled_file_names": [p.name for p in sampled_files],
        "sampled_entries": sampled_entries,
        "detected_export_type": detected_export_type,
        "account_export_markers_found": account_markers,
        "entries_with_track_uri": valid_track_uri_entries,
        "entries_missing_track_uri": missing_track_uri_entries,
        "entries_invalid_timestamp": invalid_timestamp_entries,
        "unreadable_files": unreadable_files,
        "expected_key_match_pct": key_match_pct,
        "archive_timespan": {
            "start": min_ts.isoformat() if min_ts else None,
            "end": max_ts.isoformat() if max_ts else None,
        },
        "db_state": {
            "total_rows": db_total_rows,
            "latest_ts": db_latest_ts.isoformat() if db_latest_ts else None,
        },
        "issues": issues,
        **recommendation,
    }


def _import_archive_files(files: List[Path], mode: str, username: Optional[str] = None) -> Dict[str, Any]:
    if mode not in {"historical_backfill", "ongoing_sync_prep"}:
        raise HTTPException(status_code=400, detail="mode must be either historical_backfill or ongoing_sync_prep")

    account_markers = _detect_account_export_markers(files)
    if account_markers:
        joined = ", ".join(account_markers)
        raise HTTPException(
            status_code=400,
            detail=(
                "Detected Spotify account-info export files "
                f"({joined}). Spoolify currently imports only Extended Streaming History JSON files."
            ),
        )

    if not username:
        username = _extract_username_from_files(files)
    if not username:
        raise HTTPException(status_code=400, detail="Could not detect Spotify username from archive. Pass user explicitly.")

    # Check every file before writing anything, so an unusable file cannot leave a
    # partial import behind.
    unreadable = []
    for file_path in files:
        try:
            load_history_file(file_path)
        except ImportFileError as exc:
            unreadable.append(str(exc))
    if unreadable:
        raise HTTPException(
            status_code=400,
            detail="Nothing was imported because some files could not be used: " + "; ".join(unreadable),
        )

    conn = get_connection(username)
    init_db(conn)

    totals = {
        "inserted": 0,
        "duplicates": 0,
        "attempted": 0,
        "skipped_missing_track_uri": 0,
        "rejected_invalid": 0,
    }
    file_summaries: List[Dict[str, Any]] = []
    coverages = []

    try:
        for file_path in files:
            stats = import_file_stats(conn, str(file_path), update_archive=False)
            if stats["covered_until_ms"] is not None:
                coverages.append(stats["covered_until_ms"])
            totals["inserted"] += stats["inserted"]
            totals["duplicates"] += stats["duplicates"]
            totals["attempted"] += stats["attempted"]
            totals["skipped_missing_track_uri"] += stats["skipped_missing_track_uri"]
            totals["rejected_invalid"] += stats["rejected_invalid"]
            file_summaries.append(
                {
                    "file": file_path.name,
                    "inserted": stats["inserted"],
                    "duplicates": stats["duplicates"],
                    "attempted": stats["attempted"],
                    "rejected_invalid": stats["rejected_invalid"],
                    "rejections": stats["rejections"],
                }
            )

        record_archive_refresh(conn, max(coverages, default=None))
        totals["total_rows"] = conn.execute("SELECT COUNT(*) FROM listening_plays").fetchone()[0]
        return {
            "user": username,
            "mode": mode,
            "files_processed": len(files),
            "totals": totals,
            "files": file_summaries,
        }
    except Exception as e:
        logger.error("Import failed: %s", e, exc_info=True)
        raise HTTPException(status_code=500, detail="Import failed")
    finally:
        conn.close()


def _extract_zip_json_files(upload: UploadFile) -> List[Path]:
    if not upload.filename or not upload.filename.lower().endswith(".zip"):
        raise HTTPException(status_code=400, detail="Please upload a .zip archive")

    with tempfile.TemporaryDirectory(prefix="spoolify_zip_") as temp_dir:
        temp_dir_path = Path(temp_dir)
        zip_path = temp_dir_path / "upload.zip"

        # Copy uploaded bytes with a strict upper bound to prevent oversized uploads.
        total_uploaded = 0
        upload.file.seek(0)
        with zip_path.open("wb") as f:
            while True:
                chunk = upload.file.read(1024 * 1024)
                if not chunk:
                    break
                total_uploaded += len(chunk)
                if total_uploaded > MAX_ZIP_UPLOAD_BYTES:
                    raise HTTPException(
                        status_code=400,
                        detail=(
                            "ZIP upload is too large. "
                            f"Max allowed size is {MAX_ZIP_UPLOAD_BYTES // (1024 * 1024)} MB."
                        ),
                    )
                f.write(chunk)

        try:
            with zipfile.ZipFile(zip_path) as zf:
                infos = zf.infolist()
                if len(infos) > MAX_ZIP_ENTRIES:
                    raise HTTPException(
                        status_code=400,
                        detail=(
                            "ZIP has too many entries. "
                            f"Max allowed is {MAX_ZIP_ENTRIES}."
                        ),
                    )

                json_infos = []
                total_uncompressed = 0
                for info in infos:
                    if info.is_dir():
                        continue

                    normalized_name = info.filename.replace("\\", "/")
                    parts = Path(normalized_name).parts
                    if normalized_name.startswith("/") or ".." in parts:
                        raise HTTPException(status_code=400, detail="ZIP contains unsafe file paths")

                    # Block symlink-like entries from untrusted archives.
                    mode_bits = (info.external_attr >> 16) & 0o170000
                    if mode_bits == 0o120000:
                        raise HTTPException(status_code=400, detail="ZIP contains unsupported symlink entries")

                    if info.flag_bits & 0x1:
                        raise HTTPException(status_code=400, detail="Encrypted ZIP entries are not supported")

                    if not normalized_name.lower().endswith(".json") or _is_macos_metadata(normalized_name):
                        continue

                    if info.file_size > MAX_ZIP_FILE_UNCOMPRESSED_BYTES:
                        raise HTTPException(
                            status_code=400,
                            detail=(
                                f"ZIP entry {Path(normalized_name).name} is too large after decompression. "
                                f"Max per JSON file is {MAX_ZIP_FILE_UNCOMPRESSED_BYTES // (1024 * 1024)} MB."
                            ),
                        )

                    compressed_size = max(info.compress_size, 1)
                    ratio = info.file_size / compressed_size
                    if info.file_size >= (1024 * 1024) and ratio > MAX_ZIP_COMPRESSION_RATIO:
                        raise HTTPException(
                            status_code=400,
                            detail=(
                                f"ZIP entry {Path(normalized_name).name} has suspicious compression ratio ({ratio:.1f}x)."
                            ),
                        )

                    total_uncompressed += info.file_size
                    if total_uncompressed > MAX_ZIP_TOTAL_UNCOMPRESSED_BYTES:
                        raise HTTPException(
                            status_code=400,
                            detail=(
                                "Total decompressed JSON size is too large. "
                                f"Max allowed is {MAX_ZIP_TOTAL_UNCOMPRESSED_BYTES // (1024 * 1024)} MB."
                            ),
                        )

                    json_infos.append(info)

                if not json_infos:
                    raise HTTPException(status_code=400, detail="No .json files found inside ZIP archive")
                if len(json_infos) > MAX_ZIP_JSON_FILES:
                    raise HTTPException(
                        status_code=400,
                        detail=(
                            "ZIP contains too many JSON files. "
                            f"Max allowed is {MAX_ZIP_JSON_FILES}."
                        ),
                    )

                staged_dir = Path(tempfile.mkdtemp(prefix="spoolify_zip_staged_"))
                staged_files: List[Path] = []
                try:
                    for idx, info in enumerate(json_infos):
                        target_dir = staged_dir / f"{idx:04d}"
                        target_dir.mkdir(parents=True, exist_ok=True)
                        target = target_dir / Path(info.filename).name

                        with zf.open(info, "r") as src, target.open("wb") as dst:
                            written = 0
                            while True:
                                chunk = src.read(1024 * 1024)
                                if not chunk:
                                    break
                                written += len(chunk)
                                if written > MAX_ZIP_FILE_UNCOMPRESSED_BYTES:
                                    raise HTTPException(
                                        status_code=400,
                                        detail=(
                                            f"ZIP entry {target.name} exceeded per-file decompression limit."
                                        ),
                                    )
                                dst.write(chunk)

                        staged_files.append(target)

                    return staged_files
                except Exception:
                    shutil.rmtree(staged_dir, ignore_errors=True)
                    raise
        except zipfile.BadZipFile:
            raise HTTPException(status_code=400, detail="Uploaded file is not a valid ZIP archive")


def _cleanup_staged_files(files: List[Path]) -> None:
    if not files:
        return
    # Files are staged as <tmpdir>/<idx>/<filename>; remove the whole tmpdir.
    staged_dir = files[0].parent.parent
    if "spoolify_zip_staged_" in staged_dir.name:
        shutil.rmtree(staged_dir, ignore_errors=True)


def _parse_ts(ts_value: Any) -> Optional[datetime]:
    """Parse a timestamp to an aware UTC datetime (naive values are taken as UTC)."""
    if not ts_value or not isinstance(ts_value, str):
        return None
    try:
        parsed = datetime.fromisoformat(ts_value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _get_db_total_rows(conn) -> int:
    cur = conn.cursor()
    return int(cur.execute("SELECT COUNT(*) FROM plays").fetchone()[0])


def _get_db_latest_ts(conn) -> Optional[datetime]:
    cur = conn.cursor()
    max_ts = cur.execute("SELECT MAX(ts) FROM plays").fetchone()[0]
    return _parse_ts(max_ts)


def _recommend_mode(total_rows: int, archive_latest: Optional[datetime], db_latest: Optional[datetime]) -> Dict[str, str]:
    if total_rows == 0:
        return {
            "recommended_mode": "historical_backfill",
            "reason": "Database is empty, so importing full archive history is recommended first."
        }

    if archive_latest is None:
        return {
            "recommended_mode": "historical_backfill",
            "reason": "Archive timestamps are incomplete, so treat this as a backfill import."
        }

    now_utc = datetime.now(timezone.utc)
    recency_days = (now_utc - archive_latest.astimezone(timezone.utc)).days
    if recency_days <= 30 and db_latest is not None:
        return {
            "recommended_mode": "ongoing_sync_prep",
            "reason": "Archive includes recent playback. Import it to add newer plays to your existing history."
        }

    return {
        "recommended_mode": "historical_backfill",
        "reason": "Archive appears to be a broad history import rather than a recent incremental update."
    }


def _build_profile_from_hourly_rows(hourly_rows: List[Any]) -> Dict[str, Any]:
    bucket_minutes = {
        "night": 0.0,
        "morning": 0.0,
        "afternoon": 0.0,
        "evening": 0.0,
    }
    total_minutes = 0.0
    peak_hour = None
    peak_hour_minutes = -1.0

    for hour, _plays, minutes in hourly_rows:
        minute_value = float(minutes or 0)
        total_minutes += minute_value
        numeric_hour = int(hour)

        if numeric_hour < 6:
            bucket_minutes["night"] += minute_value
        elif numeric_hour < 12:
            bucket_minutes["morning"] += minute_value
        elif numeric_hour < 18:
            bucket_minutes["afternoon"] += minute_value
        else:
            bucket_minutes["evening"] += minute_value

        if minute_value > peak_hour_minutes:
            peak_hour_minutes = minute_value
            peak_hour = numeric_hour

    if total_minutes <= 0:
        return {
            "primary_profile": "unknown",
            "primary_pct": 0,
            "bucket_pct": {key: 0 for key in bucket_minutes},
            "peak_hour": None,
        }

    bucket_pct = {
        key: round((value / total_minutes) * 100, 1)
        for key, value in bucket_minutes.items()
    }
    primary_profile = max(bucket_pct, key=bucket_pct.get)

    return {
        "primary_profile": primary_profile,
        "primary_pct": bucket_pct[primary_profile],
        "bucket_pct": bucket_pct,
        "peak_hour": peak_hour,
    }


# ==============================================================================
# ENDPOINTS
# ==============================================================================

@app.get("/login", include_in_schema=False)
def login_page(user: Optional[str] = Depends(session_user)):
    if user:
        return RedirectResponse("/", status_code=302)
    if user_count() == 0:
        return RedirectResponse("/setup", status_code=302)
    page = FRONTEND_DIR / "login.html"
    if not page.exists():
        raise HTTPException(status_code=500, detail="Login page missing")
    if not authentik.config():
        return FileResponse(page)
    html = page.read_text(encoding="utf-8")
    before, _, form_and_after = html.partition("<!-- Password form start -->")
    _, _, after = form_and_after.partition("<!-- Password form end -->")
    return HTMLResponse(
        before
        + '<a class="auth-sso" href="/auth/authentik">'
        '<span>Sign in with Beachill</span><span class="auth-sso-arrow" aria-hidden="true">&#8594;</span></a>'
        + after
    )


@app.get("/auth/authentik", include_in_schema=False)
def authentik_start(user: Optional[str] = Depends(session_user)):
    settings = authentik.config()
    if settings is None:
        raise HTTPException(status_code=404)
    if user:
        return RedirectResponse("/", status_code=303)
    location, flow = authentik.begin(settings)
    response = RedirectResponse(location, status_code=303)
    response.set_cookie(
        authentik.FLOW_COOKIE, flow, max_age=authentik.FLOW_MAX_AGE, path=authentik.CALLBACK_PATH,
        secure=True, httponly=True, samesite="lax",
    )
    return response


@app.get(authentik.CALLBACK_PATH, include_in_schema=False)
def authentik_callback(request: Request, user: Optional[str] = Depends(session_user)):
    settings = authentik.config()
    if settings is None:
        raise HTTPException(status_code=404)
    response = RedirectResponse("/", status_code=303)
    if not user:
        try:
            if "error" in request.query_params:
                raise authentik.SignInError
            username = authentik.complete(
                settings, request.cookies.get(authentik.FLOW_COOKIE, ""),
                request.query_params.get("state", ""), request.query_params.get("code", ""),
            )
            if not user_exists(username):
                raise authentik.SignInError
        except authentik.SIGN_IN_ERRORS:
            response = HTMLResponse(
                '<p>Authentik sign-in failed or this account is not linked to Spoolify.</p>'
                '<p><a href="/login">Return to sign in</a></p>',
                status_code=400,
            )
        else:
            _set_session_cookie(response, username, secure=True)
    response.delete_cookie(
        authentik.FLOW_COOKIE, path=authentik.CALLBACK_PATH, secure=True, httponly=True, samesite="lax",
    )
    return response


@app.get("/setup", include_in_schema=False)
def setup_page(user: Optional[str] = Depends(session_user)):
    if user_count() > 0:
        return RedirectResponse("/login", status_code=302)
    page = FRONTEND_DIR / "setup.html"
    if not page.exists():
        raise HTTPException(status_code=500, detail="Setup page missing")
    return FileResponse(page)


@app.post("/auth/setup")
def auth_setup(payload: SetupRequest):
    if user_count() > 0:
        raise HTTPException(status_code=403, detail="Setup already complete")
    if not check_setup_token(payload.setup_token):
        raise HTTPException(status_code=403, detail="A valid setup token is required")
    username = payload.username.strip()
    if not username or not payload.password:
        raise HTTPException(status_code=400, detail="Username and password are required")
    try:
        created = create_first_user(username, payload.password)
    except CredentialError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if not created:
        # Another request completed setup between the checks above and this insert.
        raise HTTPException(status_code=403, detail="Setup already complete")
    response = JSONResponse({"ok": True, "username": username})
    _set_session_cookie(response, username)
    _set_device_cookie(response, username, None)
    return response


def _set_device_cookie(response, username: str, existing_device: Optional[str]) -> None:
    """Mark this browser as a trusted device for the account (see throttle.py)."""
    if existing_device:
        return
    response.set_cookie(
        throttle.DEVICE_COOKIE,
        throttle.make_device_cookie(username),
        max_age=throttle.DEVICE_MAX_AGE,
        path="/auth",
        httponly=True,
        samesite="lax",
        secure=_cookie_secure(),
    )


@app.post("/auth/login")
def auth_login(payload: LoginRequest, request: Request):
    client_ip = request.client.host if request.client else "unknown"
    device = throttle.trusted_device(request.cookies.get(throttle.DEVICE_COOKIE), payload.username)
    wait = throttle.retry_after(client_ip, payload.username, device)
    if wait:
        # Same response whether or not the account exists; the password is not checked.
        raise HTTPException(
            status_code=429,
            detail=f"Too many sign-in attempts. Try again in {wait} seconds.",
            headers={"Retry-After": str(wait)},
        )
    with throttle.verification_slot() as acquired:
        if not acquired:
            raise HTTPException(status_code=503, detail="Sign-in is busy; please retry shortly.", headers={"Retry-After": "1"})
        valid = verify_user(payload.username, payload.password)
    if not valid:
        throttle.record_failure(client_ip, payload.username, device)
        raise HTTPException(status_code=401, detail="Invalid username or password")
    throttle.clear_device(device)
    response = JSONResponse({"ok": True, "username": payload.username})
    _set_session_cookie(response, payload.username)
    _set_device_cookie(response, payload.username, device)
    return response


@app.post("/auth/logout", include_in_schema=False)
def auth_logout(spoolify_session: Optional[str] = Cookie(None)):
    """Sign out this browser only: its session is revoked server-side."""
    if spoolify_session:
        revoke_session(spoolify_session)
    response = RedirectResponse("/login", status_code=302)
    _clear_session_cookie(response)
    return response


@app.post("/auth/logout-all", include_in_schema=False)
def auth_logout_all(current_user: str = Depends(get_current_user)):
    """Sign out everywhere: revoke every session of the current account."""
    revoke_all_sessions(current_user)
    response = RedirectResponse("/login", status_code=302)
    _clear_session_cookie(response)
    return response


@app.get("/auth/me")
def auth_me(current_user: str = Depends(get_current_user)):
    return {"username": current_user}


@app.get("/", include_in_schema=False)
def onboarding_home(request: Request, user: Optional[str] = Depends(session_user)):
    if not user:
        return RedirectResponse("/login", status_code=302)
    force_import = request.query_params.get("import") == "1"
    if not force_import:
        conn = get_connection(user)
        init_db(conn)
        try:
            count = conn.execute("SELECT COUNT(*) FROM plays").fetchone()[0]
            if count > 0:
                return RedirectResponse("/dashboard", status_code=302)
        except Exception:
            pass
        finally:
            conn.close()
    index = FRONTEND_DIR / "index.html"
    if not index.exists():
        raise HTTPException(status_code=500, detail="Frontend assets are missing")
    return FileResponse(index)

@app.get("/health", response_model=HealthResponse)
def health():
    """Health check endpoint."""
    return {
        "status": "healthy",
        "message": "Spoolify API is running"
    }


@app.get("/users")
def users(current_user: str = Depends(get_current_user)):
    """Return the caller's username if they have a local database."""
    return {"users": [current_user] if current_user in list_users() else []}


@app.get("/stats")
def stats(current_user: str = Depends(get_current_user)):
    """Get comprehensive listening statistics."""
    conn = get_connection(current_user)
    init_db(conn)
    try:
        overall = get_overall_stats(conn)
        profile = get_listening_profile_data(conn)
        top_artists_data = get_top_artists(conn, limit=10)
        top_tracks_data = get_top_tracks(conn, limit=10)
        payload = {
            "overall": overall,
            "profile": profile,
            "top_artists": [
                {"name": artist, "minutes": int(minutes)}
                for artist, minutes in top_artists_data
            ],
            "top_tracks": [
                {"name": track, "artist": artist, "minutes": int(minutes)}
                for track, artist, minutes in top_tracks_data
            ],
        }
        return _with_meta(payload)
    except Exception as e:
        logger.error("Internal error in /stats: %s", e, exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")
    finally:
        conn.close()


@app.get("/top-artists")
def top_artists(current_user: str = Depends(get_current_user), limit: int = Query(10, ge=1, le=100)):
    """Get top artists by listening time."""
    conn = get_connection(current_user)
    init_db(conn)
    try:
        data = get_top_artists(conn, limit=limit, include_plays=True)
        payload = [{"name": artist, "minutes": int(minutes), "plays": plays} for artist, minutes, plays in data]
        return _with_meta(payload)
    except Exception as e:
        logger.error("Internal error in /top-artists: %s", e, exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")
    finally:
        conn.close()


@app.get("/top-tracks")
def top_tracks(current_user: str = Depends(get_current_user), limit: int = Query(10, ge=1, le=100)):
    """Get top tracks by listening time."""
    conn = get_connection(current_user)
    init_db(conn)
    try:
        data = get_top_tracks(conn, limit=limit)
        payload = [
            {"name": track, "artist": artist, "minutes": int(minutes)}
            for track, artist, minutes in data
        ]
        return _with_meta(payload)
    except Exception as e:
        logger.error("Internal error in /top-tracks: %s", e, exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")
    finally:
        conn.close()


@app.get("/monthly")
def monthly(current_user: str = Depends(get_current_user)) -> Dict[str, Any]:
    """Get monthly listening statistics."""
    conn = get_connection(current_user)
    init_db(conn)
    try:
        data = get_monthly_stats(conn)
        payload = [
            {"month": month, "plays": plays, "minutes": int(minutes)}
            for month, plays, minutes in data
        ]
        return _with_meta(payload)
    except Exception as e:
        logger.error("Internal error in /monthly: %s", e, exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")
    finally:
        conn.close()


@app.get("/yearly")
def yearly(current_user: str = Depends(get_current_user)) -> Dict[str, Any]:
    """Get yearly listening statistics."""
    conn = get_connection(current_user)
    init_db(conn)
    try:
        data = get_yearly_stats(conn)
        payload = [
            {"year": year, "plays": plays, "minutes": int(minutes)}
            for year, plays, minutes in data
        ]
        return _with_meta(payload)
    except Exception as e:
        logger.error("Internal error in /yearly: %s", e, exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")
    finally:
        conn.close()


@app.get("/hourly")
def hourly(current_user: str = Depends(get_current_user)) -> Dict[str, Any]:
    """Get hour-of-day listening statistics."""
    conn = get_connection(current_user)
    init_db(conn)
    try:
        data = get_hourly_stats(conn)
        payload = [
            {"hour": hour, "plays": plays, "minutes": int(minutes)}
            for hour, plays, minutes in data
        ]
        return _with_meta(payload)
    except Exception as e:
        logger.error("Internal error in /hourly: %s", e, exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")
    finally:
        conn.close()


@app.get("/trends")
def trends(current_user: str = Depends(get_current_user)) -> Dict[str, Any]:
    """Get yearly trend analysis."""
    conn = get_connection(current_user)
    init_db(conn)
    try:
        data = get_yearly_trend(conn)
        return _with_meta(data)
    except Exception as e:
        logger.error("Internal error in /trends: %s", e, exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")
    finally:
        conn.close()


@app.get("/wrapped", include_in_schema=False)
def wrapped_page(user: Optional[str] = Depends(session_user)):
    if not user:
        return RedirectResponse("/login", status_code=302)
    wrapped_file = FRONTEND_DIR / "wrapped.html"
    if not wrapped_file.exists():
        raise HTTPException(status_code=500, detail="Wrapped page is missing")
    return FileResponse(wrapped_file)


@app.get("/api/wrapped")
def wrapped(current_user: str = Depends(get_current_user), year: Optional[int] = Query(None, description="Specific year to analyze (defaults to most recent)")):
    """Get wrapped summary for a year."""
    conn = get_connection(current_user)
    init_db(conn)
    try:
        year_str = str(year) if year else None
        data = get_wrapped(conn, year_str)
        if "error" in data:
            raise HTTPException(status_code=404, detail=data["error"])
        wrapped_year = data.get("year") if isinstance(data, dict) else year
        return _with_meta(data, year=wrapped_year)
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Internal error in /api/wrapped: %s", e, exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")
    finally:
        conn.close()


@app.post("/onboarding/validate-archive")
def onboarding_validate_archive(payload: ArchivePathRequest, current_user: str = Depends(get_current_user)) -> Dict[str, Any]:
    """Validate Spotify archive structure before import."""
    files = _discover_json_files(payload.path)
    archive_type = "file" if payload.path.strip().lower().endswith(".json") else "directory"
    return _validate_archive_files(files, source_label=payload.path, archive_type=archive_type, username=current_user)


@app.post("/onboarding/validate-archive-zip")
def onboarding_validate_archive_zip(file: UploadFile = File(...), current_user: str = Depends(get_current_user)) -> Dict[str, Any]:
    """Validate Spotify archive from uploaded ZIP file."""
    staged_files = _extract_zip_json_files(file)
    try:
        return _validate_archive_files(
            staged_files,
            source_label=file.filename or "uploaded.zip",
            archive_type="zip_upload",
            username=current_user,
        )
    finally:
        _cleanup_staged_files(staged_files)


@app.post("/onboarding/import")
def onboarding_import_archive(payload: OnboardingImportRequest, current_user: str = Depends(get_current_user)) -> Dict[str, Any]:
    """Import Spotify archive files through onboarding flow."""
    files = _discover_json_files(payload.path)
    return _import_archive_files(files, mode=payload.mode, username=current_user)


@app.post("/onboarding/import-zip")
def onboarding_import_archive_zip(
    file: UploadFile = File(...),
    mode: str = Form("historical_backfill"),
    current_user: str = Depends(get_current_user),
) -> Dict[str, Any]:
    """Import Spotify archive from uploaded ZIP file."""
    staged_files = _extract_zip_json_files(file)
    try:
        return _import_archive_files(staged_files, mode=mode, username=current_user)
    finally:
        _cleanup_staged_files(staged_files)


class ArchiveReminderRequest(BaseModel):
    action: Literal["snooze", "dismiss"]


@app.post("/archive-reminder")
def archive_reminder(payload: ArchiveReminderRequest, current_user: str = Depends(get_current_user)):
    conn = get_connection(current_user)
    try:
        init_db(conn)
        return _with_meta(postpone_archive_reminder(conn, payload.action))
    finally:
        conn.close()


@app.get("/dashboard-summary")
def dashboard_summary(current_user: str = Depends(get_current_user)) -> Dict[str, Any]:
    """Get comprehensive dashboard summary with aggregated stats."""
    conn = get_connection(current_user)
    init_db(conn)
    try:
        overall = get_overall_stats(conn)
        profile = get_listening_profile_data(conn)
        date_range = get_date_range(conn)
        peak_month = get_peak_month(conn)
        unique_artists = get_unique_artist_count(conn)
        unique_tracks = get_unique_track_count(conn)
        trends_data = get_yearly_trend(conn)
        insights = []
        if trends_data and "insights" in trends_data:
            insights = trends_data.get("insights", [])[:3]
        if profile:
            primary = profile.get("primary_profile", "").replace("_", " ").title()
            if primary:
                insights.insert(0, f"{primary} is your dominant listening period")
        payload = {
            "totals": {
                "total_plays": overall.get("total_plays", 0),
                "total_minutes_exact": round(overall.get("total_minutes_exact", 0), 2),
                "total_hours": overall.get("total_hours", 0),
                "unique_artists": unique_artists,
                "unique_tracks": unique_tracks,
                "date_range": {
                    "start": date_range.get("start"),
                    "end": date_range.get("end"),
                },
            },
            "profile": {
                "primary": profile.get("primary_profile", "unknown"),
                "primary_pct": round(profile.get("primary_pct", 0), 1),
                "bucket_pct": profile.get("bucket_pct", {}),
                "peak_hour": profile.get("peak_hour"),
            },
            "peaks": {
                "peak_month": peak_month,
                "peak_year": trends_data.get("peak_year") if trends_data else None,
            },
            "trends": {
                "trend": trends_data.get("trend") if trends_data else "unknown",
                "segments": trends_data.get("trend_segments", {}) if trends_data else {},
            },
            "insights": insights[:5],
            # Rows whose timestamps cannot be placed in time are left untouched but are
            # excluded from time-based views; see `entrypoint.py repair-timestamps`.
            "data_quality": {"invalid_timestamp_rows": count_invalid_timestamp_rows(conn)},
            "duration_quality": duration_breakdown(conn),
            "duration_uncertainty": duration_uncertainty(conn),
            "spotify_sync": get_status(conn),
            "archive_status": archive_status(conn),
        }
        return _with_meta(payload)
    except Exception as e:
        logger.error("Internal error in /dashboard-summary: %s", e, exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")
    finally:
        conn.close()


@app.get("/dashboard-summary-filtered")
def dashboard_summary_filtered(current_user: str = Depends(get_current_user), start: Optional[str] = None, end: Optional[str] = None) -> Dict[str, Any]:
    """Get dashboard summary filtered by date range (YYYY-MM format)."""
    for label, value in (("start", start), ("end", end)):
        try:
            validate_month_param(value or None)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"{label} must be a valid YYYY-MM month") from exc
    start, end = start or None, end or None

    conn = get_connection(current_user)
    init_db(conn)
    try:
        overall = get_overall_stats_filtered(conn, start, end)
        monthly_data = get_monthly_stats_filtered(conn, start, end)
        hourly_data = get_hourly_stats_filtered(conn, start, end)
        yearly_data = get_yearly_stats_filtered(conn, start, end)
        top_artists_data = get_top_artists_filtered(conn, limit=25, start_month=start, end_month=end)
        top_tracks_data = get_top_tracks_filtered(conn, limit=25, start_month=start, end_month=end)
        profile = _build_profile_from_hourly_rows(hourly_data)
        unique_artists = get_unique_artist_count_filtered(conn, start, end)
        unique_tracks = get_unique_track_count_filtered(conn, start, end)
        date_range = get_date_range_filtered(conn, start, end)
        peak_month = get_peak_month_filtered(conn, start, end)
        peak_year = max(yearly_data, key=lambda row: row[2] or 0)[0] if yearly_data else None
        insights = []
        primary = profile.get("primary_profile", "unknown")
        if primary and primary != "unknown":
            insights.append(f"{primary.replace('_', ' ').title()} is your dominant listening period in this range")
        if peak_month:
            insights.append(f"{peak_month} is the strongest month in the selected range")
        summary_payload = {
            "totals": {
                "total_plays": overall.get("total_plays", 0),
                "total_minutes_exact": round(overall.get("total_minutes_exact", 0), 2),
                "total_hours": overall.get("total_hours", 0),
                "unique_artists": unique_artists,
                "unique_tracks": unique_tracks,
                "date_range": date_range,
            },
            "profile": {
                "primary": profile.get("primary_profile", "unknown"),
                "primary_pct": round(profile.get("primary_pct", 0), 1),
                "bucket_pct": profile.get("bucket_pct", {}),
                "peak_hour": profile.get("peak_hour"),
            },
            "peaks": {"peak_month": peak_month, "peak_year": peak_year},
            "duration_quality": duration_breakdown(conn, start, end),
            "duration_uncertainty": duration_uncertainty(conn, start, end),
            "spotify_sync": get_status(conn),
            "archive_status": archive_status(conn),
            "trends": {"trend": "filtered_range", "segments": {}},
            "insights": insights[:5],
        }
        payload = {
            "summary": summary_payload,
            "monthly": [
                {"month": month, "plays": plays, "minutes": int(minutes)}
                for month, plays, minutes in monthly_data
            ],
            "hourly": [
                {"hour": hour, "plays": plays, "minutes": int(minutes)}
                for hour, plays, minutes in hourly_data
            ],
            "yearly": [
                {"year": year, "plays": plays, "minutes": int(minutes)}
                for year, plays, minutes in yearly_data
            ],
            "top_artists": [
                {"name": artist, "minutes": int(minutes)}
                for artist, minutes in top_artists_data
            ],
            "top_tracks": [
                {"name": track, "artist": artist, "minutes": int(minutes)}
                for track, artist, minutes in top_tracks_data
            ],
        }
        return _with_meta(payload)
    except Exception as e:
        logger.error("Internal error in /dashboard-summary-filtered: %s", e, exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")
    finally:
        conn.close()


@app.get("/dashboard", include_in_schema=False)
def dashboard_page(user: Optional[str] = Depends(session_user)):
    if not user:
        return RedirectResponse("/login", status_code=302)
    dashboard_file = FRONTEND_DIR / "dashboard.html"
    if not dashboard_file.exists():
        raise HTTPException(status_code=500, detail="Dashboard assets are missing")
    return FileResponse(dashboard_file)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
