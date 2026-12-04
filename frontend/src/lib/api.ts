import type { ApiAgentStatus, ApiJobMatch, AnalyzeRequest, AnalyzeResponse, MatchScoreResult, ApiFeedJob, RefreshResponse, BackfillResponse, FetchJdResponse, JobStatus, VerifyChatEntry, VerifyChatResponse, TailorBriefResponse, OutreachRequest, OutreachResponse, HeadhunterRequest, AtsKeywordsResponse, InterviewSession, VerificationResult, CrmBoard, MarkAppliedResponse, JobAnalysisState, TrustScoreResponse, ConfidenceMatrixResponse } from './apiTypes'
import type { Job } from './data'
import { supabase } from './supabase'
import { NdjsonLineSplitter } from './ndjson'
import { ApiError, apiErrorFromBody } from './errors'
import { retryWhileBusy } from './pdfQueue'

// Empty base → all requests are relative (/api/...) and are proxied to
// FastAPI by the rewrites rule in next.config.mjs. Set NEXT_PUBLIC_API_URL
// only when you need to bypass the proxy (e.g. hitting a staging server).
const BASE = process.env.NEXT_PUBLIC_API_URL ?? ''

// ── Auth token ────────────────────────────────────────────────────────────────
// Module-level variable so it persists across re-renders.
// AuthContext calls setAuthToken() when the Supabase session changes.
let _authToken: string | null = null

export function setAuthToken(token: string | null): void {
  _authToken = token
}

function _authHeaders(): Record<string, string> {
  return _authToken ? { Authorization: `Bearer ${_authToken}` } : {}
}

/** Public accessor for components that call fetch() directly outside api.ts. */
export function getAuthHeaders(): Record<string, string> {
  return _authHeaders()
}

/**
 * Global token-refresh guard — called at the start of every fetch wrapper.
 *
 * WHY THIS EXISTS
 * ───────────────
 * _authToken is a module-level variable set by AuthContext one async tick
 * after the app mounts.  Parallel layout components (Overview stats, agent
 * status, notifications, JobFeed) all fire their initial GET requests
 * simultaneously at mount time, before AuthContext has had a chance to call
 * setAuthToken().  Any one of those parallel requests going out with an empty
 * Authorization header receives a 401, which triggers _onAuthError() →
 * localStorage.clear() + hard-evict to /login, wiping the saved tab and
 * producing the "redirect to overview" symptom.
 *
 * This function is the single fix point: if _authToken is absent, it makes one
 * synchronous-ish Supabase session call to populate it before the request goes
 * out.  The result is cached back into _authToken so subsequent parallel calls
 * that land here within the same event-loop turn benefit too.
 */
async function _ensureFreshToken(): Promise<void> {
  if (_authToken) return  // fast path — already have a token
  if (!supabase) return
  try {
    const { data: { session } } = await supabase.auth.getSession()
    if (session?.access_token) {
      _authToken = session.access_token
    }
  } catch {
    // Non-fatal — request will proceed without a token and may 401,
    // but at least we tried; the error is the backend's to surface.
  }
}

/**
 * Public token-freshness guard for components that call fetch() directly
 * instead of going through the get/post/patch wrappers.
 *
 * The internal wrappers already await _ensureFreshToken() before every
 * request. Direct-fetch call sites (e.g. the Confidence Matrix and
 * Trust Score fetches in TrustDashboard) must do the same, or they will
 * send an empty Authorization header on the first mount-time request —
 * before AuthContext has called setAuthToken() — receive a 401, and trip
 * the global _onAuthError() sign-out (the auto-logout loop).
 *
 * Usage:
 *   await ensureFreshToken()
 *   const res = await fetch(url, { headers: getAuthHeaders() })
 */
export async function ensureFreshToken(): Promise<void> {
  return _ensureFreshToken()
}

// ── Auth error handler ────────────────────────────────────────────────────────
// AuthContext wires this up so any 401 or 503 from the backend triggers an
// immediate sign-out and clears the stale session from local storage.
// Using a callback (rather than importing AuthContext directly) keeps this
// module free of React dependencies.
// The handler gets the response's error code, so a `session_time_limit`
// (signed in more than 2 hours ago, lib/sessionLimit.ts) is told apart from
// a 401 that only means the header was stale.
let _onAuthError: ((code?: string) => void) | null = null

export function setAuthErrorHandler(handler: (code?: string) => void): void {
  _onAuthError = handler
}

/**
 * Call on every non-ok response; fires the sign-out callback for auth errors.
 *
 * Throws ApiError: the body's error code becomes a localised explanation of
 * what happened, why, and what to do (lib/errors.ts) — not the server's
 * English `detail`, and never a bare "422 Unprocessable Entity".
 */
async function _handleHttpError(
  res: Response,
  path: string,
  { treat401AsAuthFailure = true }: { treat401AsAuthFailure?: boolean } = {},
): Promise<never> {
  // Only 401 signals a possibly-dead session. 503 means the BACKEND is
  // unavailable/misconfigured (e.g. LLM key missing) — treating it as an auth
  // failure hard-evicted logged-in users the moment any degraded endpoint was
  // hit (notably right after onboarding, when Ariel auto-opens and the chat
  // endpoints are called for the first time).
  // Some reads are legitimately attempted while signed out, where 401 is
  // the expected answer rather than a dead session. Routing those through
  // the global handler signs the visitor out and hard-redirects them to
  // /login — from pages they are entitled to be on while anonymous.
  // The body carries an error code (backend/core/errors.py); ApiError turns
  // it into a localised what/why/what-to-do message (lib/errors.ts).
  let body: unknown = null
  try {
    body = await res.json()
  } catch {
    // Non-JSON or empty body — the code falls back to the HTTP status.
  }
  if (res.status === 401 && treat401AsAuthFailure) {
    _onAuthError?.(_bodyCode(body))
  }
  throw apiErrorFromBody(body, res.status)
}

function _bodyCode(body: unknown): string | undefined {
  const code = body && typeof body === 'object' ? (body as { code?: unknown }).code : undefined
  return typeof code === 'string' ? code : undefined
}

/**
 * Translate a raw fetch()-level failure into a message worth showing a user.
 *
 * fetch() throws a bare TypeError ("Failed to fetch" / "NetworkError...")
 * for anything that never reached a server — offline, DNS failure, CORS,
 * backend down. Left unhandled, that raw TypeError propagates all the way
 * up to whatever component's catch block called this wrapper, and gets
 * rendered verbatim (e.g. "Failed to load applications. TypeError: Failed
 * to fetch"). Every wrapper below routes fetch() failures through this so
 * callers only ever see a message meant for a human.
 */
function _networkErrorOr(err: unknown): Error {
  if (err instanceof TypeError) return new ApiError('network')
  return err instanceof Error ? err : new Error(String(err))
}

async function get<T>(
  path: string,
  signal?: AbortSignal,
  opts?: { treat401AsAuthFailure?: boolean },
): Promise<T> {
  await _ensureFreshToken()
  let res: Response
  try {
    res = await fetch(`${BASE}${path}`, {
      cache:   'no-store',
      headers: _authHeaders(),
      signal,
    })
  } catch (err) {
    // AbortError (caller cancelled — e.g. a superseded pagination request)
    // is not a real failure; let it propagate as-is so callers can tell it
    // apart from a genuine network/HTTP error and skip showing an error UI.
    if (err instanceof DOMException && err.name === 'AbortError') throw err
    throw _networkErrorOr(err)
  }
  if (!res.ok) await _handleHttpError(res, path, opts)
  return res.json() as Promise<T>
}

