"""All new-world pages and APIs live below /beta."""

from __future__ import annotations

import json
import os
import secrets
from pathlib import Path
from typing import Any
from uuid import UUID

from flask import Blueprint, abort, jsonify, make_response, redirect, render_template, request, url_for
from requests import RequestException

from . import auth, demo, market, reports, tracker
from .api import V1ApiError, V1Client, segment


beta_bp = Blueprint("beta_v1", __name__, url_prefix="/beta", template_folder="templates")
OAUTH_SETUP_MESSAGE = "BuzzerBeater sign-in is unavailable on this deployment. Ask the Nika site owner to check the sign-in settings."


def _publication_enabled() -> bool:
    return os.environ.get("BB_V1_EXCEPTION_APPROVED") == "true"


def _tracker_archive() -> tuple[Path, list[int]]:
    published_seasons = tracker.production_seasons()
    if published_seasons:
        return tracker.PRODUCTION_TRACKER_ROOT, published_seasons
    demo_root = demo.DEMO_ROOT / "u21-tracker"
    return demo_root, tracker.seasons_available(demo_root)


def _market_path() -> Path:
    return market.MARKET_PATH if _publication_enabled() and market.MARKET_PATH.exists() else demo.DEMO_ROOT / "market" / "players.json"


def _connection(required: set[str] | None = None) -> tuple[V1Client | None, dict[str, Any] | None, str]:
    try:
        pair = auth.current_session()
    except Exception:
        return None, None, "BuzzerBeater sign-in is temporarily unavailable."
    if not pair:
        return None, None, "Sign in with BuzzerBeater on the new-site home page to use this feature."
    client, record = pair
    granted = set(record.get("scopes", []))
    if required and not required <= granted:
        return None, record, "Connect the required BuzzerBeater access from the new-site home page."
    return client, record, ""


def _api_error(exc: Exception) -> tuple[str, int]:
    if isinstance(exc, V1ApiError):
        if exc.status == 429 and exc.reset_at:
            return f"API limit reached. Try again after the reset at Unix time {exc.reset_at}.", 429
        return str(exc), exc.status if 400 <= exc.status < 600 else 502
    return str(exc), 400


@beta_bp.get("/")
def home():
    return _home_response()


def _home_response(error: str = ""):
    _, record, _ = _connection()
    login_csrf = secrets.token_urlsafe(32)
    response = make_response(render_template("beta/home.html", connected=record is not None, me=(record or {}).get("me", {}), csrf=(record or {}).get("csrf", ""), configured=auth.configured(), token_signin_available=auth.token_signin_available(), login_csrf=login_csrf, error=error, oauth_setup_message=OAUTH_SETUP_MESSAGE))
    response.set_cookie("bb_beta_login_csrf", login_csrf, max_age=600, path="/beta", httponly=True, secure=auth.cookie_secure(), samesite="Strict")
    return response


@beta_bp.post("/token/sign-in")
def token_sign_in():
    cookie_csrf = request.cookies.get("bb_beta_login_csrf", "")
    form_csrf = request.form.get("login_csrf", "")
    if not cookie_csrf or not secrets.compare_digest(cookie_csrf, form_csrf):
        abort(403)
    try:
        old_sid = auth.sid_from_request()
        sid, _ = auth.sign_in_with_token(request.form.get("api_token", ""))
    except (RuntimeError, ValueError, V1ApiError) as exc:
        message = "BuzzerBeater rejected this API token." if isinstance(exc, V1ApiError) and exc.status in {401, 403} else str(exc)
        return _home_response(message), 400
    response = make_response(redirect(url_for("beta_v1.home")))
    if old_sid and old_sid != sid:
        auth.delete_session(old_sid)
    response.set_cookie("bb_beta_sid", sid, max_age=86400, path="/beta", httponly=True, secure=auth.cookie_secure(), samesite="Lax")
    response.delete_cookie("bb_beta_login_csrf", path="/beta")
    return response


@beta_bp.after_request
def no_store_beta(response):
    response.headers["Cache-Control"] = "no-store"
    return response


def _oauth_problem(title, message, status, *, retry_feature=None, clear_state=False):
    response = make_response(render_template("beta/message.html", title=title, message=message,
                                             retry_feature=retry_feature, oauth_problem=True), status)
    response.headers["Referrer-Policy"] = "no-referrer"
    if clear_state:
        response.delete_cookie("bb_beta_oauth_state", path="/beta")
    return response


