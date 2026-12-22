from fastapi import APIRouter, HTTPException, Depends, Query, BackgroundTasks
from typing import List, Optional, Dict, Any
from sqlalchemy.orm import Session
from pydantic import BaseModel
from app.api.deps import get_db, get_current_active_user
from app.core.rate_limit import rate_limit
from app.models.user import User
from app.services.yahoo_service import yahoo_service
from app.services.yahoo_tokens import get_valid_yahoo_token
from app.services.sleeper_service import sleeper_service
from app.services.espn_service_enhanced import espn_service_enhanced
from app.services.league_management_service import LeagueManagementService
from app.services.snapshot_cache import serve_swr
from app.services.league_snapshots import SnapshotBuildError
from app.schemas.user import UserLeagueCreate, UserLeagueResponse
from app.services.user_service import UserService
from app.core.config import settings
from datetime import datetime, timedelta, timezone

router = APIRouter()

# Yahoo rejects plain http:// redirect URIs outright (no localhost
# exception) -- see settings.YAHOO_REDIRECT_URI's docstring in config.py.
# Both the auth-url and connect steps must send the identical value.
YAHOO_REDIRECT_URI = settings.YAHOO_REDIRECT_URI or "http://localhost:3001/yahoo/callback"


@router.get("/yahoo/auth-url")
async def get_yahoo_auth_url():
    """Get Yahoo OAuth authorization URL"""
    # Check if Yahoo credentials are configured
    if not yahoo_service.credentials_configured:
        raise HTTPException(
            status_code=400,
            detail="Yahoo API credentials not configured. Please set YAHOO_CLIENT_ID and YAHOO_CLIENT_SECRET in your .env file."
        )
    
    redirect_uri = YAHOO_REDIRECT_URI

    auth_url = (
        f"https://api.login.yahoo.com/oauth2/request_auth"
        f"?client_id={yahoo_service.client_id}"
        f"&redirect_uri={redirect_uri}"
        f"&response_type=code"
        # This app's Yahoo console registration grants "Fantasy Sports -
        # Read/Write" (fspt-w), not Read-only (fspt-r) -- requesting a
        # narrower scope than what's actually provisioned for the client_id
        # got rejected live with error=invalid_scope. Request what's
        # actually granted.
        f"&scope=fspt-w"
    )
    
    return {
        "auth_url": auth_url,
        "redirect_uri": redirect_uri
    }


class YahooConnectRequest(BaseModel):
    authorization_code: str
    redirect_uri: str = YAHOO_REDIRECT_URI