/** POST with no request body — for endpoints that take only query params. */
async function postEmpty<TRes>(path: string): Promise<TRes> {
  await _ensureFreshToken()
  let res: Response
  try {
    res = await fetch(`${BASE}${path}`, {
      method:  'POST',
      headers: _authHeaders(),
    })
  } catch (err) {
    throw _networkErrorOr(err)
  }
  if (!res.ok) await _handleHttpError(res, path)
  return res.json() as Promise<TRes>
}

async function post<TBody, TRes>(path: string, body: TBody, timeoutMs?: number): Promise<TRes> {
  await _ensureFreshToken()
  const controller = timeoutMs ? new AbortController() : undefined
  const timer = controller
    ? setTimeout(() => controller.abort(), timeoutMs)
    : undefined

  try {
    const res = await fetch(`${BASE}${path}`, {
      method:  'POST',
      headers: { 'Content-Type': 'application/json', ..._authHeaders() },
      body:    JSON.stringify(body),
      signal:  controller?.signal,
    })
    if (!res.ok) await _handleHttpError(res, path)
    return res.json() as Promise<TRes>
  } catch (err) {
    if (err instanceof DOMException && err.name === 'AbortError') {
      throw new ApiError('timeout')
    }
    throw _networkErrorOr(err)
  } finally {
    if (timer !== undefined) clearTimeout(timer)
  }
}

async function del<TRes>(path: string): Promise<TRes> {
  await _ensureFreshToken()
  let res: Response
  try {
    res = await fetch(`${BASE}${path}`, {
      method:  'DELETE',
      headers: _authHeaders(),
    })
  } catch (err) {
    throw _networkErrorOr(err)
  }
  if (!res.ok) await _handleHttpError(res, path)
  return res.json() as Promise<TRes>
}

async function patch<TBody, TRes>(
  path: string,
  body: TBody,
  opts?: { treat401AsAuthFailure?: boolean },
): Promise<TRes> {
  await _ensureFreshToken()
  let res: Response
  try {
    res = await fetch(`${BASE}${path}`, {
      method:  'PATCH',
      headers: { 'Content-Type': 'application/json', ..._authHeaders() },
      body:    JSON.stringify(body),
    })
  } catch (err) {
    throw _networkErrorOr(err)
  }
  if (!res.ok) await _handleHttpError(res, path, opts)
  return res.json() as Promise<TRes>
}

export async function fetchAgents(): Promise<ApiAgentStatus[]> {
  return get<ApiAgentStatus[]>('/api/agents/')
}

export interface RunAgentResponse {
  agent_id:  string
  state:     string
  triggered: boolean
}

export async function runAgent(agentId: string): Promise<RunAgentResponse> {
  return post<Record<string, never>, RunAgentResponse>(`/api/agents/${agentId}/run`, {})
}

// Triggers the full sequential pipeline: s1 → s2 → s3 → s4 in one shot.
export interface SyncPipelineResponse {
  triggered: boolean
  state?:    string
  reason?:   string
}

export async function syncPipeline(): Promise<SyncPipelineResponse> {
  return post<Record<string, never>, SyncPipelineResponse>('/api/agents/sync', {})
}

export async function fetchJobs(
  filter = 'all',
  sort   = 'match',
): Promise<ApiJobMatch[]> {
  return get<ApiJobMatch[]>(`/api/jobs/?filter=${filter}&sort=${sort}`)
}

type AnalyzeTaskStatus =
  | { status: 'pending'; elapsed_s: number }
  | { status: 'done'; result: ApiFeedJob }
  | { status: 'error'; detail: unknown; status_code: number; code?: string; params?: Record<string, string | number> }

const _ANALYZE_POLL_MS = 2500
const _ANALYZE_MAX_MS  = 5 * 60_000

/**
 * Analyse a job URL and resolve with the finished JobMatch.
 *
 * The pipeline (scrape + three LLM steps) runs as a server-side task: the
 * Vercel proxy cuts a single request off long before a slow analysis ends,
 * and the job is persisted by the server whether or not anyone is still
 * polling — leaving the screen no longer loses the result.
 */
export async function startAnalysis(url: string): Promise<ApiFeedJob> {
  const { task_id } = await post<AnalyzeRequest, { task_id: string }>('/api/jobs/analyze/start', { url })
  const deadline = Date.now() + _ANALYZE_MAX_MS
  while (Date.now() < deadline) {
    await new Promise(r => setTimeout(r, _ANALYZE_POLL_MS))
    let s: AnalyzeTaskStatus
    try {
      s = await get<AnalyzeTaskStatus>(`/api/jobs/analyze/status/${task_id}`)
    } catch (err) {
      // A blip on one poll is not a failed analysis; the task keeps running.
      if (err instanceof ApiError && err.code === 'task_expired') throw err
      continue
    }
    if (s.status === 'done') return s.result
    if (s.status === 'error') throw apiErrorFromBody(s, s.status_code)
  }
  throw new ApiError('timeout')
}

/** The CV designs, and the one this user opens new CVs in. */
export async function fetchTemplates(): Promise<{ templates: import('./apiTypes').TemplateInfo[]; defaultTemplate: string }> {
  const data = await get<{ templates: import('./apiTypes').TemplateInfo[]; default_template?: string }>('/api/resumes/templates')
  return { templates: data.templates, defaultTemplate: data.default_template ?? 'midnight' }
}

/** Make this design the one every new CV opens in. */
export async function setDefaultTemplate(templateId: string): Promise<void> {
  await post('/api/resumes/default-template', { template_id: templateId })
}

export interface RenderQueueStatus {
  ahead: number
  running: number
  eta_seconds: number
  avg_render_seconds: number
}

/** How busy PDF rendering is: renders ahead and an estimated wait (polled while a render is pending). */
export async function fetchRenderQueue(): Promise<RenderQueueStatus> {
  return get<RenderQueueStatus>('/api/resumes/render-queue')
}

function retryWhilePdfBusy<T>(fn: () => Promise<T>): Promise<T> {
  return retryWhileBusy(fn, async () => (await fetchRenderQueue()).eta_seconds)
}

export async function renderPdf(cvData: Record<string, unknown>, templateId: string): Promise<string> {
  const data = await retryWhilePdfBusy(() => post<object, { pdf_b64: string }>('/api/resumes/render-pdf', {
    cv_data: cvData, template_id: templateId,
  }))
  return data.pdf_b64
}

/**
 * Download the CV as a real file, in one click.
 *
 * Fetches the raw binary from /export-pdf rather than reusing renderPdf's
 * base64: base64 inflates the payload ~33% and would only be decoded back to
 * the bytes the server already had. The server sets Content-Disposition:
 * attachment, and we drive an <a download> from the blob, so no print dialog,
 * viewer tab or manual "save as" is involved.
 *
 * The filename comes from the response's Content-Disposition when present —
 * the server derives it from the verified profile name and RFC 5987-encodes it,
 * which matters for Hebrew names that cannot travel in a latin-1 header.
 */
