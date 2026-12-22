import axios from 'axios'

// Set VITE_API_URL in Vercel's project env vars to point a deployed frontend
// at its deployed backend; local dev needs no env file and defaults to the
// local backend.
const API_BASE_URL = import.meta.env.VITE_API_URL ?? 'http://localhost:8000/api/v1'

// Backend error details are sometimes raw exception/traceback text (e.g. a
// leaked SQLAlchemy/psycopg2 error) rather than a friendly message. We never
// want to render that verbatim to end users, so treat anything that "looks"
// like internal/technical error output as unsafe to display.
function looksLikeRawServerError(text: string): boolean {
  if (text.length > 300) return true
  const rawErrorSignals = [
    'Traceback',
    'File "',
    'psycopg2',
    'sqlalchemy',
    'SQLAlchemy',
    '[SQL:',
    'Background on this error at:',
    'sqlalche.me',
    'StatementError',
  ]
  return rawErrorSignals.some((signal) => text.includes(signal))
}

// Narrow an unknown error (typically from an axios request) down to a
// human-readable message, falling back to a caller-supplied default when the
// error doesn't carry a recognizable `detail` string, or when that string
// looks like raw/technical server internals that shouldn't be shown to users.
export function getErrorMessage(err: unknown, fallback: string): string {
  if (axios.isAxiosError(err)) {
    const detail = err.response?.data?.detail
    if (typeof detail === 'string' && detail) {
      if (looksLikeRawServerError(detail)) {
        console.error('Suppressed raw backend error detail from UI:', detail)
        return fallback
      }
      return detail
    }
  }
  if (err instanceof Error && err.message) {
    if (looksLikeRawServerError(err.message)) {
      console.error('Suppressed raw error message from UI:', err.message)
      return fallback
    }
    return err.message
  }
  return fallback
}

// Create axios instance with default config
export const api = axios.create({
  baseURL: API_BASE_URL,
  headers: {
    'Content-Type': 'application/json',
  },
})

// Add token to requests if available
api.interceptors.request.use((config) => {
  const token = localStorage.getItem('access_token')
  if (token) {
    config.headers.Authorization = `Bearer ${token}`
  }
  return config
})

// Handle token expiration
api.interceptors.response.use(
  (response) => response,
  (error) => {
    if (error.response?.status === 401) {
      localStorage.removeItem('access_token')
      window.location.href = '/auth'
    }
    return Promise.reject(error)
  }
)

// Auth endpoints
export const auth = {
  register: (data: { email: string; username: string; password: string; full_name: string }) =>
    api.post('/auth/register', data),
  
  login: (data: { username: string; password: string }) =>
    api.post('/auth/login', { email: data.username, password: data.password }),
  
  getProfile: () => api.get('/auth/me'),
  
  // PUT /users/me (not /auth/me -- there is no PUT under the /auth prefix,
  // only GET /auth/me; profile updates are handled by users.py).
  updateProfile: (data: Record<string, unknown>) => api.put('/users/me', data),
}