@beta_bp.get("/oauth/start")
def oauth_start():
    feature = request.args.get("feature", "public")
    if feature not in auth.FEATURE_SCOPES:
        return _oauth_problem("Sign-in unavailable", "This sign-in option is unavailable.", 400)
    if not auth.configured():
        return _oauth_problem("Sign-in unavailable", OAUTH_SETUP_MESSAGE, 503)
    from redis.exceptions import RedisError
    try:
        url, state = auth.start_authorization(feature)
    except (RedisError, ValueError):
        return _oauth_problem("Sign-in temporarily unavailable", "Nika could not start sign-in. Try again shortly.",
                              503, retry_feature=feature)
    response = make_response(redirect(url))
    response.set_cookie("bb_beta_oauth_state", state, max_age=600, path="/beta", httponly=True, secure=auth.cookie_secure(), samesite="Lax")
    return response


@beta_bp.get("/oauth/callback")
def oauth_callback():
    if not auth.configured():
        return _oauth_problem("Sign-in unavailable", OAUTH_SETUP_MESSAGE, 503)
    state = request.args.get("state", "")
    if not state or state != request.cookies.get("bb_beta_oauth_state"):
        return _oauth_problem("Sign-in attempt expired", "Start a new sign-in in this browser.",
                              400, retry_feature="public")
    from redis.exceptions import RedisError
    try:
        pending = auth.take_authorization(state)
    except (RedisError, ValueError):
        return _oauth_problem("Sign-in temporarily unavailable", "Nika could not resume sign-in. Try again shortly.",
                              503, retry_feature="public", clear_state=True)
    if not pending:
        return _oauth_problem("Sign-in attempt expired", "Start a new sign-in in this browser.",
                              400, retry_feature="public", clear_state=True)
    feature = pending["feature"]
    if request.args.get("error"):
        return _oauth_problem("Sign-in cancelled", "BuzzerBeater did not grant access.",
                              403, retry_feature=feature, clear_state=True)
    code = request.args.get("code", "")
    if not code:
        return _oauth_problem("Sign-in failed", "BuzzerBeater returned an incomplete sign-in response.",
                              400, retry_feature=feature, clear_state=True)
    try:
        old_sid = auth.sid_from_request()
        sid = auth.exchange_code(code, pending)
    except (RedisError, RequestException):
        return _oauth_problem("Sign-in temporarily unavailable", "Nika could not complete sign-in. Try again shortly.",
                              503, retry_feature=feature, clear_state=True)
    except (ValueError, V1ApiError):
        return _oauth_problem("Sign-in failed", "BuzzerBeater could not complete sign-in.",
                              400, retry_feature=feature, clear_state=True)
    target = {"market": "beta_v1.market_page", "training": "beta_v1.training_page"}.get(feature, "beta_v1.home")
    response = make_response(redirect(url_for(target)))
    if old_sid and old_sid != sid:
        auth.delete_session(old_sid)
    response.set_cookie("bb_beta_sid", sid, max_age=90 * 86400, path="/beta", httponly=True, secure=auth.cookie_secure(), samesite="Lax")
    response.delete_cookie("bb_beta_oauth_state", path="/beta")
    return response


@beta_bp.post("/oauth/logout")
def oauth_logout():
    _, record, _ = _connection()
    if record:
        if request.form.get("csrf") != record.get("csrf"):
            abort(403)
        auth.revoke(record)
    response = make_response(redirect(url_for("beta_v1.home")))
    response.delete_cookie("bb_beta_sid", path="/beta")
    return response


@beta_bp.get("/u21-tracker")
def tracker_page():
    root, seasons = _tracker_archive()
    latest_season = seasons[0] if seasons else 0
    try:
        season = int(request.args.get("season", latest_season))
    except ValueError:
        season = latest_season
    if season not in seasons:
        season = latest_season
    meta = tracker.read_archive(root / f"s{season}" / "meta.json") if season else None
    country_ids = [item["countryId"] for item in (meta or {}).get("countries", [])]
    country_id = request.args.get("countryId")
    if country_id not in country_ids:
        country_id = "IL" if "IL" in country_ids else next(iter(country_ids), None)
    compare_id = request.args.get("compareCountryId")
    if compare_id not in country_ids or compare_id == country_id:
        compare_id = None
    selected = [item for item in (country_id, compare_id) if item]
    squads = tracker.squad_series(season, selected, root=root, meta=meta) if selected else []
    roster_rows = [
        sorted(squad["players"], key=lambda player: (
            player["points"][-1]["dmi"] is not None, player["points"][-1]["dmi"],
        ), reverse=True)
        for squad in squads
    ]
    return render_template(
        "beta/tracker.html", seasons=seasons, season=season, meta=meta,
        country_id=country_id, compare_id=compare_id, squads=squads, roster_rows=roster_rows,
    )