export async function downloadCvPdf(
  cvData: Record<string, unknown>,
  templateId: string,
): Promise<void> {
  return retryWhilePdfBusy(() => _downloadCvFile('/api/resumes/export-pdf', cvData, templateId, 'CV.pdf'))
}

/**
 * The same CV as a Word file (one column, Arial, Hebrew set right to left).
 * Our Hebrew PDFs extract scrambled in common parsers while a DOCX keeps its
 * reading order (docs/research/12-cv-rulebook-review.md). Built without a
 * browser, so it never waits in the PDF render queue.
 */
export async function downloadCvDocx(cvData: Record<string, unknown>): Promise<void> {
  return _downloadCvFile('/api/resumes/export-docx', cvData, 'ats_clean', 'CV.docx')
}

async function _downloadCvFile(
  path: string,
  cvData: Record<string, unknown>,
  templateId: string,
  defaultName: string,
): Promise<void> {
  await _ensureFreshToken()

  let res: Response
  try {
    res = await fetch(`${BASE}${path}`, {
      method:  'POST',
      cache:   'no-store',
      headers: { 'Content-Type': 'application/json', ..._authHeaders() },
      body:    JSON.stringify({ cv_data: cvData, template_id: templateId }),
    })
  } catch (err) {
    throw _networkErrorOr(err)
  }

  if (!res.ok) {
    // The error body is JSON even though the success body is binary — surface
    // the server's own message (e.g. the 503 explaining PDF export is
    // unavailable in this deployment) instead of a generic failure.
    let body: unknown = null
    try {
      body = await res.json()
    } catch { /* non-JSON error body — the code falls back to the status */ }
    throw apiErrorFromBody(body, res.status)
  }

  const blob = await res.blob()

  let filename = defaultName
  const disposition = res.headers.get('Content-Disposition')
  if (disposition) {
    // Prefer filename*= (RFC 5987, UTF-8) over the ASCII fallback.
    const utf8 = /filename\*=UTF-8''([^;]+)/i.exec(disposition)
    const plain = /filename="([^"]+)"/i.exec(disposition)
    if (utf8?.[1])       filename = decodeURIComponent(utf8[1])
    else if (plain?.[1]) filename = plain[1]
  }

  const url = URL.createObjectURL(blob)
  try {
    const a = document.createElement('a')
    a.href = url
    a.download = filename
    document.body.appendChild(a)
    a.click()
    a.remove()
  } finally {
    // Revoking synchronously can cancel the download in some browsers; give
    // the click a tick to be picked up first.
    setTimeout(() => URL.revokeObjectURL(url), 1000)
  }
}

export interface TailorOkResponse {
  status:             string
  cv_data:            Record<string, unknown>
  pdf_b64:            string | null
  match_score:        MatchScoreResult | null
  preferred_template: string
  cv_locale?:         string   // language the CV is written in
  available_locales?: string[] // languages this job has a saved CV in
}

/** The saved CV for a job — the version in `cvLocale` when given, else the latest. */
export async function fetchCachedCV(jobId: string, cvLocale?: string): Promise<TailorOkResponse | null> {
  await _ensureFreshToken()
  const qs = cvLocale ? `?cv_locale=${encodeURIComponent(cvLocale)}` : ''
  const res = await fetch(`${BASE}/api/resumes/cached/${jobId}${qs}`, {
    headers: _authHeaders(),
    cache:   'no-store',
  })
  if (res.status === 204 || !res.ok) return null
  return res.json() as Promise<TailorOkResponse>
}

/**
 * Explicitly persist the given cv_data (+ match_score) as the saved base
 * state for this job. This is the ONLY way Copilot/LiveEditor draft edits
 * become durable — until this is called, edits live only in local React
 * state and are discarded if the modal is closed/reopened.
 */
export async function saveCv(
  jobId: string,
  cvData: Record<string, unknown>,
  matchScore: Record<string, unknown> | null,
  cvLocale: string,
): Promise<void> {
  // cv_locale is required: the server keeps one CV per language, and an edit
  // saved without it was filed under the user's default language — a Hebrew
  // edit overwrote the English version.
  await post('/api/resumes/save-cv', {
    job_id: jobId, cv_data: cvData, match_score: matchScore, cv_locale: cvLocale,
  })
}

export async function fetchMatchScore(
  jobId: string,
  cvData: Record<string, unknown>,
  llmValidation = false,
): Promise<import('./apiTypes').MatchScoreResult> {
  return post('/api/resumes/match-score', {
    job_id: jobId, cv_data: cvData, llm_validation: llmValidation,
  })
}

// ── Feed API ──────────────────────────────────────────────────────────────────

/**
 * User preference filters forwarded to the feed endpoint.
 * Only affects the Matches page — Analytics always uses raw data.
 */
export interface FeedPreferences {
  /** Server-side: hide jobs whose match_score is below this floor (0 = off) */
  minScore?:      number
  /** Client-side: comma-separated "remote|hybrid|onsite"; [] = all */
  workModes?:     string[]
  /** Client-side: comma-separated region keys; [] = all */
  regions?:       string[]
  /** Client-side: comma-separated "startup|growth|enterprise"; [] = all */
  companyStages?: string[]
}

export async function fetchFeedJobs(
  status?: string,
  limit  = 100,
  prefs?: FeedPreferences,
): Promise<ApiFeedJob[]> {
  const params = new URLSearchParams({ limit: String(limit) })
  if (status) params.set('status', status)
  // min_score is applied server-side (simple numeric WHERE clause)
  if (prefs?.minScore && prefs.minScore > 0) params.set('min_score', String(prefs.minScore))
  return get<ApiFeedJob[]>(`/api/jobs/feed?${params}`)
}

export async function refreshFeedScores(): Promise<RefreshResponse> {
  return post<null, RefreshResponse>('/api/jobs/feed/refresh', null)
}

export async function forceRefreshAllScores(): Promise<RefreshResponse> {
  return post<null, RefreshResponse>('/api/jobs/feed/refresh-all', null)
}

/** Poll the analysis state for a single job. Cheap — returns only fit_brief + proxy flag + failure count. */
export async function fetchJobAnalysis(jobId: string): Promise<JobAnalysisState> {
  return get<JobAnalysisState>(`/api/jobs/${encodeURIComponent(jobId)}/analysis`)
}

/**
 * Analyze one job now. Background scoring is capped per user per day, so a
 * job the user opens may not have an analysis yet; this produces it on
 * demand (and returns at once, without an AI call, if it already exists).
 */
export async function analyzeJobNow(jobId: string): Promise<JobAnalysisState> {
  return postEmpty<JobAnalysisState>(`/api/jobs/${encodeURIComponent(jobId)}/analyze-now`)
}

export async function updateJobStatus(jobId: string, status: JobStatus): Promise<void> {
  await patch<{ status: JobStatus }, unknown>(`/api/jobs/${jobId}/status`, { status })
}

/**
 * Fetch the full JD text for a single job, save it, and trigger a rescore.
 * Runs synchronously on the server (~1-3 s). Returns the scraped text and
 * updated match_score so the card can update in place without a full reload.
 */
export async function fetchJobJd(jobId: string): Promise<FetchJdResponse> {
  return post<null, FetchJdResponse>(`/api/jobs/${encodeURIComponent(jobId)}/fetch-jd`, null)
}