// League endpoints
export const leagues = {
  getAll: () => api.get('/leagues/'),
  
  getYahooAuthUrl: () => api.get('/leagues/yahoo/auth-url'),
  
  connectYahoo: (authorizationCode: string) => 
    api.post('/leagues/yahoo/connect', { authorization_code: authorizationCode }),
  
  testEspnConnection: (leagueId: string, season?: number, swid?: string, espnS2?: string) =>
    // POST so the ESPN cookies travel in the body, never in a URL.
    api.post('/leagues/espn/test-connection', { league_id: leagueId, season, swid, espn_s2: espnS2 }),
  
  connectEspn: (leagueId: string, season?: number, swid?: string, espnS2?: string, teamId?: string) =>
    api.post('/leagues/espn/connect', {
      league_id: leagueId,
      season: season || 2024,
      swid,
      espn_s2: espnS2,
      team_id: teamId,
    }),
  getEspnTeams: (leagueId: string, season?: number, swid?: string, espnS2?: string) =>
    api.post('/leagues/espn/teams', { league_id: leagueId, season, swid, espn_s2: espnS2 }),

  getSleeperTeams: (leagueId: string, username?: string) =>
    api.get('/leagues/sleeper/teams', {
      params: { league_id: leagueId, username: username || undefined }
    }),

  connectSleeper: (leagueId: string, teamId?: string, username?: string) =>
    api.post('/leagues/sleeper/connect', {
      league_id: leagueId,
      team_id: teamId,
      username: username || undefined,
    }),

  getStandings: (leagueId: number) => api.get(`/leagues/${leagueId}/standings`),

  // Real FAAB balance or rolling-priority rank, whichever this league's
  // actual settings say it runs on. ESPN only today.
  getWaiverPosition: (leagueId: number) => api.get(`/leagues/${leagueId}/waiver-position`),

  // How thin the OTHER teams in this league are at each skill position,
  // from their own real rosters -- a per-league proxy for how contested a
  // waiver claim is likely to be, independent of global Sleeper demand.
  getPositionPressure: (leagueId: number) => api.get(`/leagues/${leagueId}/position-pressure`),
  // Free agents ranked by lineup impact for this team (league_value_model).
  getWaiverRecommendations: (leagueId: number) => api.get(`/leagues/${leagueId}/waiver-recommendations`),
  // DEF/K one-week streaming boards: this league's real free agents by this
  // week's projection, edge measured against your own starter.
  getStreaming: (leagueId: number) => api.get(`/leagues/${leagueId}/streaming`),

  // This team's real result every week of the season so far -- the season
  // schedule/history view. Distinct from getThisWeek (current week only).
  getMatchupHistory: (leagueId: number) => api.get(`/leagues/${leagueId}/matchup-history`),

  // Consolidated payload for the "This Week" screen: real weekly box-score
  // matchup (both projected scores + every starter's weekly projection and
  // pro opponent), standings records, and a deterministic lineup-optimizer
  // pass. ESPN only today -- response carries `platform_supported: false`
  // for other platforms rather than fabricated data.
  getThisWeek: (leagueId: number) => api.get(`/leagues/${leagueId}/this-week`),

  updateSettings: (leagueId: number, settings: Record<string, unknown>) =>
    api.put(`/leagues/${leagueId}/settings`, settings),

  disconnect: (leagueId: number) => api.delete(`/leagues/${leagueId}`),
}

// Players endpoints
export const players = {
  getAll: (params?: { position?: string; team?: string; sort?: 'rank' | 'bye_week' | 'consensus'; page?: number; page_size?: number }) =>
    api.get('/players/', { params }),
  
  getById: (id: number) => api.get(`/players/${id}`),
  
  search: (query: string) => api.get(`/players/search/${encodeURIComponent(query)}`),
  
  addFromSleeper: (sleeperId: string) => api.post('/players/add-from-sleeper', { sleeper_id: sleeperId }),
  
  generateAnalysis: (playerId: string) => api.post(`/players/${playerId}/analysis`),
}

// Draft-session history shapes -- see DraftHistoryPage.tsx for the UI that
// consumes these. Built against a fixed backend contract rather than a
// live-verified response, so treat unfamiliar/optional fields defensively
// at the call site.
export interface MockDraftRosterPlayer {
  sleeper_id: string
  full_name: string
  position: string
  team: string
  round: number
  pick: number
  search_rank?: number | null
  adp?: number | null
  projected_points?: number | null
}

export interface PositionBreakdownEntry {
  players_drafted: number
  recommended_minimum: number
  depth_score: number
  needs_attention: boolean
  overstocked: boolean
}

export interface ValueAnalysisEntry {
  player_name: string
  position: string
  round: number
  pick: number
  value_category: string
  value_grade: string
}

export interface DraftSessionSummary {
  session_id: string
  platform: string
  draft_settings: Record<string, unknown>
  draft_grade?: string | null
  is_completed: boolean
  started_at: string
  completed_at?: string | null
}

// The detail endpoint returns "the full session" -- summary fields plus the
// full roster/analysis. Extra grade-detail fields are optional here since
// the exact detail shape wasn't nailed down when this was written against
// the contract rather than a live-verified response.
export interface DraftSessionDetail extends DraftSessionSummary {
  user_roster: MockDraftRosterPlayer[]
  final_analysis?: string | null
  composition_score?: number | null
  position_breakdown?: Record<string, PositionBreakdownEntry> | null
  value_analysis?: ValueAnalysisEntry[] | null
}

// Past draft sessions (mock drafts today; potentially live-draft sessions
// later) for the signed-in user.
export const users = {
  getDraftHistory: () =>
    api.get<{ draft_sessions: DraftSessionSummary[]; total: number }>('/users/me/drafts'),

  getDraftDetail: (sessionId: string) =>
    api.get<DraftSessionDetail>(`/users/me/drafts/${sessionId}`),
}