@beta_bp.get("/api/u21-tracker")
def tracker_api():
    root, seasons = _tracker_archive()
    try:
        season = int(request.args.get("season", ""))
    except ValueError:
        return jsonify({"error": "Season must be a number."}), 400
    meta = tracker.read_archive(root / f"s{season}" / "meta.json") if season in seasons else None
    if not meta:
        return jsonify({"error": "No U21 snapshot for that season."}), 404
    country_id = request.args.get("countryId")
    return jsonify(tracker.series(season, country_id, root=root, meta=meta) if country_id else meta)


@beta_bp.route("/match", methods=["GET", "POST"])
@beta_bp.route("/multi-match", methods=["GET", "POST"])
def multi_match_page():
    client, record, connection_message = _connection({"Public"})
    report = None
    error = ""
    team_choices = []
    fields = {key: request.form.get(key, "") for key in ("source_mode", "match_ids", "team_id", "schedule_team_id", "season", "count", "national_country_id", "national_other_code", "national_kind", "result_filter", "offense", "defense", "location", "match_type", "include_shooting", "include_events")}
    # Preserve older report links/forms, while making the new source choice explicit.
    fields["source_mode"] = fields["source_mode"] or ("national" if fields["national_other_code"] or fields["national_country_id"] else "club" if fields["schedule_team_id"] else "matches")
    national_choices = (tracker._read(tracker.TRACKER_ROOT / "team-map.json") or {}).get("teams", [])
    if client and not national_choices:
        try:
            national_choices = [{"countryId": row["id"], "name": row.get("name") or row["id"]}
                                for row in client.get("/countries").get("countries", [])]
        except V1ApiError:
            pass
    if request.method == "POST":
        if not client:
            error = connection_message
        else:
            try:
                source_mode = fields["source_mode"]
                if source_mode not in {"matches", "club", "national"}:
                    raise ValueError("Choose match IDs, a club schedule, or a national team.")
                season = int(fields["season"]) if source_mode != "matches" and fields["season"].strip() else None
                selected_team = fields["team_id"].strip()
                country_code = fields["national_other_code"].strip().upper() or fields["national_country_id"].strip()
                if source_mode == "national":
                    if not country_code:
                        raise ValueError("Choose a country or enter its country code.")
                    desired_kind = fields["national_kind"] or "JuniorNationalTeam"
                    if desired_kind not in {"JuniorNationalTeam", "SeniorNationalTeam"}:
                        raise ValueError("Choose a valid national-team level.")
                    national_teams = client.get(f"/countries/{segment(country_code)}/national-teams").get("teams", [])
                    national = next((item for item in national_teams if item.get("kind") == desired_kind), None)
                    if not national:
                        raise ValueError("No national team of that level was found for this country code.")
                    source_team = str(national["id"])
                    ids = reports.schedule_ids(client, source_team, season, int(fields["count"] or "10"))
                    selected_team = selected_team or source_team
                elif source_mode == "club":
                    if not fields["schedule_team_id"].strip():
                        raise ValueError("Enter a club team ID to load its schedule.")
                    source_team = fields["schedule_team_id"].strip()
                    ids = reports.schedule_ids(client, source_team, season, int(fields["count"] or "10"))
                    selected_team = selected_team or source_team
                else:
                    ids = reports.parse_ids(fields["match_ids"])
                options = {key: fields[key].strip() for key in ("result_filter", "offense", "defense", "location", "match_type") if fields[key].strip()}
                if fields["include_shooting"] == "no":
                    options["include_shooting"] = False
                if fields["include_events"] == "no":
                    options["include_events"] = False
                report = reports.build_report(client, ids, selected_team, **options)
            except reports.TeamSelectionRequired as exc:
                team_choices = exc.choices
                error = str(exc)
            except Exception as exc:
                error, _ = _api_error(exc)
    if report is not None:
        from .multi_view import render_report
        return render_report(report, fields, (record or {}).get("me", {}).get("username", ""))
    return render_template("beta/multi.html", report=report, team_choices=team_choices, error=error, fields=fields, national_choices=national_choices, connected=client is not None, connection_message=connection_message)