export async function backfillJdText(minScore = 50.0): Promise<BackfillResponse> {
  await _ensureFreshToken()
  const url = `${BASE}/api/jobs/feed/backfill-jd?min_score=${minScore}`
  console.log('[backfillJdText] POST', url, '— no body, no Content-Type')

  const res = await fetch(url, {
    method: 'POST',
    headers: _authHeaders(),
    // No body, no Content-Type — endpoint reads min_score from query string only
  })

  if (!res.ok) {
    const errText = await res.text().catch(() => '(unreadable)')
    console.error('[backfillJdText] failed', res.status, errText)
    throw new Error(`backfill-jd ${res.status}: ${errText}`)
  }

  return res.json() as Promise<BackfillResponse>
}

// ── Truth-check verification (multi-turn chat) ───────────────────────────────

export async function sendVerifyChat(
  jobId:   string,
  history: VerifyChatEntry[],
): Promise<VerifyChatResponse> {
  return post<object, VerifyChatResponse>(
    `/api/jobs/${jobId}/verify/chat`,
    { history },
  )
}

/**
 * Generate (or return cached) a focused CV-tailoring brief for a job.
 * Calls POST /api/jobs/{job_id}/tailor-cv.
 * Pass forceRefresh=true to bypass the cache and re-generate.
 */
export async function tailorCvForJob(
  jobId:        string,
  forceRefresh: boolean = false,
): Promise<TailorBriefResponse> {
  const params = forceRefresh ? '?force_refresh=true' : ''
  return post<null, TailorBriefResponse>(
    `/api/jobs/${encodeURIComponent(jobId)}/tailor-cv${params}`,
    null,
    90_000,
  )
}

/**
 * CV Copilot: apply a natural-language editing instruction to tailored sections.
 * Calls POST /api/jobs/{job_id}/tailor-cv/edit.
 */
export async function editTailoredCv(
  jobId:       string,
  sections:    import('./apiTypes').TailoredSection[],
  instruction: string,
): Promise<import('./apiTypes').TailorEditResponse> {
  return post<import('./apiTypes').TailorEditRequest, import('./apiTypes').TailorEditResponse>(
    `/api/jobs/${encodeURIComponent(jobId)}/tailor-cv/edit`,
    { sections, instruction },
    90_000,
  )
}

// ── Profile Interview (Conversational Onboarding) ────────────────────────────

/**
 * Optional context hints the frontend can pass at session start.
 * The backend reads authoritative data from USER_PROFILE directly,
 * so these are only used as a fallback (e.g. when profile data is unavailable)
 * or when a real auth system is wired up in the future.
 */
export interface StartInterviewContext {
  user_name?:    string   // full name or given name
  current_role?: string   // most recent role + company as a plain string
  intent?:       string   // optional flow override, e.g. 'optimize_gaps'
}

export async function startInterview(context?: StartInterviewContext): Promise<InterviewSession> {
  return post<StartInterviewContext, InterviewSession>(
    '/api/profile/interview/start',
    context ?? {},
  )
}

export async function sendInterviewMessage(
  sessionId: string,
  message:   string,
): Promise<InterviewSession> {
  return post<{ session_id: string; message: string }, InterviewSession>(
    '/api/profile/interview/message',
    { session_id: sessionId, message },
  )
}

export async function getInterviewSession(sessionId: string): Promise<InterviewSession> {
  return get<InterviewSession>(`/api/profile/interview/${sessionId}`)
}

/**
 * Resume an existing interview session.
 * The backend generates a context-aware "Resume & Status" message summarising
 * captured data, strengths, gaps, and the next question, then appends it to
 * the session history.  Returns the updated full session state.
 */
export async function resumeInterviewSession(sessionId: string): Promise<InterviewSession> {
  return post<Record<string, never>, InterviewSession>(
    `/api/profile/interview/${sessionId}/resume`,
    {},
  )
}

export async function uploadVerificationDocument(
  sessionId: string,
  claim:     string,
  docType:   string,
  file:      File,
): Promise<{ verification: VerificationResult; session_id: string }> {
  await _ensureFreshToken()
  const fd = new FormData()
  fd.append('claim',    claim)
  fd.append('doc_type', docType)
  fd.append('file',     file)
  const res = await fetch(`${BASE}/api/profile/interview/${sessionId}/upload`, {
    method:  'POST',
    headers: _authHeaders(),
    body:    fd,
  })
  if (!res.ok) await _handleHttpError(res, `/api/profile/interview/${sessionId}/upload`)
  return res.json()
}

// ── Onboarding role/seniority preferences ─────────────────────────────────────

export type SeniorityLevel = 'junior' | 'entry' | 'mid' | 'senior' | 'lead' | 'director' | 'executive'

export interface RoleSeniorityItem {
  role:      string
  seniority: SeniorityLevel | ''   // '' = the user didn't pick a level (optional)
}

export interface RolePreferences {
  roles: RoleSeniorityItem[]
}

/**
 * Admit the user to the background matching pipeline.
 *
 * The pipeline only fans out over users whose profiles.onboarding_status is
 * 'complete'. The wizard used to set only `profile_completed` in Supabase auth
 * metadata — which nothing on the backend reads — so users finished onboarding
 * and were never matched against anything. Idempotent on the server.
 */
export async function markOnboardingComplete(): Promise<void> {
  await post<Record<string, never>, { status: string; changed: boolean }>('/api/profile/onboarding/complete', {})
}

/** Persist onboarding target roles, each with its own seniority (used by job matching). */
export async function saveRolePreferences(prefs: RolePreferences): Promise<void> {
  await post<RolePreferences, { status: string }>('/api/profile/preferences', prefs)
}

/**
 * Fetch the saved role/seniority preferences (empty arrays when unset), plus
 * whether the user's saved CV came back with no work experience — those users
 * are asked to upload it again.
 */
export async function fetchRolePreferences(): Promise<RolePreferences & { cvUnreadable: boolean }> {
  const data = await get<{
    roles: RoleSeniorityItem[]; target_titles?: string[]; cv_unreadable?: boolean
  }>('/api/profile/preferences')
  // Some writers (Ariel's tools, older onboarding) saved only the flat title
  // list. Those are still the user's roles — without this they read as "no
  // roles", the picker opened empty and the user was asked again.
  const roles = data.roles?.length
    ? data.roles
    : (data.target_titles ?? []).map((role): RoleSeniorityItem => ({ role, seniority: '' }))
  return { roles, cvUnreadable: data.cv_unreadable === true }
}

// ── Required details (asked at onboarding, or at login when missing) ─────────

/** How Hebrew text refers to the user: he, she, or neutral slash forms (מנהל/ת). */
export type HebrewForm = 'm' | 'f' | 'n'
export type RequiredDetail = 'roles' | 'hebrew_form' | 'home'

export async function fetchMissingRequiredDetails(): Promise<RequiredDetail[]> {
  const data = await get<{ missing: RequiredDetail[] }>('/api/profile/required')
  return data.missing ?? []
}

export async function saveHome(body: { home_city: string | null; home_abroad: string | null }): Promise<void> {
  await post<typeof body, { status: string }>('/api/profile/home', body)
}

