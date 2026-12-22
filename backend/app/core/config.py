import json

from pydantic import field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict
from typing import Annotated, Optional


class Settings(BaseSettings):
    PROJECT_NAME: str = "Fantasy Football Assistant"
    VERSION: str = "1.0.0"
    API_V1_STR: str = "/api/v1"
    
    # Level for the app's own loggers; libraries stay at WARNING
    # (app/core/logging_config.py).
    LOG_LEVEL: str = "INFO"

    SECRET_KEY: str
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60 * 24 * 8  # 8 days
    
    DATABASE_URL: str
    
    # Who may create an account (POST /auth/register). Comma-separated
    # emails, or "*" for anyone. Unset means registration is closed: new
    # accounts can call the AI and vision endpoints and upload the shared
    # Betr board, so sign-up is opt-in, not open to whoever finds the site.
    REGISTRATION_ALLOWED_EMAILS: Optional[str] = None

    # Who may replace the shared Betr / PrizePicks board (the upload, paste
    # and screenshot routes). There is one board for everyone, so a second
    # account must not be able to overwrite the lines the founder's picks
    # are priced from. Comma-separated emails, or "*" for any account.
    # Unset = the owner account only (user id 1).
    BOARD_UPLOAD_EMAILS: Optional[str] = None

    # Per-IP limits on login, register, password reset and the AI / vision
    # routes (app/core/rate_limit.py). Off only in tests that need it off.
    RATE_LIMIT_ENABLED: bool = True

    OPENAI_API_KEY: Optional[str] = None
    ANTHROPIC_API_KEY: Optional[str] = None
    
    YAHOO_CLIENT_ID: Optional[str] = None
    YAHOO_CLIENT_SECRET: Optional[str] = None

    # Yahoo requires HTTPS redirect URIs with no localhost/127.0.0.1
    # exception (confirmed live: their app console rejects a plain http://
    # entry outright with "URI must be https."). Plain local dev therefore
    # can't complete the Yahoo OAuth flow at all -- an HTTPS tunnel (e.g.
    # ngrok) pointed at the local frontend is required, and its URL must be
    # registered in Yahoo's app console AND set here, since both the
    # authorization step (GET /yahoo/auth-url) and the token-exchange step
    # (POST /yahoo/connect's default) must send the exact same redirect_uri.
    # Falls back to the plain-localhost value for every other platform's
    # dev flow (ESPN/Sleeper don't use this at all).
    YAHOO_REDIRECT_URI: Optional[str] = None

    SLEEPER_API_URL: str = "https://api.sleeper.app/v1"

    # FantasyPros' real public Consensus Rankings/ADP API (see
    # fantasypros_service.py for the endpoint/auth details) -- third
    # consensus-ranking source alongside Sleeper search_rank and ESPN
    # percent_owned. Optional like OPENAI_API_KEY/ANTHROPIC_API_KEY above:
    # absent means ConsensusRankingService degrades to its existing
    # Sleeper/ESPN-only behavior, not a crash.
    FANTASYPROS_API_KEY: Optional[str] = None

    # The Odds API (the-odds-api.com): NFL spreads/totals -> implied team
    # totals (odds_service.py). Optional: absent means odds context is
    # simply left off, never a crash. Free tier is 500 credits/month.
    ODDS_API_KEY: Optional[str] = None
    # Sportsbooks the user can actually bet at (Odds API keys, comma-separated).
    # Every book still feeds the consensus; only these get units. The founder
    # bets in Florida, where Hard Rock Bet is the only legal online sportsbook
    # (plus PrizePicks, which isn't a sportsbook). Set to "" for all books.
    BETTING_MY_BOOKS: Optional[str] = "hardrockbet"

    # Outbound email (SMTP) for real verification/password-reset delivery --
    # see email_service.py. Optional like the API keys above: when
    # SMTP_SERVER and SMTP_USERNAME are both unset, EmailService stays in
    # its honest dev-log mode (logs the email instead of sending, still
    # returns True) rather than crashing. Set all of SMTP_SERVER/
    # SMTP_PORT/SMTP_USERNAME/SMTP_PASSWORD/FROM_EMAIL together to enable
    # real sending.
    SMTP_SERVER: Optional[str] = None
    SMTP_PORT: Optional[int] = None
    SMTP_USERNAME: Optional[str] = None
    SMTP_PASSWORD: Optional[str] = None
    FROM_EMAIL: Optional[str] = None

    # Shared secret for POST /notifications/generate-weekly-digest -- that
    # endpoint iterates every user with a connected league, so it's meant
    # to be hit by an external scheduler (see .github/workflows/
    # weekly-digest.yml), not a logged-in user's own session, and needs its
    # own auth rather than get_current_active_user. Optional like the API
    # keys above: when unset, the endpoint refuses every request rather
    # than silently running with no auth at all.
    DIGEST_CRON_SECRET: Optional[str] = None

    # The Odds API plan: "paid" (the $30 / 20,000-credit tier, the default)
    # or "free" (500 credits a month). "free" fetches only the 5 core prop
    # markets once per game (no closing fetch, no extra or alternate
    # markets) and game lines once a day: ~410 credits a month instead of
    # ~2,200. Set ODDS_PLAN=free in Render before the paid plan lapses
    # (odds_service.free_plan).
    ODDS_PLAN: str = "paid"

    # Origins allowed to call this API with credentials. Defaults to the
    # frontend's local dev URLs (matches vite.config.ts's non-default port
    # and its 127.0.0.1 equivalent, plus the backend's own two forms) so
    # local dev needs zero config. In production, set this to the real
    # deployed frontend URL(s) -- a bare "*" is invalid here per the CORS
    # spec once allow_credentials=True is set below, so this is never a
    # wildcard. Accepts either a comma-separated string (easiest to hand-type
    # in a .env, e.g. "https://foo.vercel.app,https://bar.com") or a JSON
    # array string (pydantic-settings' default list[str] parsing).
    CORS_ORIGINS: Annotated[list[str], NoDecode] = [
        "http://localhost:3000",
        "http://localhost:3001",
        "http://127.0.0.1:3000",
        "http://127.0.0.1:3001",
        "http://localhost:8000",
        "http://127.0.0.1:8000",
    ]

    @field_validator("CORS_ORIGINS", mode="before")
    @classmethod
    def _split_cors_origins(cls, v):
        # NoDecode means we always receive the raw env string here (never
        # pydantic-settings' own JSON auto-decode) -- handle both a JSON
        # array and a plain comma-separated list ourselves.
        if isinstance(v, str):
            stripped = v.strip()
            if stripped.startswith("["):
                return json.loads(stripped)
            return [origin.strip() for origin in stripped.split(",") if origin.strip()]
        return v

    # extra="ignore": this app's real per-user ESPN/Yahoo credentials are
    # stored in the database (UserLeague rows), not here -- but a .env can
    # reasonably carry extra developer-local values (e.g. for manual
    # verification scripts) without crashing the entire app on import, which
    # is what pydantic-settings' default extra="forbid" does.
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


settings = Settings()