@beta_bp.route("/national-training", methods=["GET", "POST"])
def training_page():
    client, record, connection_message = _connection({"Public"})
    data = None
    error = ""
    teams = (record or {}).get("me", {}).get("teams", [])
    team_id = request.values.get("team_id", "")
    needed_feature = "training"
    if client and team_id:
        team = next((item for item in teams if item.get("id") == team_id), None)
        if not team:
            error = "Choose a team you manage from the list."
        else:
            try:
                if team["kind"] in {"JuniorNationalTeam", "SeniorNationalTeam"}:
                    needed_feature = "national"
                    if "National" not in record.get("scopes", []):
                        error = "Allow National access to view the squad's private training history."
                    else:
                        data = {"team": team, "roster": client.get(f"/national-teams/{segment(team_id)}/roster"), "history": client.get(f"/national-teams/{segment(team_id)}/training/history", {"limit": 30})}
                elif team["kind"] == "ManagedTeam":
                    if "Team" not in record.get("scopes", []):
                        error = "Allow Team access to view your club's training history."
                    else:
                        data = {"team": team, "roster": client.get(f"/teams/{segment(team_id)}/roster"), "history": client.get(f"/teams/{segment(team_id)}/training/history", {"limit": 30})}
                else:
                    error = "This team type has no training endpoint."
            except Exception as exc:
                error, _ = _api_error(exc)
    return render_template("beta/training.html", data=data, error=error, teams=teams, team_id=team_id, needed_feature=needed_feature, connected=client is not None, connection_message=connection_message)


@beta_bp.route("/market", methods=["GET", "POST"])
def market_page():
    client, record, connection_message = _connection({"Public", "Market"})
    error = ""
    listings: list[dict[str, Any]] = []
    if client and request.method == "POST":
        try:
            params: dict[str, Any] = {"orderBy": "Salary", "sort": "Desc", "offset": 0, "limit": 30}
            if request.form.get("min_salary", "").strip():
                params["minSalary"] = max(0, int(request.form["min_salary"]))
            listings = client.get("/market/players", params).get("players", [])
        except Exception as exc:
            error, _ = _api_error(exc)
    archive = market._read(_market_path()) or {}
    records = sorted((archive.get("players") or {}).values(), key=lambda row: -(row.get("salary") or 0))
    return render_template("beta/market.html", listings=listings, archive=records[:100], archive_count=len(records), archive_enabled=_publication_enabled(), archive_demo=bool(archive.get("demo")), error=error, connected=client is not None, connection_message=connection_message)


@beta_bp.get("/market/<player_id>")
def market_auction(player_id: str):
    client, _, connection_message = _connection({"Public", "Market"})
    if not client:
        return render_template("beta/message.html", title="Connect Market", message=connection_message, feature="market"), 403
    try:
        UUID(player_id)
        auction = client.get(f"/market/players/{segment(player_id)}/auction")
    except Exception as exc:
        message, status = _api_error(exc)
        return render_template("beta/message.html", title="Auction unavailable", message=message), status
    return render_template("beta/auction.html", auction=auction)


@beta_bp.get("/api/market/archive")
def market_archive_api():
    archive = market._read(_market_path())
    if not archive:
        return jsonify({"error": "No beta market archive yet."}), 404
    return jsonify(archive)


@beta_bp.get("/market/archive/<player_id>")
def market_archive_player(player_id: str):
    try:
        UUID(player_id)
    except ValueError:
        abort(404)
    archive = market._read(_market_path()) or {}
    player = (archive.get("players") or {}).get(player_id)
    if not player:
        abort(404)
    return render_template("beta/archive_player.html", player=player, demo=bool(archive.get("demo")))


@beta_bp.post("/export-multi")
def export_multi():
    """Export the report supplied by the browser; no extra API reads or storage."""
    import io
    import zipfile
    from flask import send_file
    # Share the legacy serialization and spreadsheet-formula escaping rules.
    from web_tool import combined_csv_rows, csv_bytes, indexed_csv_rows

    if request.content_length is None or request.content_length > 12 * 1024 * 1024:
        return jsonify({"error": "Export payload is missing or too large."}), 413
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "A JSON export request is required."}), 400
    report = payload.get("report")
    if not isinstance(report, dict) or report.get("world") != "v1" or not isinstance(report.get("matches"), list):
        return jsonify({"error": "A new-site report is required."}), 400
    export_format = payload.get("format")
    if export_format == "json":
        content = json.dumps(report, ensure_ascii=False, indent=2).encode("utf-8")
        filename, mimetype = "nika-multi-report.json", "application/json"
    elif export_format == "csv_combined":
        content = csv_bytes(combined_csv_rows(report), ["section", "record_index", "record_label", "field", "value"])
        filename, mimetype = "nika-multi-combined.csv", "text/csv; charset=utf-8"
    elif export_format == "csv_zip":
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
            for key in ("matches", "players", "positionMinutes", "matchups", "events", "shotLog"):
                archive.writestr(key + ".csv", csv_bytes(indexed_csv_rows(report.get(key))))
            archive.writestr("report_all_fields.csv", csv_bytes(combined_csv_rows(report)))
        content = output.getvalue()
        filename, mimetype = "nika-multi-csv.zip", "application/zip"
    else:
        return jsonify({"error": "Choose json, csv_zip or csv_combined."}), 400
    return send_file(io.BytesIO(content), mimetype=mimetype, as_attachment=True, download_name=filename)