/** POST /api/profile/languages: replace the profile's languages, each with a level. */
export async function saveLanguages(languages: { language: string; level: string }[]): Promise<{ language: string; level: string }[]> {
  const res = await post<{ languages: typeof languages }, { status: string; languages: typeof languages }>('/api/profile/languages', { languages })
  return res.languages
}

/** The name as written in Hebrew, for Hebrew CVs. */
export async function saveHebrewName(nameHe: string): Promise<void> {
  await post<{ name_he: string }, { status: string }>('/api/profile/hebrew-name', { name_he: nameHe })
}

export async function saveHebrewForm(value: HebrewForm): Promise<void> {
  await post<{ value: HebrewForm }, { status: string }>('/api/profile/hebrew-form', { value })
}

// ── About you (signup step 2) ─────────────────────────────────────────────────

export type Gender = 'male' | 'female' | 'unspecified'
export type WorkEnvironment = 'onsite' | 'hybrid' | 'remote' | 'any'
export type CareerChange = 'yes' | 'maybe' | 'no'
/** Stored in English (profile text is English); labels live in the dictionaries. */
export const REGIONS = ['Tel Aviv', 'Center', 'Sharon', 'Shfela', 'Jerusalem', 'Haifa & North', "Be'er Sheva & South"] as const
export type Region = typeof REGIONS[number]

export type SearchMode = 'radius' | 'regions'

/** What kind of company the user wants; scaleup = a growth company. */
export type CompanyType = 'startup' | 'scaleup' | 'corporate' | 'any'
/** The ids of backend/services/industry_groups.py GROUPS; labels live in the dictionaries. */
export const INDUSTRY_GROUPS = [
  'software', 'cyber', 'finance', 'hardware', 'defense', 'health', 'marketing', 'hr', 'telecom',
  'industry', 'logistics', 'retail', 'realestate', 'games', 'gambling', 'education', 'public',
] as const
export type IndustryGroup = typeof INDUSTRY_GROUPS[number]

export interface AboutAnswers {
  gender:           Gender | null
  locations:        Region[]
  work_environment: WorkEnvironment | null
  career_change:    CareerChange | null
  home_city:        string | null
  home_abroad:      string | null
  search_mode:      SearchMode
  radius_km:        number | null
  company_type:      CompanyType | null
  industries_prefer: IndustryGroup[]
  industries_avoid:  IndustryGroup[]
}

export async function fetchAbout(): Promise<AboutAnswers> {
  return get<AboutAnswers>('/api/profile/about')
}

export async function saveAbout(body: {
  gender: Gender; locations: Region[]; work_environment: WorkEnvironment; career_change: CareerChange
  home_city: string | null; home_abroad: string | null; search_mode: SearchMode; radius_km: number | null
}): Promise<void> {
  await post<typeof body, { status: string }>('/api/profile/about', body)
}

export interface CompanyPreferences {
  company_type:      CompanyType
  industries_prefer: IndustryGroup[]
  industries_avoid:  IndustryGroup[]
}

export async function saveCompanyPreferences(body: CompanyPreferences): Promise<CompanyPreferences> {
  return post<CompanyPreferences, CompanyPreferences & { status: string }>('/api/profile/company-preferences', body)
}

export interface LinkedInImportResponse {
  status:   string
  imported: boolean
  message:  string
}

/** Stub LinkedIn import — stores the URL server-side; no scraping yet. */
export async function importLinkedInProfile(linkedinUrl: string): Promise<LinkedInImportResponse> {
  return post<{ linkedin_url: string }, LinkedInImportResponse>(
    '/api/profile/linkedin-import',
    { linkedin_url: linkedinUrl },
  )
}

// ── CV upload & aggregation ───────────────────────────────────────────────────

export interface CvClaimsResult {
  skills:      string[]
  experiences: { company: string; role: string; start: string; end: string; summary: string }[]
  education:   { degree: string; institution: string; years: string }[]
  summary:     string
}

export interface CvUploadResponse {
  status:    string
  processed: string[]
  errors:    string[]
  cv_claims: CvClaimsResult
  entities_ingested?:   number
  overall_trust_score?: number
}

/** Stable reasons a CV upload can fail — mirrors backend `_cv_error` codes. */
export type CvUploadErrorCode =
  | 'no_text' | 'unsupported_format' | 'too_large' | 'too_many_files' | 'no_files'
  | 'not_a_cv' | 'llm_unavailable' | 'timeout' | 'network' | 'failed'

/**
 * A CV upload failure carrying a code the UI translates (t.cv_upload_errors).
 * `message` is the server's English fallback, kept for logs.
 */
export class CvUploadError extends Error {
  code: CvUploadErrorCode
  constructor(code: CvUploadErrorCode, message?: string) {
    super(message || code)
    this.name = 'CvUploadError'
    this.code = code
  }
}

const _CV_CODES: readonly CvUploadErrorCode[] = [
  'no_text', 'unsupported_format', 'too_large', 'too_many_files', 'no_files',
  'not_a_cv', 'llm_unavailable', 'timeout', 'network', 'failed',
]

export function cvUploadErrorFromDetail(detail: unknown, status?: number): CvUploadError {
  if (detail && typeof detail === 'object') {
    const { code, message } = detail as { code?: string; message?: string }
    if (code && (_CV_CODES as readonly string[]).includes(code)) {
      return new CvUploadError(code as CvUploadErrorCode, message)
    }
  }
  return new CvUploadError('failed', typeof detail === 'string' ? detail : `HTTP ${status ?? '?'}`)
}

/** The localised message for any error thrown by uploadCvFiles. */
export function cvUploadErrorMessage(err: unknown, messages: Record<CvUploadErrorCode, string>): string {
  return err instanceof CvUploadError ? messages[err.code] : messages.failed
}

/**
 * Upload one or more CV files (PDF/DOCX) for aggregation.
 * The backend extracts text, deduplicates via LLM, and persists cv_claims
 * to the user's profile so Jonathan can use them during gap-analysis.
 *
 * Asynchronous on the server: ingestion takes 20-60s, inside the window in
 * which the Vercel gateway drops a proxied request — the backend finished and
 * the user saw a failure. /cv-upload/start validates the files and returns at
 * once (an unreadable file still fails immediately); the result is polled.
 * Throws CvUploadError.
 */
export type CvUploadStage = 'uploading' | 'reading' | 'analyzing'