// Historical data endpoints
export const historical = {
  sync: (data: { seasons?: number[]; force_refresh?: boolean }) =>
    api.post('/historical/sync', data),
  
  getOverview: () => api.get('/historical/stats/overview'),
  
  getPlayerSummary: (playerId: number, seasons?: number) =>
    api.get(`/historical/players/${playerId}/summary`, { params: { seasons } }),
  
  getPlayerTrends: (playerId: number) =>
    api.get(`/historical/players/${playerId}/trends`),

  getLeagueTrends: (params?: { position?: string; trend_type?: string; limit?: number }) =>
    api.get('/historical/trends/league-wide', { params }),
}

// This week's betting board (backend/app/services/betting_service.py):
// player props + game lines with simulated win probability, EV and units.
export const betting = {
  // sport: 'nfl' (default) or 'cfb' (college football).
  getBoard: (refresh = false, sport: 'nfl' | 'cfb' = 'nfl') =>
    api.get('/betting/board', { params: { sport, ...(refresh ? { refresh: true } : {}) } }),
  // Graded track record of past recommendations (grades newly final games first).
  // sport: 'nfl' | 'cfb' for one sport's record, 'all' for everything.
  // version: 'current' = only picks made by the current engine version.
  getResults: (sport: 'nfl' | 'cfb' | 'all' = 'all', version: 'all' | 'current' = 'all') =>
    api.get('/betting/results', { params: { sport, version } }),
  // Weekly audit: every recommendation that week and how it did.
  getAudit: (season?: number, week?: number, sport: 'nfl' | 'cfb' | 'all' = 'all') =>
    api.get('/betting/audit', { params: { season, week, sport } }),
  // Same rows as a CSV download (blob, so the auth header is sent).
  downloadAudit: (season: number, week: number, sport: 'nfl' | 'cfb' | 'all' = 'all') =>
    api.get('/betting/audit', { params: { season, week, sport, format: 'csv' }, responseType: 'blob' }),
  // Today's saved PrizePicks board (api.prizepicks.com/projections?league_id=9,
  // saved with Cmd+S -- PrizePicks blocks server fetches with a CAPTCHA).
  // The user's own PrizePicks entries ("My entries"): graded from real stats.
  getEntries: () => api.get('/betting/entries'),
  // Picks made on radio shows and podcasts, by show (tracked only, never priced).
  getAnalystPicks: () => api.get('/betting/analyst-picks'),
  // Also Hard Rock bets (platform "sportsbook": straight or parlay, each leg
  // with its American odds; college legs need their kickoff).
  logEntry: (entry: {
    platform?: 'prizepicks' | 'sportsbook'
    sport?: 'nfl' | 'cfb'
    book?: string
    entry_type: 'power' | 'flex' | 'straight' | 'parlay'
    stake: number
    to_win: number
    legs: { player: string; market: string; side: 'More' | 'Less'; line: number; team?: string; price?: number; kickoff?: string }[]
    notes?: string
  }) => api.post('/betting/entries', entry),
  deleteEntry: (id: number) => api.delete(`/betting/entries/${id}`),
  // "Alert me if it becomes a bet" on watch-list lines (navbar bell when it fires).
  getWatchAlerts: () => api.get('/betting/watch-alerts'),
  addWatchAlert: (alert: { sport: 'nfl' | 'cfb'; type: 'player_prop' | 'game'; subject: string; market: string; side: string }) =>
    api.post('/betting/watch-alerts', alert),
  deleteWatchAlert: (id: number) => api.delete(`/betting/watch-alerts/${id}`),
  // Entry-builder tray: price a hand-built PrizePicks ticket (rules, correlation, break-even).
  priceTicket: (legs: { player: string; team?: string | null; game?: string; market: string; side: string; line: number; p_win: number }[]) =>
    api.post('/betting/prizepicks-ticket', { legs }),
  // Reads a screenshot of a placed entry into the form fields; saves nothing.
  readEntryScreenshot: (file: File) => {
    const form = new FormData()
    form.append('file', file)
    return api.post('/betting/entries/read-screenshot', form, { headers: { 'Content-Type': 'multipart/form-data' } })
  },
  // Best 3-6 pick Power/Flex entries; payouts default to PrizePicks' standard ones.
  getPrizePicksEntries: (
    payouts: { power?: Record<string, number>; flex?: Record<string, Record<string, number>> },
    sport: 'nfl' | 'cfb' = 'nfl',
  ) => api.post('/betting/prizepicks-entries', payouts, { params: { sport } }),
  // Betr Picks lines pasted from a stat tab of picks.betr.app (no feed or file exists);
  // each paste is added to the recent Betr board (backend betr_board.py).
  pasteBetrBoard: (text: string) => api.post('/betting/betr-board', { text }),
  // Screenshots of Betr's board, read by a vision model (backend betr_screenshot.py).
  uploadBetrScreenshots: (files: File[]) => {
    const form = new FormData()
    files.forEach((f) => form.append('files', f))
    return api.post('/betting/betr-screenshots', form, { headers: { 'Content-Type': 'multipart/form-data' } })
  },
  uploadPrizePicksBoard: (file: File) => {
    const form = new FormData()
    form.append('file', file)
    return api.post('/betting/prizepicks-board', form, { headers: { 'Content-Type': 'multipart/form-data' } })
  },
}