@router.post("/yahoo/connect")
async def connect_yahoo_league(
    request: YahooConnectRequest,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    """Connect to Yahoo Fantasy Sports.

    Real flow:
    1. Exchange the real OAuth authorization_code (from the Yahoo consent
       screen, relayed through YahooCallbackPage's postMessage) for a real
       access/refresh token pair via yahoo_service.authenticate().
    2. Use that access token to fetch this user's real Yahoo leagues via
       yahoo_service.get_user_leagues() -- no token is ever stored on the
       yahoo_service singleton; it's threaded through explicitly.
    3. Persist a UserLeague row per Yahoo league, scoped to current_user,
       carrying the access token, refresh token, and expiry -- mirroring
       exactly how POST /espn/connect persists espn_swid/espn_s2 on
       current_user's own UserLeague rows instead of shared/global state.
    """
    if not yahoo_service.credentials_configured:
        raise HTTPException(
            status_code=400,
            detail="Yahoo API credentials not configured. Please set YAHOO_CLIENT_ID and YAHOO_CLIENT_SECRET in your .env file."
        )

    try:
        token_result = await yahoo_service.authenticate(
            request.authorization_code, request.redirect_uri
        )

        if "error" in token_result:
            raise HTTPException(status_code=400, detail=token_result["error"])

        access_token = token_result.get("access_token")
        refresh_token = token_result.get("refresh_token")
        expires_in = token_result.get("expires_in")

        if not access_token:
            raise HTTPException(
                status_code=400,
                detail="Yahoo did not return an access token"
            )

        expires_at = None
        if expires_in is not None:
            try:
                # yahoo_token_expires_at is DateTime(timezone=True); write a
                # timezone-aware value explicitly rather than relying on
                # Postgres to correctly round-trip a naive one -- reads
                # always come back aware, so writing naive here is what
                # made the comparisons in league_management_service.py /
                # league_snapshots.py raise "can't compare offset-naive
                # and offset-aware datetimes".
                expires_at = datetime.now(timezone.utc) + timedelta(seconds=int(expires_in))
            except (TypeError, ValueError):
                expires_at = None

        # Fetch this user's real Yahoo fantasy football leagues for the
        # current season using the freshly-issued access token.
        season = datetime.utcnow().year
        yahoo_leagues = await yahoo_service.get_user_leagues(access_token, season=season)

        if (
            isinstance(yahoo_leagues, list)
            and len(yahoo_leagues) > 0
            and isinstance(yahoo_leagues[0], dict)
            and "error" in yahoo_leagues[0]
        ):
            raise HTTPException(status_code=400, detail=yahoo_leagues[0]["error"])

        user_service = UserService(db)
        connected_leagues = []

        # Real "which team is mine, per league" -- one call for every
        # league at once, keyed by Yahoo's own `is_owned_by_current_login`
        # flag rather than any guid-matching (Yahoo masks manager guids as
        # the literal string "--hidden--" for everyone, including the
        # requester's own -- confirmed live, so that approach never
        # actually works). Best-effort: a failure here just leaves every
        # league's team_id unset, same as before this existed -- never
        # blocks the connect itself.
        my_teams_by_league: Dict[str, str] = {}
        my_teams = await yahoo_service.get_current_user_teams(access_token, season=season)
        if isinstance(my_teams, list) and my_teams and not (
            isinstance(my_teams[0], dict) and "error" in my_teams[0]
        ):
            for t in my_teams:
                if t.get("league_key") and t.get("team_id"):
                    my_teams_by_league[t["league_key"]] = t["team_id"]

        for yl in yahoo_leagues:
            league_key = yl.get("league_key")
            league_id = yl.get("league_id")
            if not league_id:
                continue

            team_id = my_teams_by_league.get(league_key) if league_key else None

            user_league = user_service.add_user_league(
                user_id=current_user.id,
                platform="yahoo",
                league_id=str(league_id),
                league_data={
                    "league_key": league_key,
                    "league_name": yl.get("name") or f"Yahoo League {league_id}",
                    "season": season,
                    "scoring_format": yl.get("scoring_type") or "PPR",
                    "league_size": yl.get("num_teams"),
                    "yahoo_access_token": access_token,
                    "yahoo_refresh_token": refresh_token,
                    "yahoo_token_expires_at": expires_at,
                    "team_id": team_id,
                }
            )

            if user_league is None:
                continue

            connected_leagues.append({
                "id": user_league.id,
                "league_name": user_league.league_name,
                "league_key": user_league.league_key,
                "platform": "YAHOO",
                "league_size": user_league.league_size,
                "scoring_format": user_league.scoring_format,
                "team_id": user_league.team_id,
            })

        return {
            "success": True,
            "leagues_connected": len(connected_leagues),
            "leagues": connected_leagues
        }

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to connect Yahoo account: {str(e)}")


class ESPNConnectRequest(BaseModel):
    league_id: str
    # season is optional; endpoint will default to the current year when not provided
    season: Optional[int] = None
    swid: Optional[str] = None
    espn_s2: Optional[str] = None
    # Which team in the league is the user's own. Optional so existing
    # callers/tests that don't know it yet still work, but the frontend
    # should always send this after letting the user pick from
    # POST /espn/teams -- leaving it null blocks every feature (roster
    # analysis, matchups) that needs to know "your" team.
    team_id: Optional[str] = None

class ESPNLookupRequest(BaseModel):
    """A look at an ESPN league before connecting it. A POST body, not query
    parameters: espn_s2 is a session cookie and URLs end up in access logs."""
    league_id: str
    season: Optional[int] = None
    swid: Optional[str] = None
    espn_s2: Optional[str] = None


_espn_lookup_limit = Depends(rate_limit("espn-lookup", 30, 300))


@router.post("/espn/teams", dependencies=[_espn_lookup_limit])
async def get_espn_teams(
    request: ESPNLookupRequest,
    current_user: User = Depends(get_current_active_user),
):
    """List the teams in an ESPN league, so the user connecting can pick which one is theirs."""
    try:
        # Default season to current year when not explicitly provided
        teams = await espn_service_enhanced.get_league_teams(
            league_id=request.league_id,
            season=request.season or datetime.utcnow().year,
            swid=request.swid,
            espn_s2=request.espn_s2
        )

        if teams and isinstance(teams, list) and "error" in teams[0]:
            raise HTTPException(status_code=400, detail=teams[0]["error"])

        return {
            "teams": [
                {
                    "team_id": str(t["team_id"]),
                    "team_name": t.get("team_name"),
                    "owner": t.get("owner"),
                }
                for t in teams
            ]
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to load ESPN league teams: {str(e)}")


@router.post("/espn/connect")
async def connect_espn_league(
    request: ESPNConnectRequest,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    """Connect to ESPN Fantasy Football league"""
    try:
        # Use current year when the request did not include a season
        season_to_use = request.season or datetime.utcnow().year

        # Test connection and get league info
        connection_result = await espn_service_enhanced.connect_league(
            league_id=request.league_id,
            season=season_to_use,
            swid=request.swid,
            espn_s2=request.espn_s2
        )

        if not connection_result.get("connected", False):
            raise HTTPException(
                status_code=400,
                detail=connection_result.get("error", "Failed to connect to ESPN league")
            )

        league_info = connection_result["league_info"]

        # Persist the connection against this user, not a shared file on disk --
        # every account used to see whichever league was last written here.
        user_service = UserService(db)
        user_league = user_service.add_user_league(
            user_id=current_user.id,
            platform="espn",
            league_id=request.league_id,
            league_data={
                "league_name": league_info.get("league_name", f"ESPN League {request.league_id}"),
                "season": season_to_use,
                "league_size": league_info.get("team_count", 10),
                "scoring_format": league_info.get("scoring_type", "PPR"),
                "espn_swid": request.swid,
                "espn_s2": request.espn_s2,
                "team_id": request.team_id,
            }
        )

        # Return connection info
        return {
            "success": True,
            "connected": True,
            "access_level": connection_result.get("access_level", "public"),
            "league": {
                "id": user_league.id,
                "league_name": league_info.get("league_name", f"ESPN League {request.league_id}"),
                "league_key": str(request.league_id),
                "platform": "ESPN",
                "league_size": league_info.get("team_count", 10),
                "scoring_format": league_info.get("scoring_type", "PPR"),
                "current_week": league_info.get("current_week", 1),
                "team_count": league_info.get("team_count", 10),
                "team_id": user_league.team_id,
            },
            "league_info": league_info
        }

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to connect ESPN league: {str(e)}")


@router.post("/espn/test-connection", dependencies=[_espn_lookup_limit])
async def test_espn_connection(
    request: ESPNLookupRequest,
    current_user: User = Depends(get_current_active_user),
):
    """Test ESPN league connection without storing"""
    try:
        connection_result = await espn_service_enhanced.connect_league(
            league_id=request.league_id,
            season=request.season or datetime.utcnow().year,
            swid=request.swid,
            espn_s2=request.espn_s2
        )

        return connection_result

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to test ESPN connection: {str(e)}")


@router.get("/sleeper/teams")
async def get_sleeper_teams(
    league_id: str = Query(..., description="Sleeper league ID"),
    username: Optional[str] = Query(None, description="Sleeper username, to auto-suggest which team is yours")
):
    """List the rosters/teams in a Sleeper league, for picking which one is yours.

    Sleeper's API is public and needs no auth -- unlike ESPN/Yahoo there's no
    connect step to test credentials against, so this doubles as the
    "does this league exist" check before persisting anything.
    """
    try:
        league_info = await sleeper_service.get_league_info(league_id)
        if "error" in league_info or not league_info.get("league_id"):
            raise HTTPException(
                status_code=400,
                detail=league_info.get("error", f"Sleeper league {league_id} not found")
            )

        teams = await sleeper_service.get_league_teams(league_id)
        if teams and isinstance(teams, list) and "error" in teams[0]:
            raise HTTPException(status_code=400, detail=teams[0]["error"])

        suggested_team_id = None
        if username:
            user_info = await sleeper_service.get_user_by_username(username)
            if "error" not in user_info and user_info.get("user_id"):
                for team in teams:
                    if team.get("owner_id") == user_info["user_id"]:
                        suggested_team_id = team["team_id"]
                        break

        return {
            "league_name": league_info.get("name", f"Sleeper League {league_id}"),
            "season": league_info.get("season"),
            "teams": teams,
            "suggested_team_id": suggested_team_id,
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to load Sleeper league teams: {str(e)}")


class SleeperConnectRequest(BaseModel):
    league_id: str
    username: Optional[str] = None
    # Roster/team ID within the league that belongs to the user, normally
    # picked from GET /sleeper/teams. If omitted but username is provided,
    # we try to resolve it server-side from the username.
    team_id: Optional[str] = None


@router.post("/sleeper/connect")
async def connect_sleeper_league(
    request: SleeperConnectRequest,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    """Connect to a Sleeper Fantasy Football league.

    Sleeper's API is public (no OAuth/cookies), so this just validates the
    league exists and persists it against the current user -- following the
    same per-user UserLeague pattern as ESPN/Yahoo rather than any shared
    state.
    """
    try:
        league_info = await sleeper_service.get_league_info(request.league_id)
        if "error" in league_info or not league_info.get("league_id"):
            raise HTTPException(
                status_code=400,
                detail=league_info.get("error", f"Sleeper league {request.league_id} not found")
            )

        team_id = request.team_id

        # No team explicitly chosen but we have a username -- try to resolve
        # which roster is theirs so team_id isn't left null (the same gap
        # that used to block ESPN's roster/matchup analysis).
        if not team_id and request.username:
            user_info = await sleeper_service.get_user_by_username(request.username)
            if "error" not in user_info and user_info.get("user_id"):
                rosters = await sleeper_service.get_league_rosters(request.league_id)
                for roster in rosters:
                    if isinstance(roster, dict) and roster.get("owner_id") == user_info["user_id"]:
                        team_id = str(roster.get("roster_id"))
                        break

        scoring_settings = league_info.get("scoring_settings") or {}
        scoring_format = "PPR" if scoring_settings.get("rec") else "Standard"

        user_service = UserService(db)
        user_league = user_service.add_user_league(
            user_id=current_user.id,
            platform="sleeper",
            league_id=request.league_id,
            league_data={
                "league_name": league_info.get("name", f"Sleeper League {request.league_id}"),
                "season": int(league_info.get("season") or datetime.now().year),
                "league_size": league_info.get("total_rosters", 10),
                "scoring_format": scoring_format,
                "team_id": team_id,
            }
        )

        return {
            "success": True,
            "connected": True,
            "league": {
                "id": user_league.id,
                "league_name": user_league.league_name,
                "league_key": request.league_id,
                "platform": "SLEEPER",
                "league_size": user_league.league_size,
                "scoring_format": user_league.scoring_format,
                "team_id": user_league.team_id,
            }
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to connect Sleeper league: {str(e)}")


@router.get("/")
async def get_user_leagues(
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    """Get all leagues connected to the current user"""
    user_service = UserService(db)
    leagues = user_service.get_user_leagues(current_user.id)
    return [
        {
            "id": league.id,
            "league_name": league.league_name,
            "league_key": league.league_key,
            "platform": league.platform.value.upper(),
            "scoring_format": league.scoring_format,
            "league_size": league.league_size,
            "season": league.season,
            "is_active": league.is_active,
            "team_id": league.team_id,
            "user_id": league.user_id,
            "is_commissioner": league.is_commissioner,
            "added_at": league.added_at.isoformat() if league.added_at else None,
        }
        for league in leagues
    ]


@router.get("/{league_id}/waiver-position")
async def get_waiver_position(
    league_id: int,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    """Where this user actually stands to win a waiver claim right now --
    FAAB balance or rolling priority rank, whichever this league's real
    settings say it runs on. ESPN and Yahoo (rolling-priority leagues
    only -- FAAB isn't confirmed real for Yahoo yet, see
    yahoo_service.get_waiver_position) today; Sleeper gets an honest
    not-yet-implemented message rather than a fabricated number.
    """
    try:
        user_service = UserService(db)
        user_league = user_service.get_user_league(current_user.id, league_id)
        if not user_league:
            raise HTTPException(status_code=404, detail="League not found")

        platform = user_league.platform.value.upper()
        if platform not in ("ESPN", "YAHOO"):
            return {
                "supported": False,
                "detail": f"Waiver position isn't available for {platform} leagues yet.",
            }
        if not user_league.team_id:
            return {
                "supported": False,
                "detail": "Your team isn't identified for this league yet. Set it via PUT /leagues/{league_id}/settings.",
            }

        if platform == "YAHOO":
            yahoo_token = await get_valid_yahoo_token(user_league)
            if not yahoo_token:
                return {
                    "supported": False,
                    "detail": "Your Yahoo connection is missing or has expired. Please reconnect your Yahoo account.",
                }
            position = await yahoo_service.get_waiver_position(
                yahoo_token, user_league.league_key, user_league.team_id
            )
        else:
            position = await espn_service_enhanced.get_waiver_position(
                league_id=user_league.league_id,
                team_id=user_league.team_id,
                season=user_league.season,
                swid=user_league.espn_swid,
                espn_s2=user_league.espn_s2,
            )
        if "error" in position:
            raise HTTPException(status_code=400, detail=position["error"])

        return {"supported": True, **position}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to get waiver position: {str(e)}")


@router.get("/{league_id}/position-pressure")
async def get_position_pressure(
    league_id: int,
    background_tasks: BackgroundTasks,
    refresh: bool = Query(False, description="Force a live fetch, bypassing the cached snapshot"),
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    """How thin the OTHER teams in this league are at each skill position,
    from their own real rosters -- a real per-league proxy for how
    contested a waiver claim is likely to be, independent of global
    Sleeper trending-add demand. See app/services/league_competition.py.
    """
    try:
        user_service = UserService(db)
        user_league = user_service.get_user_league(current_user.id, league_id)
        if not user_league:
            raise HTTPException(status_code=404, detail="League not found")

        return await serve_swr(
            db, user_league, "position_pressure", background_tasks=background_tasks, force=refresh
        )
    except HTTPException:
        raise
    except SnapshotBuildError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to get position pressure: {str(e)}")


@router.get("/{league_id}/matchup-history")
async def get_matchup_history(
    league_id: int,
    background_tasks: BackgroundTasks,
    refresh: bool = Query(False, description="Force a live fetch, bypassing the cached snapshot"),
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    """This team's real result every week of the season so far -- the
    season schedule/history view. Distinct from /this-week (the live box
    score for the CURRENT week only). ESPN and Yahoo.
    """
    try:
        user_service = UserService(db)
        user_league = user_service.get_user_league(current_user.id, league_id)
        if not user_league:
            raise HTTPException(status_code=404, detail="League not found")

        return await serve_swr(
            db, user_league, "matchup_history", background_tasks=background_tasks, force=refresh
        )
    except HTTPException:
        raise
    except SnapshotBuildError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to get matchup history: {str(e)}")


@router.get("/{league_id}/standings")
async def get_league_standings(
    league_id: int,
    background_tasks: BackgroundTasks,
    refresh: bool = Query(False, description="Force a live fetch, bypassing the cached snapshot"),
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    """Get real standings for the current user's own connected league.

    This used to have no auth dependency at all and, for league_id == 1,
    read a single shared file (connected_league.json) off disk -- so every
    caller, authenticated or not, saw whichever ESPN league had been
    connected last by anyone. Every other league_id returned a hardcoded
    fake "Demo League" with no teams. Fixed to follow the same pattern as
    /comprehensive-analysis and /roster-analysis: scope to the requesting
    user's own UserLeague row, then fetch real standings using that
    league's own stored platform + credentials.
    """
    try:
        user_service = UserService(db)
        user_league = user_service.get_user_league(current_user.id, league_id)

        if not user_league:
            raise HTTPException(status_code=404, detail="League not found")

        return await serve_swr(
            db, user_league, "standings", background_tasks=background_tasks, force=refresh
        )

    except HTTPException:
        raise
    except SnapshotBuildError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to get standings: {str(e)}")


@router.get("/{league_id}/insights")
async def get_league_insights(
    league_id: int,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    """Get weekly insights for the current user's own league"""
    try:
        # Scope to the requesting user's own league. This endpoint used to
        # accept an optional/unused current_user, read connected_league.json
        # (a single shared file, via the since-deleted league_data_loader), and
        # return hardcoded specific-player advice ("Lamar Jackson" to
        # start, "Justice Hill"/"Rashod Bateman" to pick up) for every
        # league_id and every caller -- real or anonymous -- regardless of
        # who actually owned that league or what was on their roster.
        user_service = UserService(db)
        user_league = user_service.get_user_league(current_user.id, league_id)

        if not user_league:
            raise HTTPException(status_code=404, detail="League not found")

        league_info = {
            "id": user_league.id,
            "name": user_league.league_name,
            "platform": user_league.platform.value.upper(),
            "season": user_league.season,
            "scoring_format": user_league.scoring_format,
            "league_size": user_league.league_size,
        }

        # There is no real per-player start/sit, matchup, or waiver
        # projection engine wired up for league insights (the AI-analysis
        # endpoints that do exist, e.g. /analysis and /waiver-recommendations,
        # depend on roster/matchup data this endpoint doesn't have). Rather
        # than keep fabricating specific-player picks that were never
        # actually computed for this league, return real league metadata
        # and an honest "not yet available" outlook.
        insights_data = {
            "league_name": user_league.league_name,
            "league_info": league_info,
            "insights": {
                "weekly_outlook": {
                    "outlook": "Not available",
                    "key_points": [
                        "Player-specific start/sit and waiver-wire recommendations are not yet computed for this league."
                    ],
                    "confidence": "N/A"
                },
                "start_sit": [],
                "pickup_targets": [],
                "lineup_optimization": {
                    "projected_points": None,
                    "lineup_changes": [],
                    "confidence": "N/A"
                }
            },
            "generated_at": datetime.now().isoformat()
        }

        return insights_data

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to get league insights: {str(e)}")


@router.get("/{league_id}/roster-analysis")
async def get_roster_analysis(
    league_id: int,
    background_tasks: BackgroundTasks,
    refresh: bool = Query(False, description="Force a live fetch, bypassing the cached snapshot"),
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    """Get roster analysis for the current user's own connected league.

    This used to hardcode team_id=1 and season=2025 (instead of using the
    connected league's own real user_league.team_id/.season), and layered
    fabricated numbers -- "composition_score": 85, overall "score": 87,
    "avg_player_value": 12.4, plus canned strengths/weaknesses text and a
    leftover dev fallback team name ("CMC-Allen Wrenches") -- on top of an
    otherwise-real roster fetch. There is no real composition/grading
    engine for ESPN rosters yet (the one real grading pipeline that exists,
    _analyze_yahoo_roster in league_management_service.py, is Yahoo-only
    and AI-driven), so rather than keep fabricating scores that were never
    actually computed, this now returns real roster data plus an honest
    "not yet computed" grading state -- the same pattern already used by
    the fixed /{league_id}/insights endpoint.
    """
    try:
        user_service = UserService(db)
        user_league = user_service.get_user_league(current_user.id, league_id)

        if not user_league:
            raise HTTPException(status_code=404, detail="League not found")

        return await serve_swr(
            db, user_league, "roster_analysis", background_tasks=background_tasks, force=refresh
        )

    except HTTPException:
        raise
    except SnapshotBuildError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to get roster analysis: {str(e)}")


@router.get("/{league_id}/bye-week-radar")
async def get_bye_week_radar(
    league_id: int,
    background_tasks: BackgroundTasks,
    refresh: bool = Query(False, description="Force a live fetch, bypassing the cached snapshot"),
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    """Real upcoming bye weeks for the current user's own roster.

    Was blocked for a session on a real espn_api bug: `league.box_scores()`
    (which `on_bye_week` depends on) silently returns the CURRENT week's
    data for any week requested beyond it, rather than erroring -- so every
    future-week bye lookup came back wrong. Fixed by sidestepping
    box_scores entirely: this crosses ESPN's real per-team bye-week
    schedule against the roster directly. See
    espn_service_enhanced.get_bye_week_radar's docstring for the full
    root-cause writeup.
    """
    try:
        user_service = UserService(db)
        user_league = user_service.get_user_league(current_user.id, league_id)

        if not user_league:
            raise HTTPException(status_code=404, detail="League not found")

        return await serve_swr(
            db, user_league, "bye_week_radar", background_tasks=background_tasks, force=refresh
        )
    except HTTPException:
        raise
    except SnapshotBuildError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to get bye week radar: {str(e)}")


@router.get("/{league_id}/waiver-recommendations")
async def get_waiver_recommendations(
    league_id: int,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    """Get league-specific waiver wire recommendations"""
    try:
        league_service = LeagueManagementService(db)
        analysis = await league_service.get_comprehensive_league_analysis(
            current_user.id, league_id, sections=["waiver_recommendations"]
        )

        if "error" in analysis:
            raise HTTPException(status_code=400, detail=analysis["error"])

        return {
            "league_info": analysis.get("league_info", {}),
            "waiver_recommendations": analysis.get("waiver_recommendations", {})
        }
        
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to get waiver recommendations: {str(e)}")


@router.get("/{league_id}/streaming")
async def get_streaming_options(
    league_id: int,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    """DEF and K one-week streaming boards from this league's real free
    agents and this week's projections, each option's edge measured against
    the user's own starter (ESPN and Yahoo)."""
    from app.services.league_advice_service import build_streaming_advice
    from app.services.league_value_data import LeagueDataError

    user_league = UserService(db).get_user_league(current_user.id, league_id)
    if not user_league:
        raise HTTPException(status_code=404, detail="League not found")
    try:
        return await build_streaming_advice(user_league)
    except LeagueDataError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/{league_id}/trade-suggestions")
async def get_trade_suggestions(
    league_id: int,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    """Get AI-powered trade suggestions"""
    try:
        league_service = LeagueManagementService(db)
        analysis = await league_service.get_comprehensive_league_analysis(
            current_user.id, league_id, sections=["trade_recommendations"]
        )

        if "error" in analysis:
            raise HTTPException(status_code=400, detail=analysis["error"])

        return {
            "league_info": analysis.get("league_info", {}),
            "trade_recommendations": analysis.get("trade_recommendations", {})
        }
        
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to get trade suggestions: {str(e)}")


@router.get("/{league_id}/this-week")
async def get_this_week(
    league_id: int,
    background_tasks: BackgroundTasks,
    refresh: bool = Query(False, description="Force a live fetch, bypassing the cached snapshot"),
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    """Consolidated payload for the 'This Week' flagship screen.

    Real weekly box-score matchup (both projected scores + every starter's
    weekly projection and pro opponent), both teams' standings records, and
    a deterministic lineup-optimizer pass. ESPN and Yahoo (Yahoo's
    per-player projections come from Sleeper -- see this_week_service);
    Sleeper gets an honest `platform_supported: false` rather than
    fabricated data.
    """
    try:
        user_service = UserService(db)
        user_league = user_service.get_user_league(current_user.id, league_id)
        if not user_league:
            raise HTTPException(status_code=404, detail="League not found")

        return await serve_swr(
            db, user_league, "this_week", background_tasks=background_tasks, force=refresh
        )
    except HTTPException:
        raise
    except SnapshotBuildError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to build This Week: {str(e)}")


@router.put("/{league_id}/settings")
async def update_league_settings(
    league_id: int,
    settings: Dict[str, Any],
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    """Update league settings and preferences"""
    try:
        user_service = UserService(db)
        league = user_service.get_user_league(current_user.id, league_id)
        
        if not league:
            raise HTTPException(status_code=404, detail="League not found")
        
        # Update allowed settings
        allowed_settings = [
            "enable_notifications", "auto_draft_assistant", "team_id"
        ]
        
        updated_fields = {}
        for key, value in settings.items():
            if key in allowed_settings:
                setattr(league, key, value)
                updated_fields[key] = value
        
        db.commit()
        db.refresh(league)
        
        return {
            "success": True,
            "updated_fields": updated_fields,
            "league_id": league_id
        }
        
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to update league settings: {str(e)}")


@router.delete("/{league_id}")
async def disconnect_league(
    league_id: int,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    """Disconnect/remove a league"""
    try:
        user_service = UserService(db)
        success = user_service.remove_user_league(current_user.id, league_id)
        
        if not success:
            raise HTTPException(status_code=404, detail="League not found")
        
        return {"success": True, "message": "League disconnected successfully"}
        
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to disconnect league: {str(e)}")