export async function uploadCvFiles(
  files: File[],
  onStage?: (stage: CvUploadStage) => void,
): Promise<CvUploadResponse> {
  onStage?.('uploading')
  await _ensureFreshToken()
  const fd = new FormData()
  for (const file of files) {
    fd.append('files', file)
  }
  let res: Response
  try {
    res = await fetch(`${BASE}/api/profile/cv-upload/start`, {
      method:  'POST',
      headers: _authHeaders(),
      body:    fd,
    })
  } catch {
    throw new CvUploadError('network')
  }
  if (!res.ok) {
    const body = await res.json().catch(() => ({}))
    if (res.status === 401) _onAuthError?.(_bodyCode(body))
    throw cvUploadErrorFromDetail((body as { detail?: unknown }).detail, res.status)
  }
  const { task_id: taskId } = await res.json() as { task_id: string }
  onStage?.('reading')

  // Deadline, not attempt count. Generous because the LLM can fall back to a
  // second provider; the limit only stops an abandoned task polling forever.
  const POLL_MS  = 2_500
  const deadline = Date.now() + 300_000
  for (;;) {
    if (Date.now() > deadline) throw new CvUploadError('timeout')
    await new Promise(r => setTimeout(r, POLL_MS))

    let poll: { status?: string; stage?: CvUploadStage; result?: CvUploadResponse; detail?: unknown; status_code?: number }
    try {
      await _ensureFreshToken()
      const pollRes = await fetch(`${BASE}/api/profile/cv-upload/status/${taskId}`, {
        headers: _authHeaders(),
        cache:   'no-store',
      })
      // Expired or lost to a restart. Ingestion persists its own result, so
      // the CV may well be saved — say so rather than claiming failure.
      if (pollRes.status === 404) throw new CvUploadError('timeout')
      // Any other non-OK (a gateway 502) says nothing about the task: retry.
      if (!pollRes.ok) continue
      poll = await pollRes.json()
    } catch (err) {
      if (err instanceof CvUploadError) throw err
      continue   // network blip — keep polling until the deadline
    }

    if (poll.status === 'pending' && poll.stage) onStage?.(poll.stage)
    if (poll.status === 'error') throw cvUploadErrorFromDetail(poll.detail, poll.status_code)
    if (poll.status === 'done' && poll.result) return poll.result
  }
}

// ── Outreach message generation ───────────────────────────────────────────────

export async function generateOutreachMessage(req: OutreachRequest): Promise<OutreachResponse> {
  return post<OutreachRequest, OutreachResponse>('/api/outreach/message', req)
}

export async function generateHeadhunterMessage(req: HeadhunterRequest): Promise<OutreachResponse> {
  return post<HeadhunterRequest, OutreachResponse>('/api/outreach/headhunter', req)
}

// ── Phase 3: job-anchored outreach (generate + persist + fetch) ───────────────
// Both go through the internal get/post helpers, which already await
// _ensureFreshToken() before attaching auth — no token race.

export interface JobOutreachResponse {
  job_id:        string
  outreach_text: string | null
  word_count:    number
}

/** POST — generate + persist the hiring-manager outreach message for a job. */
export async function generateJobOutreach(jobId: string): Promise<JobOutreachResponse> {
  return postEmpty<JobOutreachResponse>(`/api/outreach/generate/${jobId}`)
}

/** GET — the persisted outreach message for a job (outreach_text=null if none). */
export async function fetchJobOutreach(jobId: string): Promise<JobOutreachResponse> {
  return get<JobOutreachResponse>(`/api/outreach/${jobId}`)
}

// ── Direct Pitch Generator (JOB-64) ───────────────────────────────────────────
// Stateless — not persisted server-side; the frontend holds/edits the text.

export interface PitchResponse {
  job_id:     string
  pitch:      string
  word_count: number
}

/** POST — generate a short direct recruiter pitch for a job. */
export async function generateDirectPitch(jobId: string): Promise<PitchResponse> {
  return postEmpty<PitchResponse>(`/api/outreach/pitch/${jobId}`)
}

// ── Ariel Mock Interview Simulator (JOB-61) ───────────────────────────────────
// Stateless: the modal holds the session (question + answer) locally.

export interface InterviewQuestionResponse {
  job_id:   string
  question: string
}

export interface InterviewFeedbackResponse {
  job_id:   string
  feedback: string
}

/** POST — one targeted mock-interview question for this job. */
export async function generateInterviewQuestion(jobId: string): Promise<InterviewQuestionResponse> {
  return postEmpty<InterviewQuestionResponse>(`/api/jobs/${jobId}/interview/question`)
}

/** POST — constructive feedback on the candidate's answer. */
export async function evaluateInterviewAnswer(
  jobId: string,
  question: string,
  answer: string,
): Promise<InterviewFeedbackResponse> {
  return post<{ question: string; answer: string }, InterviewFeedbackResponse>(
    `/api/jobs/${jobId}/interview/answer`,
    { question, answer },
  )
}

// ── CRM Kanban ────────────────────────────────────────────────────────────────

export async function fetchCrmBoard(): Promise<CrmBoard> {
  return get<CrmBoard>('/api/crm/board')
}

export interface AppListItem {
  application_id: string
  job_id:         string
  company:        string
  title:          string
  status:         string
  last_update:    string
  score:          number
}

export async function fetchApplicationsList(): Promise<AppListItem[]> {
  // No trailing slash — see the comment on the backend's list_applications
  // route for why this exact match (on both ends) matters: a slash mismatch
  // here triggers a Next.js + FastAPI redirect round-trip that leaks the
  // internal Docker hostname into a Location header the browser can't resolve.
  return get<AppListItem[]>('/api/applications')
}

/** Logos for companies by name, from the LinkedIn jobs already stored. */
export async function fetchCompanyLogos(names: string[]): Promise<Record<string, string>> {
  const q = names.map(n => `name=${encodeURIComponent(n)}`).join('&')
  const res = await get<{ logos: Record<string, string> }>(`/api/all-jobs/company-logos?${q}`)
  return res.logos
}

export async function moveCrmCard(applicationId: string, toStage: string): Promise<void> {
  await post<object, unknown>('/api/crm/move', {
    application_id: applicationId,
    to_stage:       toStage,
  })
}

export async function deleteApplication(applicationId: string): Promise<void> {
  await del<{ deleted: boolean }>(`/api/applications/${applicationId}`)
}

// ── LinkedIn scraped jobs (All Jobs tab) ─────────────────────────────────────

export interface LinkedInJobItem {
  id:                 string
  linkedin_job_id:    string | null
  title:              string
  company:            string
  location:           string | null
  job_url:            string
  posted_text:        string | null
  exact_posted_text:  string | null
  applicants_text:    string | null
  seniority_level:    string | null
  employment_type:    string | null
  job_function:       string | null
  industries:         string[] | null
  company_logo_url:   string | null
  linkedin_status:    string
  is_active:          boolean | null
  insertion_time:     string
  first_seen_at:      string
  last_seen_at:       string
  updated_at:         string
}

export interface PaginationMeta {
  page:          number
  page_size:     number
  total_items:   number
  total_pages:   number
  has_next:      boolean
  has_previous:  boolean
}

export interface LinkedInJobsPage {
  items:      LinkedInJobItem[]
  pagination: PaginationMeta
}

export async function fetchLinkedInJobs(
  page: number,
  pageSize: number,
  signal?: AbortSignal,
): Promise<LinkedInJobsPage> {
  const params = new URLSearchParams({ page: String(page), page_size: String(pageSize) })
  return get<LinkedInJobsPage>(`/api/linkedin/jobs?${params}`, signal)
}

// ── Canonical, cross-provider jobs (All Jobs tab — public.all_jobs) ─────────
// Distinct from LinkedInJobItem/linkedin.jobs above: this is the normalized
// table designed to hold multiple providers via `source`, not LinkedIn's
// raw scraped shape. See backend/models/all_jobs.py.

export interface AllJobItem {
  id:                 string
  source:             string
  source_job_id:      string | null
  canonical_job_key:  string
  job_title:          string | null
  company_name:       string | null
  company_name_normalized: string | null
  company_url:        string | null
  company_logo_url:   string | null
  job_url:            string
  normalized_job_url: string
  location:           { city: string | null; district: string | null; country: string | null } | null
  seniority_level:    string | null
  employment_type:    string | null
  job_function:       string[] | null
  industries:         string[] | null
  description:        string | null
  posted_text:        string | null
  exact_posted_text:  string | null
  posted_at:          string | null
  applicants:         { value: number | null; exact: boolean } | null
  first_seen_at:      string
  last_seen_at:       string
  insertion_time:     string
  updated_at:         string
  last_scraped_at:    string | null
}