// Waiver wire endpoints
export const waiverWire = {
  // League-wide Sleeper trending adds (WaiverWireService.
  // get_live_trending_recommendations). `league_id` filters to that league's
  // real free agents and weights by roster need; the Waivers page uses the
  // lineup-impact engine (leagues.getWaiverRecommendations) instead whenever
  // a league is selected.
  getRecommendations: (params: { week: number; season?: number; position?: string; priority?: string; limit?: number; league_id?: number }) =>
    api.get('/waiver-wire/recommendations', { params }),

  // Real-time snapshot from Sleeper's live trending add/drop feed (see
  // backend/app/services/waiver_wire_service.py::get_live_trending_players).
  // NOT a historical trend line -- WaiverWireTrend, the table this used to
  // (always-emptily) query, has no real ingestion pipeline behind it.
  getTrending: (params: { week: number; season?: number; position?: string; trend_direction?: string; limit?: number }) =>
    api.get('/waiver-wire/trending', { params }),

  // NOTE: getAlerts/subscribeToAlerts (GET/POST /waiver-wire/alerts*) were
  // removed -- both queried/wrote a table nothing in the backend ever
  // populated. The Alerts tab now reads the real in-app notification center
  // via the `notifications` export below instead.
}

// Matchup analysis endpoints (backend/app/api/v1/endpoints/matchup_analysis.py)
// -- defensive-streaming targets and position-vs-defense outlook, driven by
// live NFL schedule + defensive-ranking data rather than a static heuristic.
export const matchupAnalysis = {
  getDefenseStreaming: (week: number, currentDefense?: string) =>
    api.get(`/matchup-analysis/defense-streaming/${week}`, {
      params: currentDefense ? { current_defense: currentDefense } : undefined,
    }),

  getPositionOutlook: (position: string, weeksAhead?: number) =>
    api.get(`/matchup-analysis/position-outlook/${position}`, {
      params: weeksAhead ? { weeks_ahead: weeksAhead } : undefined,
    }),

  getCurrentWeek: () => api.get('/matchup-analysis/current-week'),
}

// Trade analyzer endpoints
export const trade = {
  searchPlayers: (q: string, limit?: number) =>
    api.get('/trade/player-search', { params: { q, limit } }),

  analyze: (data: { side_a_gives: string[]; side_b_gives: string[] }) =>
    api.post('/trade/analysis', data),
}

// Manual league scoring override endpoints (backend/app/api/v1/endpoints/
// league_scoring.py). A real, hand-entered scoring configuration that takes
// priority over auto-detected platform scoring rules for the draft
// assistant (see draft_assistant_service.py's _apply_manual_scoring_override)
// -- useful for modeling a hypothetical scoring change, a platform without
// real settings access, or correcting an auto-detected value. `leagueId`
// throughout is the app's own UserLeague row id (the same id used by the
// `leagues` endpoints above), not the platform's external league id.
export interface LeagueScoringConfig {
  user_league_id: number
  scoring_type?: 'PPR' | 'Half_PPR' | 'Standard' | 'Custom'
  reception_points?: number
  passing_yards_per_point?: number
  passing_td_points?: number
  passing_int_points?: number
  completion_points?: number
  incompletion_points?: number
  rushing_yards_per_point?: number
  rushing_td_points?: number
  receiving_yards_per_point?: number
  receiving_td_points?: number
  target_points?: number
  fumble_lost_points?: number
}

export const leagueScoring = {
  get: (leagueId: number) => api.get(`/league-scoring/league/${leagueId}`),

  configure: (data: LeagueScoringConfig) => api.post('/league-scoring/configure', data),

  getPresets: () => api.get('/league-scoring/presets'),
}

// In-app notification center endpoints (not device/browser push -- see
// backend/app/models/notification.py for the scoping rationale)
export const notifications = {
  list: (params?: { page?: number; page_size?: number; unread_only?: boolean }) =>
    api.get('/notifications/', { params }),

  getUnreadCount: () => api.get('/notifications/unread-count'),

  markRead: (notificationId: number) => api.post(`/notifications/${notificationId}/read`),

  markAllRead: () => api.post('/notifications/read-all'),
}

export default api