export interface AllJobsPage {
  items:      AllJobItem[]
  pagination: PaginationMeta
}

// Every field optional/AND-combined server-side (see backend/repositories/
// all_jobs_repository.py's AllJobsFilters) — omit a field entirely rather
// than passing '' when it's unset, so the query string stays clean.
// source/seniority_level/employment_type/job_function/industry are
// multi-select (OR'd within the field server-side) — each becomes a
// repeated query param, e.g. ?seniority_level=A&seniority_level=B.
export interface AllJobsFilters {
  source?:              string[]
  seniority_level?:     string[]
  employment_type?:     string[]
  job_function?:        string[]
  industry?:            string[]
  company?:             string
  title?:               string
  q?:                   string   // one box: job title OR company
  min_applicants?:      number
  max_applicants?:      number
  posted_within_hours?: number
}

export type AllJobsSortBy = 'recent' | 'posted' | 'applicants_desc' | 'applicants_asc' | 'company'

export interface AllJobsFilterOptions {
  sources:           string[]
  seniority_levels:  string[]
  employment_types:  string[]
  job_functions:     string[]
  industries:        string[]
}

export async function fetchAllJobs(
  page: number,
  pageSize: number,
  filters?: AllJobsFilters,
  sortBy?: AllJobsSortBy,
  signal?: AbortSignal,
): Promise<AllJobsPage> {
  const params = new URLSearchParams({ page: String(page), page_size: String(pageSize) })
  if (sortBy) params.set('sort_by', sortBy)
  if (filters) {
    for (const [key, value] of Object.entries(filters)) {
      if (value === undefined || value === null || value === '') continue
      if (Array.isArray(value)) {
        for (const v of value) params.append(key, v)
      } else {
        params.set(key, String(value))
      }
    }
  }
  return get<AllJobsPage>(`/api/all-jobs?${params}`, signal)
}

export async function fetchAllJobsFilterOptions(signal?: AbortSignal): Promise<AllJobsFilterOptions> {
  return get<AllJobsFilterOptions>('/api/all-jobs/filter-options', signal)
}

export async function markJobApplied(jobId: string): Promise<MarkAppliedResponse> {
  return post<object, MarkAppliedResponse>('/api/applications/mark-applied', { job_id: jobId })
}

// ── Gmail verification code polling ───────────────────────────────────────────

export interface GmailVerificationCodeResponse {
  code:        string | null
  captured_at: string | null
}

/** Thrown by fetchGmailVerificationCode() specifically on a 403 (admin-only
 * endpoint, caller is not an admin) so pollers can stop retrying instead of
 * treating it like a transient network error. */
export class GmailCodeForbiddenError extends Error {}

export async function fetchGmailVerificationCode(): Promise<GmailVerificationCodeResponse> {
  await ensureFreshToken()
  const res = await fetch(`${BASE}/api/settings/gmail-verification-code`, {
    cache:   'no-store',
    headers: getAuthHeaders(),
  })
  if (res.status === 403) {
    throw new GmailCodeForbiddenError('Admin access required for gmail-verification-code.')
  }
  if (!res.ok) await _handleHttpError(res, '/api/settings/gmail-verification-code')
  return res.json() as Promise<GmailVerificationCodeResponse>
}

// ── Analytics ─────────────────────────────────────────────────────────────────

export interface AnalyticsSummary {
  total_applications:        number
  active_processes:          number
  interview_conversion_rate: number
  funnel_stages:             Array<{ stage: string; count: number }>
  top_companies:             Array<{ company: string; count: number }>
  top_keywords:              Array<{ keyword: string; count: number }>
}

export async function fetchAnalyticsSummary(): Promise<AnalyticsSummary> {
  return get<AnalyticsSummary>('/api/analytics/summary')
}

// ── Analytics overview (Overview dashboard daily KPIs) ────────────────────────
// Daily activity snapshot — the two "today" counters reset at UTC midnight;
// average_match_score is the stable lifetime quality signal.

export interface AnalyticsOverview {
  jobs_scanned_today:  number
  actions_taken_today: number
  average_match_score: number
}

/** Thrown on HTTP 429 so callers can render a "busy" state instead of an error. */
export class RateLimitError extends Error {
  constructor() {
    super('Rate limit exceeded')
    this.name = 'RateLimitError'
  }
}

/**
 * GET /api/analytics/overview — direct fetch (not the get<> wrapper) so a 429
 * can be surfaced as RateLimitError without tripping the global auth-error
 * sign-out. ensureFreshToken() runs first to avoid the mount-time empty-token
 * race (see _ensureFreshToken docs above).
 */
export async function fetchAnalyticsOverview(): Promise<AnalyticsOverview> {
  await ensureFreshToken()
  const res = await fetch(`${BASE}/api/analytics/overview`, {
    headers: getAuthHeaders(),
    cache:   'no-store',
  })
  if (res.status === 429) throw new RateLimitError()
  if (!res.ok) throw new Error(`analytics/overview HTTP ${res.status}`)
  return res.json() as Promise<AnalyticsOverview>
}

// ── ATS keyword extraction ────────────────────────────────────────────────────

export async function fetchAtsKeywords(jobId: string): Promise<AtsKeywordsResponse> {
  return post<Record<string, never>, AtsKeywordsResponse>(`/api/jobs/${jobId}/ats-keywords`, {})
}

// ── Active Skills Gap Analysis (JOB-59) ───────────────────────────────────────
// Stateless — free-text LLM analysis, not persisted.

export interface SkillsGapResponse {
  job_id:   string
  analysis: string
}

export async function fetchSkillsGap(jobId: string): Promise<SkillsGapResponse> {
  return post<Record<string, never>, SkillsGapResponse>(`/api/jobs/${jobId}/skills-gap`, {})
}

// ── LinkedIn scraper status ───────────────────────────────────────────────────

export interface ScraperStatus {
  status:        'ok' | 'suspicious' | 'BLOCKED' | 'PAUSED'
  blocked_at:    string | null
  cookie_status: string | null
}

export async function fetchScraperStatus(): Promise<ScraperStatus> {
  await _ensureFreshToken()
  const res = await fetch(`${BASE}/api/settings/scraper-status`, {
    headers: getAuthHeaders(),
    cache:   'no-store',
  })
  if (!res.ok) throw new Error(`scraper-status HTTP ${res.status}`)
  return res.json() as Promise<ScraperStatus>
}

// ── Aggregated Overview-page endpoint ──────────────────────────────────────────
// Bundles overview KPIs + scraper-status + trust-score + confidence-matrix into
// one response (backend/api/routes/dashboard.py) — replaces 4 independent
// mount-time requests with 1. The 4 standalone endpoints above still exist and
// still work (scraper-status polling, TrustDashboard's profileVersion refetch).

export interface DashboardOverviewResponse {
  overview:          AnalyticsOverview
  scraper_status:    ScraperStatus
  trust_score:       TrustScoreResponse
  confidence_matrix: ConfidenceMatrixResponse
}

/** Section-keyed data types for the streamed dashboard sections. */
export interface DashboardSectionDataMap {
  overview:          AnalyticsOverview
  scraper_status:    ScraperStatus
  confidence_matrix: ConfidenceMatrixResponse
  trust_score:       TrustScoreResponse
}
export type DashboardSectionName = keyof DashboardSectionDataMap

/** One parsed NDJSON line from the stream: either {section, data} or
 *  {section, error} — never both. */
export type DashboardStreamEvent = {
  [K in DashboardSectionName]: { section: K; data: DashboardSectionDataMap[K] } | { section: K; error: string }
}[DashboardSectionName]

/**
 * Extracts a human-readable message from a JSON error body (FastAPI's
 * {"detail": "..."} shape, or any object with a string `detail`/`message`
 * field), falling back to `fallback` if the body isn't JSON or has neither.
 */
async function _readJsonErrorDetail(res: Response, fallback: string): Promise<string> {
  try {
    const body = await res.json()
    if (body && typeof body.detail === 'string')  return body.detail
    if (body && typeof body.message === 'string') return body.message
  } catch {
    // Body wasn't JSON (or was empty) — fall back to the generic message.
  }
  return fallback
}

/**
 * Consumes GET /api/dashboard/overview as newline-delimited JSON (NDJSON),
 * calling onEvent for each section (overview, scraper_status,
 * confidence_matrix, trust_score) the instant its line arrives — instead of
 * waiting for the whole response to buffer. Backend still computes every
 * section fresh from the current committed database state on every call;
 * this only changes DELIVERY, streaming each section to the UI as soon as
 * it's ready so independent widgets can render progressively.
 *
 * Rejects the returned promise only for a stream-level failure: non-200
 * status (parsed as a normal JSON error body, not NDJSON), an unexpected
 * Content-Type, or a network-level read failure. A single section's own
 * computation failing arrives as a normal {section, error} event via
 * onEvent, not a rejection. Likewise, one malformed NDJSON line is logged
 * and skipped — it never aborts the stream or discards sections already
 * delivered, and there is no "fall back to fetching each endpoint
 * separately" behavior of any kind: this is the only way this data is
 * fetched.
 */
export async function streamDashboardOverview(
  onEvent: (event: DashboardStreamEvent) => void,
): Promise<void> {
  await ensureFreshToken()
  const res = await fetch(`${BASE}/api/dashboard/overview`, {
    headers: getAuthHeaders(),
    cache:   'no-store',
  })
  if (res.status === 429) throw new RateLimitError()

  if (!res.ok) {
    // A non-200 response is always a plain JSON error body (FastAPI's
    // default error shape), never NDJSON — parse it as such, not as a
    // stream, and report that message specifically.
    const detail = await _readJsonErrorDetail(res, `HTTP ${res.status}`)
    throw new Error(`dashboard/overview failed: ${detail}`)
  }

  const contentType = res.headers.get('content-type') ?? ''
  if (!contentType.includes('application/x-ndjson')) {
    // 200 OK but not the expected NDJSON stream — handle this explicitly
    // rather than feeding non-NDJSON bytes into the line-oriented parser
    // (which is what previously surfaced as a confusing
    // "Unexpected non-whitespace character after JSON" SyntaxError).
    const detail = await _readJsonErrorDetail(res, `unexpected content-type "${contentType}"`)
    throw new Error(`dashboard/overview: ${detail}`)
  }

  const processLine = (line: string) => {
    if (!line.trim()) return
    let event: DashboardStreamEvent
    try {
      event = JSON.parse(line) as DashboardStreamEvent
    } catch (err) {
      // One malformed line must never abort sections already delivered, or
      // stop the reader from continuing to the next line/chunk.
      console.error('[streamDashboardOverview] malformed NDJSON line, skipping:', line, err)
      return
    }
    onEvent(event)
  }

  if (!res.body) {
    // Environment without a readable stream body (shouldn't happen in a
    // browser) — read the whole body as text, but still split and parse it
    // line-by-line via the same splitter, never as one JSON.parse(text) call.
    const text = await res.text()
    const splitter = new NdjsonLineSplitter()
    for (const line of splitter.push(text)) processLine(line)
    const last = splitter.flush()
    if (last !== null) processLine(last)
    return
  }

  const reader = res.body.getReader()
  const decoder = new TextDecoder()
  const splitter = new NdjsonLineSplitter()
  for (;;) {
    const { done, value } = await reader.read()
    if (done) break
    const chunkText = decoder.decode(value, { stream: true })
    for (const line of splitter.push(chunkText)) processLine(line)
  }
  const last = splitter.flush()
  if (last !== null) processLine(last)
}

// ─────────────────────────────────────────────────────────────────────────────

/** Normalise the API shape to the frontend Job type used throughout the UI. */
export function normaliseJob(m: ApiJobMatch, rank: number): Job {
  return {
    id:         m.job_id,
    title:      m.title,
    company:    m.company,
    location:   m.location,
    postedAt:   m.posted_at,
    postedRank: rank,
    score:      m.score,
    isNew:      m.is_new,
    reasons:    m.reasons,
    fitBrief:     m.fit_brief,
  }
}

// ── Language preferences ─────────────────────────────────────────────────────
//
// ui_locale drives which dictionary the interface renders from; cv_locale is
// the language generated CVs come out in. They move independently — see
// backend migration c5a91b3e7d02.

export interface LocalePreferences {
  // Null means the account has no stored preference yet — deliberately not
  // collapsed into 'en'. The server used to answer 'en' for "unset" and for
  // "the query failed" alike, and the client persists what it receives, so a
  // database error silently replaced a language the visitor had chosen.
  ui_locale: 'en' | 'he' | null
  cv_locale: 'en' | 'he' | null
}

// Called on mount for every visitor, including anonymous ones on public
// pages (landing, login, signup), where 401 is the correct answer and not a
// sign of a dead session — hence treat401AsAuthFailure: false. Without it
// this read triggers the global auth-error handler and hard-redirects
// anonymous visitors to /login from whatever page they were on.
export async function fetchLocalePreferences(): Promise<LocalePreferences> {
  return get<LocalePreferences>('/api/settings/locales', undefined, {
    treat401AsAuthFailure: false,
  })
}

// Same reasoning as fetchLocalePreferences: an anonymous visitor can use
// the language switcher on the landing page, and that must not sign them
// out. The switch still applies locally; only the server copy is skipped.
export async function updateLocalePreferences(
  patchBody: Partial<LocalePreferences>,
): Promise<LocalePreferences> {
  return patch<Partial<LocalePreferences>, LocalePreferences>(
    '/api/settings/locales', patchBody, { treat401AsAuthFailure: false },
  )
}

// ── Profile page ──────────────────────────────────────────────────────────────

/** GET /api/profile/view: contact details, summary, experience, education, languages. */
export async function fetchProfileView(): Promise<import('./profileView').ProfileView> {
  return get<import('./profileView').ProfileView>('/api/profile/view')
}

/** GET /api/profile/{userId}/trust-score: every capability with its score and evidence. */
export async function fetchTrustScore(userId: string): Promise<TrustScoreResponse> {
  return get<TrustScoreResponse>(`/api/profile/${userId}/trust-score`)
}
